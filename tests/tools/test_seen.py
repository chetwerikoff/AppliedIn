"""Synthetic disk-only coverage of the seen snapshot and append journal."""
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from tools import seen


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    p = tmp_path / "seen.json"
    monkeypatch.setattr(seen, "_path", lambda: p)
    return p, p.with_suffix(".jsonl")


def job(n, title="Test Role"):
    return SimpleNamespace(jd_url=f"https://example.test/{n}",
                           company="example-co", title=title)


@pytest.mark.parametrize("legacy", [False, True])
def test_append_preserves_snapshot_and_first_seen(ledger, legacy):
    p, journal = ledger
    original = [job(0).jd_url] if legacy else {
        job(0).jd_url: {"company": "example-co", "title": "First", "seen": "original"}}
    p.write_text(json.dumps(original))
    snapshot = p.read_bytes()
    seen.mark([job(0, "Different"), job(1, "First"), job(1, "Second")])
    assert p.read_bytes() == snapshot
    first = journal.read_bytes()
    assert len(first.splitlines()) == 1
    record = json.loads(first)
    assert record[0] == job(1).jd_url
    assert record[1]["title"] == "First"
    assert record[1]["seen"]
    seen.mark([])
    seen.mark([job(1, "Different")])
    assert journal.read_bytes() == first
    seen.mark([job(2)])
    assert journal.read_bytes().startswith(first)
    assert len(journal.read_bytes().splitlines()) == 2
    assert seen.load() == {job(i).jd_url for i in range(3)}

    seen.compact()
    assert not journal.exists()
    compacted = json.loads(p.read_text())
    assert compacted[job(0).jd_url] == ({} if legacy else original[job(0).jd_url])
    assert compacted[job(1).jd_url] == record[1]
    seen.compact()
    assert json.loads(p.read_text()) == compacted
    seen.mark([job(3)])
    assert seen.load() == {job(i).jd_url for i in range(4)}
    abandoned = p.parent / ".seen.json.interrupted.tmp"
    abandoned.write_text("{}")
    seen.clear()
    assert not p.exists() and not journal.exists() and not abandoned.exists()
    seen.compact()
    assert seen.load() == set()
    seen.mark([job(4)])
    assert seen.load() == {job(4).jd_url}


def test_concurrent_distinct_marks_and_batch_duplicates(ledger):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: seen.mark([job(i, "First"), job(i, "Later")]),
                      range(40)))
    assert seen.load() == {job(i).jd_url for i in range(40)}
    seen.compact()
    data = json.loads(ledger[0].read_text())
    assert len(data) == 40
    assert all(row["title"] == "First" for row in data.values())


def test_partial_tail_repaired_before_next_append(ledger):
    p, journal = ledger
    seen.mark([job(1)])
    original = journal.read_bytes()
    with journal.open("ab") as stream:
        stream.write(b'["torn')
    assert seen.load() == {job(1).jd_url}
    seen.mark([job(2)])
    assert journal.read_bytes().startswith(original)
    assert seen.load() == {job(1).jd_url, job(2).jd_url}
    seen.compact()
    assert seen.load() == {job(1).jd_url, job(2).jd_url}


def test_compaction_failure_retains_snapshot_and_journal(ledger, monkeypatch):
    p, journal = ledger
    p.write_text(json.dumps([job(0).jd_url]))
    seen.mark([job(1)])
    before = p.read_bytes(), journal.read_bytes()
    with monkeypatch.context() as m:
        def fail(*args):
            raise OSError("synthetic replace failure")
        m.setattr(seen.os, "replace", fail)
        with pytest.raises(OSError):
            seen.compact()
    assert (p.read_bytes(), journal.read_bytes()) == before
    assert seen.load() == {job(0).jd_url, job(1).jd_url}

    # Interruption after replace but before journal retirement replays first-wins.
    with monkeypatch.context() as m:
        def fail_sync(*args):
            raise OSError("synthetic directory sync failure")
        m.setattr(seen, "_sync_dir", fail_sync)
        with pytest.raises(OSError):
            seen.compact()
    assert journal.exists()
    assert seen.load() == {job(0).jd_url, job(1).jd_url}
    seen.compact()
    assert not journal.exists()
    assert seen.load() == {job(0).jd_url, job(1).jd_url}


def test_corrupt_history_is_not_overwritten(ledger):
    p, journal = ledger
    p.write_text("{broken")
    for operation in (seen.load, seen.compact, lambda: seen.mark([job(1)])):
        with pytest.raises(ValueError):
            operation()
    assert p.read_text() == "{broken" and not journal.exists()
    p.unlink()
    journal.write_bytes(b"broken\n")
    for operation in (seen.load, seen.compact, lambda: seen.mark([job(1)])):
        with pytest.raises(ValueError):
            operation()
    assert journal.read_bytes() == b"broken\n" and not p.exists()
