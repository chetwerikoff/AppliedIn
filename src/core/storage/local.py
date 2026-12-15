"""LOCAL-mode backends: Redis (tracking / answer-bank / queue) + filesystem
(artifacts). Same interfaces as the cloud stores so the exact same pipeline
runs on a Mac or on AWS — only the factory (core.stores) differs.

Redis mirrors DynamoDB+SQS closely and persists (run redis with appendonly).
Artifacts (PDFs) live on disk, not in Redis. Local mode is the real product.
"""

from __future__ import annotations

import json
import re
from redis.exceptions import WatchError
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from ..apply_queue import _BUSY, _BUSY_PKS, _KEY, _norm
from ..ids import is_internal_pk, normalize_label, strip_label_decoration
from ..models import AnswerScope, JobRecord, Status
from ..tracking_identity import candidate_buckets, row_buckets
from .base import (
    AbstractAnswerBank,
    AbstractArtifactStore,
    AbstractQueue,
    AbstractSecrets,
    AbstractTracking,
    legacy_repair_row_allowed,
    tenant_pin_row_allowed,
    tenant_pin_same_witness,
    guard_observation_matches,
    guard_patch, reader_release_matches, reader_release_patch, reader_release_unprotected,
    reader_guard_matches, reader_compare_fields,
    canonical_repair_row_allowed, canonical_repair_same_witness,
    canonical_repair_patch, direct_gate_patch, grants_replace_patch,
)

# Full-store walk paging (RedisTracking.all).
_ALL_SCAN_COUNT = 1000
_ALL_MGET_BATCH = 500
_INDEX_PREFIX = "tracking:index:v1:"
_INDEX_READY = _INDEX_PREFIX + "ready"
_INDEX_STATUSES = _INDEX_PREFIX + "statuses"
_INDEX_SUBMITTED = _INDEX_PREFIX + "submitted"
_SUBMITTED = ("applied", "applied_manual")


class TrackingIndexUnavailable(RuntimeError):
    """The derived tracking view is not safe to use yet."""


def _submitted_stamp(pk: str, row: dict) -> float | None:
    if is_internal_pk(pk) or row.get("status") not in _SUBMITTED:
        return None
    stamp = row.get("applied_at")
    if isinstance(stamp, datetime):
        stamp = str(stamp)  # Matches the row JSON's default=str serialization.
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None

class FileArtifactStore(AbstractArtifactStore):
    """S3 ArtifactStore analogue, backed by a directory tree."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, prefix: str, key: str, data: bytes, content_type: str) -> str:
        full = self.root / prefix / key
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(data)
        return f"{prefix}/{key}"

    def get(self, key: str) -> bytes:
        return (self.root / key).read_bytes()

    def presign(self, key: str, *, expires: int = 3600) -> str:
        return (self.root / key).resolve().as_uri()

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def version(self, key: str) -> str:
        try:
            return str(int((self.root / key).stat().st_mtime))
        except OSError:
            return ""


class RedisTracking(AbstractTracking):
    """DynamoDB TrackingStore analogue on Redis.

    Row JSON at ``app:{pk}``; a set per status for ``query_status``; a hash for
    the jd_hash GSI; an atomic counter for the daily cap.
    """

    def __init__(self, client: Any) -> None:
        self.r = client

    def get(self, pk: str) -> dict | None:
        raw = self.r.get(f"app:{pk}")
        return json.loads(raw) if raw else None

    @staticmethod
    def _ready(value) -> bool:
        return value in ("ready", b"ready")

    def _watch_write(self, pipe, *keys) -> None:
        # A rebuild invalidates readiness before walking rows. A writer that
        # observed the previous state cannot commit across that boundary.
        pipe.watch(_INDEX_READY, *keys)
        if pipe.get(_INDEX_READY) in ("building", b"building"):
            raise TrackingIndexUnavailable("Tracking rebuild in progress; retry after initialization")

    def _queue_hot_indexes(self, pipe, pk: str, old: dict, row: dict) -> None:
        # This projection is queued in the SAME MULTI as its authoritative row.
        # Do not filter identity witnesses by their mutable status or stored PK.
        before, after = row_buckets(old), row_buckets(row)
        for key in before - after:
            pipe.srem(key, pk)
        for key in after - before:
            pipe.sadd(key, pk)
        if not is_internal_pk(pk):
            status = row.get("status")
            if status:
                pipe.sadd(_INDEX_STATUSES, status)
            previous_stamp = _submitted_stamp(pk, old)
            stamp = _submitted_stamp(pk, row)
            if stamp != previous_stamp:
                if stamp is None:
                    pipe.zrem(_INDEX_SUBMITTED, pk)
                else:
                    pipe.zadd(_INDEX_SUBMITTED, {pk: stamp})

    def _write(self, pk: str, row: dict, prev_status: str | None) -> None:
        # Legacy unconditional helper still maintains derived membership from
        # the actual old row, not a potentially stale caller status.
        key = f"app:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key)
                    raw = pipe.get(key)
                    old = json.loads(raw) if raw is not None else {}
                    previous = old.get("status") if raw is not None else prev_status
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, old, row)
                    pipe.set(key, json.dumps(row, default=str))
                    status = row.get("status")
                    if previous and previous != status:
                        pipe.srem(f"status:{previous}", pk)
                    if status and not is_internal_pk(pk):
                        pipe.sadd(f"status:{status}", pk)
                    if row.get("jd_hash"):
                        pipe.hset("jdhash", row["jd_hash"], pk)
                    pipe.execute()
                    return
            except WatchError:
                continue
        raise RuntimeError("Tracking write exhausted Redis WATCH contention")

    def put_new(self, job: JobRecord, *, status: Status = Status.FOUND) -> bool:
        # Build the full identity first; no temporary placeholder or row-only
        # publication may be visible to another reader.
        from datetime import datetime
        from tools import posting_guard as pg

        # First-write trust cannot be inferred from a flattened/legacy JD.
        guarded = ({"text": job.jd_text, "posting_guard": job.posting_guard}
                   if pg.valid(job.jd_text, job.posting_guard)
                   else pg.projection(job.jd_text, job.posting_guard))
        row = {
            "pk": job.pk, "jd_hash": job.jd_hash, "status": status.value,
            "company": job.company, "job_id": job.job_id, "title": job.title,
            "jd_url": job.jd_url, "location": job.location, "ats": job.ats, "attempts": 0,
            "discovered_at": datetime.now(UTC).isoformat(),
            # When the EMPLOYER published it, when the source said. Distinct from
            # discovered_at, which only records when we looked: on a first sweep
            # every job was discovered seconds ago and none of them are new.
            "posted_at": getattr(job, "posted_at", "") or "",
            "discovery_source": job.discovery_source,
            "apply_requested_at": job.apply_requested_at,
            "jd_text": guarded["text"], "posting_guard": guarded["posting_guard"],
        }
        if job.greenhouse_board:
            row["greenhouse_board"] = job.greenhouse_board
        key = f"app:{job.pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key)
                    if pipe.get(key) is not None:
                        return False
                    pipe.multi()
                    self._queue_hot_indexes(pipe, job.pk, {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if not is_internal_pk(job.pk):
                        pipe.sadd(f"status:{status.value}", job.pk)
                    if row.get("jd_hash"):
                        pipe.hset("jdhash", row["jd_hash"], job.pk)
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Tracking create exhausted Redis WATCH contention")

    def set_status(self, pk: str, status: Status, **attrs: Any) -> None:
        """Merge onto the WATCHed row and reject unbound posting-guard writes.

        Status changes preserve concurrent tenant pins, while guard fields may
        only change through their generation-bound compare-and-update path.
        """
        from datetime import datetime, timezone

        key = f"app:{pk}"
        if set(attrs) & {"posting_guard", "reviewed_guard_generation", "jd_text"}:
            raise ValueError("Use update_posting_guard for bound JD/guard changes")
        val = getattr(status, "value", status)
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key)
                    raw = pipe.get(key)
                    # Preserve the pre-guard status-only upsert for legacy
                    # bookkeeping rows. A missing row has no JD or guard to
                    # certify; protected fields are rejected above.
                    row = json.loads(raw) if raw is not None else {"pk": pk}
                    prev = row.get("status")
                    row["status"] = val
                    if val == "tailored" and prev != "tailored" and not row.get("tailored_at"):
                        row["tailored_at"] = datetime.now(timezone.utc).isoformat()
                    if val in ("applied", "applied_manual") and not row.get("applied_at"):
                        row["applied_at"] = datetime.now(timezone.utc).isoformat()
                    row.update(attrs)
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if prev and prev != row.get("status"):
                        pipe.srem(f"status:{prev}", pk)
                    if row.get("status") and not is_internal_pk(pk):
                        pipe.sadd(f"status:{row['status']}", pk)
                    if row.get("jd_hash"):
                        pipe.hset("jdhash", row["jd_hash"], pk)
                    pipe.execute()
                    return
            except WatchError:
                continue
        raise RuntimeError("Tracking status update exhausted Redis WATCH contention")

    def get_current(self, pk: str) -> dict | None:
        return self.get(pk)

    def update_posting_guard(
        self, pk: str, observed: dict, inspected: dict | None = None, *,
        reviewed_generation: str | None = None, source_witness: bool = False,
        settle_refusal: bool = False,
        reader_recovery_display: dict | None = None,
        reader_observation: bool = False,
    ) -> bool:
        key, hold = f"app:{pk}", f"submit_hold:{pk}"
        recovering = reader_recovery_display is not None
        claim = f"lock:job:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold, *([claim] if recovering else []))
                    raw = pipe.get(key)
                    if not raw:
                        pipe.unwatch()
                        return False
                    current = json.loads(raw)
                    if recovering:
                        if (not reader_release_matches(current, observed)
                                or not reader_release_unprotected(current)
                                or pipe.get(hold) is not None or pipe.exists(claim)
                                or reviewed_generation is not None or settle_refusal
                                or not source_witness or not isinstance(inspected, dict)):
                            pipe.unwatch()
                            return False
                        # The company lease spans the pending-to-PK lease handoff.
                        # Watch all three keys before inspecting any queue evidence.
                        company = current.get("company")
                        if not isinstance(company, str) or not company.strip():
                            pipe.unwatch()
                            return False
                        co = _norm(company)
                        pending = f"{_KEY}:co:{co}"
                        pipe.watch(_BUSY, _BUSY_PKS, pending)
                        if pipe.sismember(_BUSY, co) or pipe.sismember(_BUSY_PKS, pk):
                            pipe.unwatch()
                            return False
                        for raw_item in pipe.lrange(pending, 0, -1):
                            item = json.loads(raw_item)
                            if (not isinstance(item, dict) or not item.get("pk")
                                    or item["pk"] == pk):
                                pipe.unwatch()
                                return False
                        patch = reader_release_patch(current, inspected, reader_recovery_display)
                    else:
                        matches = reader_guard_matches if reader_observation else guard_observation_matches
                        if not matches(current, observed):
                            pipe.unwatch()
                            return False
                        # A separate durable hold takes priority over review
                        # and guarded reader settlement.
                        if (reader_observation or reviewed_generation is not None or settle_refusal) and pipe.get(hold) is not None:
                            pipe.unwatch()
                            return False
                        patch = guard_patch(current, inspected,
                                            reviewed_generation=reviewed_generation,
                                            source_witness=source_witness,
                                            settle_refusal=settle_refusal)
                    if patch is None:
                        pipe.unwatch()
                        return False
                    prev_status = current.get("status")
                    current.update(patch)
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, current)
                    pipe.set(key, json.dumps(current, default=str))
                    if current.get("status") != prev_status and not is_internal_pk(pk):
                        if prev_status:
                            pipe.srem(f"status:{prev_status}", pk)
                        pipe.sadd(f"status:{current['status']}", pk)
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Concurrent posting-guard update did not settle")

    def update_if_status(self, pk: str, expected_status: Status | str,
                         updates: dict, *, expected_reader: dict) -> bool:
        """Atomic current-row partial merge with exact status/reader witness.

        WATCH catches intervening writes before the transaction executes; a
        same-status reader generation mismatch is a conflict, not contention.
        """
        if set(updates) & {"jd_text", "posting_guard", "reviewed_guard_generation"}:
            raise ValueError("Use update_posting_guard for bound JD/guard changes")
        fixed = reader_compare_fields(expected_reader)
        guarded = "pk" in expected_reader
        wanted_status = getattr(expected_status, "value", expected_status)
        key, hold = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, *([hold] if guarded else []))
                    raw = pipe.get(key)
                    if raw is None or (guarded and pipe.get(hold) is not None):
                        pipe.unwatch()
                        return False
                    row = json.loads(raw)
                    if row.get("status") != wanted_status or any(
                            (field in row) != (field in expected_reader)
                            or (field in expected_reader
                                and row[field] != expected_reader[field])
                            for field in fixed):
                        pipe.unwatch()
                        return False
                    previous = row.get("status")
                    patch = {k: getattr(v, "value", v) if k == "status" else v
                             for k, v in updates.items()}
                    row.update(patch)
                    status = row.get("status")
                    if status == "tailored" and previous != "tailored" and not row.get("tailored_at"):
                        from datetime import datetime
                        row["tailored_at"] = datetime.now(UTC).isoformat()
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if not is_internal_pk(pk):
                        if previous and previous != status:
                            pipe.srem(f"status:{previous}", pk)
                        if status:
                            pipe.sadd(f"status:{status}", pk)
                    if row.get("jd_hash"):
                        pipe.hset("jdhash", row["jd_hash"], pk)
                    pipe.execute()
                    return True
            except WatchError:
                # Keep the caller's ORIGINAL expected status and witness.
                continue
        raise RuntimeError("Tracking row could not be updated after WATCH contention")

    def replace_grants_if_unchanged(self, pk: str, expected: dict, new: dict) -> bool:
        """WATCH the row and its durable hold; rewrite only the `new` grant keys."""
        key, hold = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold)
                    raw = pipe.get(key)
                    if raw is None or pipe.get(hold) is not None:
                        pipe.unwatch()
                        return False
                    row = json.loads(raw)
                    merged = grants_replace_patch(row, expected, new)
                    if merged is None:
                        pipe.unwatch()
                        return False
                    row["human_approved_answers"] = merged
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Grant replacement could not settle after WATCH contention")

    def consume_direct_form_gate(
        self, pk: str, *, expected_pending: dict, disposition: dict,
        grant: tuple[str, dict] | None = None,
        skip: tuple[str, dict] | None = None,
    ) -> bool:
        """WATCH the row and its durable hold; spend the gate in one MULTI.

        A concurrent reply that commits first changes the row, so the loser's
        WATCH fires and its retry sees a cleared gate and returns False.
        """
        key, hold = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold)
                    raw = pipe.get(key)
                    if raw is None or pipe.get(hold) is not None:
                        pipe.unwatch()
                        return False
                    row = json.loads(raw)
                    patch = direct_gate_patch(row, expected_pending, disposition,
                                              grant, skip)
                    if patch is None:
                        pipe.unwatch()
                        return False
                    previous = row.get("status")
                    row.update(patch)
                    if row["status"] == "tailored" and not row.get("tailored_at"):
                        from datetime import datetime
                        row["tailored_at"] = datetime.now(UTC).isoformat()
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if not is_internal_pk(pk):
                        if previous and previous != row["status"]:
                            pipe.srem(f"status:{previous}", pk)
                        pipe.sadd(f"status:{row['status']}", pk)
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Direct owner gate could not be consumed after WATCH contention")

    def repair_legacy_jd_url(
        self, pk: str, company: str, job_id: str, old_url: str,
        new_url: str, *, expected_status: Status | str, expected_reader: dict,
    ) -> bool:
        """WATCH both the row and the independent durable submit hold.

        Re-read and merge the current row under WATCH; a writer changing an
        unrelated field is retained on retry, but the caller's original
        URL/status/reader witness is never rebased after contention.
        """
        key, hold_key = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold_key)
                    raw = pipe.get(key)
                    # Even an empty/corrupt hold value is not evidence of absence.
                    hold = pipe.get(hold_key)
                    if raw is None or hold is not None:
                        pipe.unwatch()
                        return False
                    row = json.loads(raw)
                    if not legacy_repair_row_allowed(
                            row, pk, company, job_id, old_url,
                            expected_status, expected_reader):
                        pipe.unwatch()
                        return False
                    previous = row["status"]
                    row["jd_url"] = new_url
                    row["status"] = Status.FOUND.value
                    row["jd_read_attempts"] = 0
                    row["jd_read_revision"] = int(row.get("jd_read_revision", 0)) + 1
                    if previous == Status.ERROR.value:
                        row.pop("fail_kind")  # guaranteed exhausted by the guard
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if not is_internal_pk(pk):
                        if previous != Status.FOUND.value:
                            pipe.srem(f"status:{previous}", pk)
                        pipe.sadd("status:found", pk)
                    pipe.execute()
                    return True
            except WatchError:
                # Retry against current data, never a new expected witness.
                continue
        raise RuntimeError("Legacy URL repair exhausted Redis WATCH contention")

    def replace_noncanonical_jd_url(
        self, pk: str, new_url: str, *, expected_row: dict,
    ) -> bool:
        """Watch original job and independent durable hold; never rebase proof."""
        if not canonical_repair_row_allowed(expected_row, pk):
            return False
        key, hold_key = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold_key)
                    raw, hold = pipe.get(key), pipe.get(hold_key)
                    if raw is None or hold is not None:
                        pipe.unwatch()
                        return False
                    row = json.loads(raw)
                    if (not canonical_repair_same_witness(row, expected_row)
                            or not canonical_repair_row_allowed(row, pk)):
                        pipe.unwatch()
                        return False
                    patch, removes = canonical_repair_patch(row, new_url)
                    previous = row["status"]
                    row.update(patch)
                    for field in removes:
                        row.pop(field, None)
                    pipe.multi()
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, row)
                    pipe.set(key, json.dumps(row, default=str))
                    if previous != "found" and not is_internal_pk(pk):
                        pipe.srem(f"status:{previous}", pk)
                        pipe.sadd("status:found", pk)
                    pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Canonical URL repair exhausted Redis WATCH contention")

    def add_missing_greenhouse_pin(
        self, pk: str, board: str, *, expected_row: dict,
    ) -> bool:
        """One exact original witness, row+independent hold WATCH, no row reset."""
        if not tenant_pin_row_allowed(expected_row, pk, board):
            return False
        key, hold_key = f"app:{pk}", f"submit_hold:{pk}"
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    self._watch_write(pipe, key, hold_key)
                    raw = pipe.get(key)
                    hold = pipe.get(hold_key)
                    if raw is None or hold is not None:
                        pipe.unwatch()
                        return False
                    current = json.loads(raw)
                    if (not tenant_pin_same_witness(current, expected_row)
                            or not tenant_pin_row_allowed(current, pk, board)):
                        pipe.unwatch()
                        return False
                    current["greenhouse_board"] = board
                    pipe.multi()
                    # Preserve status, every history field and all index keys.
                    self._queue_hot_indexes(pipe, pk, json.loads(raw) if raw is not None else {}, current)
                    pipe.set(key, json.dumps(current, default=str))
                    pipe.execute()
                    return True
            except WatchError:
                # Never rebase the original protected witness after contention.
                continue
        raise RuntimeError("Greenhouse pin exhausted Redis WATCH contention")

    def application_notes(self) -> dict:
        return {pk: json.loads(value) for pk, value in self.r.hgetall("application:notes").items()}

    def save_application_note(self, pk: str, note: dict) -> None:
        self.r.hset("application:notes", pk, json.dumps(note))

    def find_by_jd_hash(self, jd_hash: str) -> str | None:
        return self.r.hget("jdhash", jd_hash)

    def rebuild_indexes(self) -> None:
        """Offline maintenance: stop all daemon/API/board writers and readers.

        From the upgraded checkout invoke
        core.stores.make_stores().tracking.rebuild_indexes() in local mode.
        Retry this same procedure after interruption or rollback/re-upgrade,
        with old writers stopped; never trust indexes left by older code.
        The building marker refuses participating writes and indexed reads.
        Direct legacy writers must be stopped for the entire operation.
        """
        self.r.set(_INDEX_READY, "building")
        # Only derived indexes are replaced; app rows and history are untouched.
        for pattern in (_INDEX_PREFIX + "*", "status:*"):
            keys = [key for key in self.r.scan_iter(pattern)
                    if key not in (_INDEX_READY, _INDEX_READY.encode())]
            for start in range(0, len(keys), _ALL_MGET_BATCH):
                self.r.delete(*keys[start:start + _ALL_MGET_BATCH])
        keys = list(self.r.scan_iter("app:*", count=_ALL_SCAN_COUNT))
        for start in range(0, len(keys), _ALL_MGET_BATCH):
            batch = keys[start:start + _ALL_MGET_BATCH]
            values = self.r.mget(batch)
            with self.r.pipeline() as pipe:
                for key, raw in zip(batch, values):
                    if raw is None:
                        raise TrackingIndexUnavailable("Row disappeared during quiescent rebuild")
                    pk = (key.decode() if isinstance(key, bytes) else key)[4:]
                    row = json.loads(raw)
                    if not isinstance(row, dict):
                        raise TrackingIndexUnavailable("Invalid tracking row during rebuild")
                    self._queue_hot_indexes(pipe, pk, {}, row)
                    status = row.get("status")
                    if status and not is_internal_pk(pk):
                        pipe.sadd(f"status:{status}", pk)
                pipe.execute()
        self.r.set(_INDEX_READY, "ready")

    def manual_candidates(self, identity: dict, *, greenhouse_record: dict | None = None) -> list[dict]:
        """Read all candidate rows by actual Redis storage key, never stored PK."""
        keys = sorted(candidate_buckets(identity, greenhouse_record))
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    pipe.watch(_INDEX_READY, *keys)
                    if not self._ready(pipe.get(_INDEX_READY)):
                        raise TrackingIndexUnavailable("Initialize tracking indexes before intake")
                    members = pipe.sunion(keys)
                    row_keys = ["app:" + (pk.decode() if isinstance(pk, bytes) else pk)
                                for pk in sorted(members)]
                    if row_keys:
                        pipe.watch(*row_keys)
                        raw_rows = pipe.mget(row_keys)
                        if any(raw is None for raw in raw_rows):
                            raise TrackingIndexUnavailable("Indexed tracking row missing; rebuild indexes")
                        rows = [json.loads(raw) for raw in raw_rows]
                        if any(not isinstance(row, dict) for row in rows):
                            raise TrackingIndexUnavailable("Invalid indexed tracking row; rebuild indexes")
                    else:
                        rows = []
                    pipe.multi()
                    pipe.get(_INDEX_READY)
                    pipe.execute()
                    return rows
            except WatchError:
                continue
        raise TrackingIndexUnavailable("Tracking candidates changed concurrently; retry")

    def status_counts(self) -> dict[str, int]:
        """Count current jobs via keyed status cardinalities, including legacy statuses."""
        for _ in range(16):
            try:
                with self.r.pipeline() as pipe:
                    pipe.watch(_INDEX_READY, _INDEX_STATUSES)
                    if not self._ready(pipe.get(_INDEX_READY)):
                        raise TrackingIndexUnavailable("Initialize tracking indexes before stats")
                    # Known statuses also cover the existing direct submit-review
                    # writer, which already moves memberships in these sets.
                    statuses = sorted({status.value for status in Status} | {
                        v.decode() if isinstance(v, bytes) else v
                        for v in pipe.smembers(_INDEX_STATUSES)})
                    pipe.multi()
                    for status in statuses:
                        pipe.scard(f"status:{status}")
                    return {status: int(n) for status, n in zip(statuses, pipe.execute()) if n}
            except WatchError:
                continue
        raise TrackingIndexUnavailable("Tracking statuses changed concurrently; retry")

    def submitted_today(self, day: date) -> int:
        # Naive local midnight conversion uses the host timezone rules for EACH
        # endpoint (a DST day need not have 24 hours). Scores are UTC instants.
        lower = datetime.combine(day, time.min).timestamp()
        upper = datetime.combine(day + timedelta(days=1), time.min).timestamp()
        with self.r.pipeline() as pipe:
            pipe.get(_INDEX_READY)
            pipe.zcount(_INDEX_SUBMITTED, lower, f"({upper}")
            ready, count = pipe.execute()
        if not self._ready(ready):
            raise TrackingIndexUnavailable("Initialize tracking indexes before stats")
        return int(count)

    def query_status(self, status: Status) -> list[dict]:
        val = status.value if hasattr(status, "value") else status
        pks = self.r.smembers(f"status:{val}")
        return [row for pk in pks if (row := self.get(pk))]

    def all(self) -> list[dict]:
        # A full walk runs on many request paths at once (board list, apply-role
        # duplicate checks, sweeps). One GET per row with SCAN's default page of
        # 10 made each walk ~16k round trips over ~15k rows, enough to saturate
        # the daemon's interpreter. Page keys widely and read them in batches.
        rows = []
        keys = list(self.r.scan_iter("app:*", count=_ALL_SCAN_COUNT))
        for start in range(0, len(keys), _ALL_MGET_BATCH):
            for raw in self.r.mget(keys[start:start + _ALL_MGET_BATCH]):
                if raw:
                    rows.append(json.loads(raw))
        return rows

    def try_increment_daily_cap(self, date_str: str, cap: int) -> bool:
        n = self.r.incr(f"cap:{date_str}")
        if n > cap:
            self.r.decr(f"cap:{date_str}")
            return False
        return True


class MarkdownAnswerBank(AbstractAnswerBank):
    """The answer bank as a human-editable Markdown file (local mode).

    Facts live in `facts.md` grouped by scope, one `- **Question**: Answer` per
    line, so you can read and edit them by hand. When you answer a gate in the
    UI, the answer is appended here as a fact and never asked again.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("# AppliedIn facts\n\n"
                                 "_Human-editable: add or fix answers; the agent reads them._\n")

    def _scope_pk(self, scope: AnswerScope, company: str | None) -> str:
        return "global" if scope is AnswerScope.GLOBAL else f"company#{(company or '').strip().lower()}"

    def _load(self) -> dict[str, list[tuple[str, str]]]:
        sections: dict[str, list[tuple[str, str]]] = {}
        cur = None
        for line in self.path.read_text().splitlines():
            if line.startswith("## "):
                title = line[3:].strip()
                cur = ("global" if title == "global"
                       else f"company#{title.split(':', 1)[1].strip().lower()}"
                       if title.startswith("company:") else None)
                if cur:
                    sections.setdefault(cur, [])
            elif cur and line.lstrip().startswith("- **"):
                body = line.lstrip()[2:]
                # The FIRST unescaped **: closes the question. The trailing
                # star in an old raw key (***:) belongs to that key; a **:
                # later in the answer is not another question delimiter.
                end = body.find("**:", 2)
                if end != -1:
                    escaped = body[2:end]
                    question = re.sub(
                        r"\*\*(\\+):",
                        lambda match: "**" + "\\" * (len(match.group(1)) - 1) + ":",
                        escaped,
                    )
                    # Only the single separator space belongs to the format.
                    # Leading spaces and literal stars in approved values survive.
                    answer = body[end + 3:]
                    sections[cur].append((
                        question, answer[1:] if answer.startswith(" ") else answer,
                    ))
        return sections

    @staticmethod
    def _escape_question(question: str) -> str:
        """Escape a question's literal **: without changing the Markdown row."""
        return re.sub(
            r"\*\*(\\*):",
            lambda match: "**" + "\\" * (len(match.group(1)) + 1) + ":",
            question,
        )

    def _write(self, data: dict[str, list[tuple[str, str]]]) -> None:
        out = ["# AppliedIn facts", "",
               "_Human-editable: add or fix answers; the agent reads them._", ""]
        for pk in ["global", *[p for p in data if p != "global"]]:
            if pk not in data:
                continue
            out.append(f"## {'global' if pk == 'global' else 'company: ' + pk.split('#', 1)[1]}")
            out += [f"- **{self._escape_question(q)}**: {a}" for q, a in data[pk]]
            out.append("")
        self.path.write_text("\n".join(out))

    def lookup(self, question: str, company: str) -> str | None:
        data, label = self._load(), normalize_label(question)
        for pk in (f"company#{company.strip().lower()}", "global"):
            for q, a in data.get(pk, []):
                if normalize_label(q) == label:
                    return a
        return None

    def put(self, question: str, answer: str, scope: AnswerScope, *,
            company: str | None = None, source: str = "local", approved_at: str = "") -> None:
        data = self._load()
        entries = data.setdefault(self._scope_pk(scope, company), [])
        label = normalize_label(question)
        for i, (q, _) in enumerate(entries):
            if normalize_label(q) == label:
                entries[i] = (q, answer)  # historical raw key remains stable
                break
        else:
            entries.append((strip_label_decoration(question), answer))
        self._write(data)

    def seed_global(self, entries: dict[str, str], *, source: str = "seed") -> None:
        for q, a in entries.items():
            self.put(q, a, AnswerScope.GLOBAL, source=source)

    def all_facts(self, company: str) -> dict[str, str]:
        data = self._load()
        # Shadow by semantic comparison, not by raw question spelling.
        # Return only each winning row's actual stored key.
        selected: dict[str, tuple[str, str]] = {}
        for pk in ("global", f"company#{company.strip().lower()}"):
            for q, a in data.get(pk, []):
                selected[normalize_label(q)] = (q, a)
        return {q: a for q, a in selected.values()}


class RedisQueue(AbstractQueue):
    """SQS Queue analogue on Redis lists. ``queue_url`` is the queue name."""

    def __init__(self, client: Any) -> None:
        self.r = client

    def enqueue(self, queue_url: str, body: dict) -> str:
        return str(self.r.rpush(f"queue:{queue_url}", json.dumps(body)))

    def drain(self, queue_url: str) -> list[dict]:
        items = []
        while (raw := self.r.lpop(f"queue:{queue_url}")) is not None:
            items.append(json.loads(raw))
        return items


class FileSecrets(AbstractSecrets):
    """Secrets Manager analogue, backed by one local JSON file (git-ignored)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("{}")

    def get_json(self, name: str) -> dict | None:
        return json.loads(self.path.read_text() or "{}").get(name)

    def put_json(self, name: str, obj: dict) -> None:
        data = json.loads(self.path.read_text() or "{}")
        data[name] = obj
        self.path.write_text(json.dumps(data, indent=2, default=str))
