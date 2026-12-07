"""Persistent URL membership and first-seen metadata.

seen.json is the backward-compatible snapshot; seen.jsonl appends one
[url, metadata] record per line. Snapshot records win during replay so a
restart between snapshot replacement and journal removal is harmless.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

from core.config import get_settings

_lock = threading.RLock()


def _path() -> Path:
    return Path(get_settings().local_dir) / "seen.json"


def _journal(p: Path) -> Path:
    return p.with_suffix(".jsonl")


def _load_snapshot(p: Path) -> dict:
    try:
        with p.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    # An unreadable/corrupt snapshot is not an empty ledger.
    if isinstance(data, list):
        if any(u and not isinstance(u, str) for u in data):
            raise ValueError("Invalid seen URL")
        return {u: {} for u in data if u}
    if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
        raise ValueError("Invalid seen snapshot")
    return data


def _load_raw(p: Path) -> tuple[dict, int]:
    data = _load_snapshot(p)
    offset = 0
    try:
        stream = _journal(p).open("rb")
    except FileNotFoundError:
        return data, offset
    with stream:
        for line in stream:
            # Only a non-newline-terminated final record is an interrupted
            # append. A corrupt complete record must not be silently discarded.
            if not line.endswith(b"\n"):
                break
            url, metadata = json.loads(line)
            if not isinstance(url, str) or not url or not isinstance(metadata, dict):
                raise ValueError("Invalid seen journal record")
            data.setdefault(url, metadata)
            offset += len(line)
    return data, offset


def _sync_dir(p: Path) -> None:
    fd = os.open(p, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load() -> set[str]:
    """The set of JD URLs already seen (for the dedup check)."""
    with _lock:
        data, _ = _load_raw(_path())
        return set(data)


def mark(jobs: list) -> None:
    """Append only new URLs, retaining the first record for each URL."""
    if not jobs:
        return
    with _lock:
        p = _path()
        data, offset = _load_raw(p)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        records = []
        for j in jobs:
            url = getattr(j, "jd_url", "") or ""
            if url and url not in data:
                metadata = {"company": getattr(j, "company", "") or "",
                            "title": getattr(j, "title", "") or "", "seen": now}
                data[url] = metadata
                records.append((json.dumps([url, metadata]) + "\n").encode("utf-8"))
        if not records:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        journal = _journal(p)
        with journal.open("ab") as stream:
            # Repair a torn tail before the next append, never the complete
            # prefix. Otherwise a later successful mark would be unreadable.
            if stream.tell() != offset:
                stream.truncate(offset)
            stream.writelines(records)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_dir(p.parent)


def compact() -> None:
    """Publish a complete snapshot before retiring replayable append records."""
    with _lock:
        p = _path()
        journal = _journal(p)
        if not p.exists() and not journal.exists():
            return
        data, _ = _load_raw(p)
        ordered = dict(sorted(data.items(), key=lambda kv: (
            kv[1].get("company", ""), kv[1].get("title", ""))))
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=p.parent, prefix=f".{p.name}.",
                                             suffix=".tmp", delete=False) as stream:
                temp = Path(stream.name)
                json.dump(ordered, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, p)
            # The snapshot must survive a crash before the journal is removed.
            _sync_dir(p.parent)
            journal.unlink(missing_ok=True)
            _sync_dir(p.parent)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


def clear() -> None:
    with _lock:
        p = _path()
        _journal(p).unlink(missing_ok=True)
        p.unlink(missing_ok=True)
        if p.parent.exists():
            # A process killed before replace can leave an inactive temp file.
            # Reset must remove those snapshots too; none is a replay source.
            for temp in p.parent.glob(f".{p.name}.*.tmp"):
                temp.unlink(missing_ok=True)
            _sync_dir(p.parent)
