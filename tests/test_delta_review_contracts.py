"""Permanent PR 6 shadow-store contracts from the third independent audit.

These pin the invariants the delta store must hold before any cutover:

* ``test_ns`` — the genuine integer nanosecond ``stat`` time is stored and carried into the version,
  not a value reconstructed from float seconds;
* ``test_changed_content_same_mtime`` — a file rewritten in place with its mtime restored still
  invalidates a decision made on it (only its ctime moved, which is treated as uncertain content);
* ``test_unpublished_decision`` — a path present only in an un-promoted staging generation is not
  decidable;
* ``test_remove_invalidates`` — removing a file re-dirties its directory rollup;
* ``test_unfinished_work_survives_prune`` — pruning history does not forget unfinished derived work;
* ``test_no_rollback_into_staging`` — rollback refuses a never-promoted generation;
* ``test_no_promotion_from_unfinished_scan`` — an incomplete scan cannot create or promote a generation.

Reproduced verbatim from the audit's ``test_delta_review.py``.
"""

import os

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, delta_scan
from housekeeper.scanner import DriveScanner


@pytest.fixture
def case(tmp_path):
    p = tmp_path / "source"
    p.mkdir()
    f = p / "file"
    f.write_bytes(b"abc")
    stamp = 1700000000123456789
    os.utime(f, ns=(stamp, stamp))
    c = load_config(workspace_override=tmp_path / "ws")
    d = Database(c.database_path)
    d.initialize()
    store = DeltaStore(tmp_path / "shadow.db")

    def fold(promote=True):
        scanner = DriveScanner(d, c)
        scanner.scan(p)
        run = scanner.last_run_id
        fp = d.fetch_one("select source_root_fingerprint from scan_runs where id=?", (run,))[0]
        return delta_scan(store, d, run, fingerprint=fp, root_path=str(p), promote=promote)

    sid = fold().source_id
    yield store, sid, f, fold, d
    store.close()
    d.close()


def test_ns(case):
    s, _, f, _, d = case
    assert d.fetch_one("select modified_at_ns from filesystem_entries")[0] == f.stat().st_mtime_ns
    assert (
        s.conn.execute("select mtime_ns from delta_version").fetchone()[0] == f.stat().st_mtime_ns
    )


def test_changed_content_same_mtime(case):
    s, sid, f, fold, _ = case
    s.record_decision(sid, "file", "KEEP")
    old = f.stat()
    f.write_bytes(b"xyz")
    os.utime(f, ns=(old.st_atime_ns, old.st_mtime_ns))
    fold()
    assert len(s.stale_decisions(sid)) == 1


def test_unpublished_decision(case):
    s, sid, f, fold, _ = case
    (f.parent / "new").write_text("new")
    fold(False)
    with pytest.raises(ValueError):
        s.record_decision(sid, "new", "KEEP")


def test_remove_invalidates(case):
    s, sid, f, fold, _ = case
    for stage in ["directory", "content"]:
        s.complete_work(sid, stage, 1)
    f.unlink()
    assert fold().removed == 1
    assert "path:" in s.pending_work(sid, "directory")


def test_unfinished_work_survives_prune(case):
    s, sid, _, fold, _ = case
    before = s.pending_work(sid, "content")
    assert before
    fold()
    s.prune(sid, keep_last=1)
    assert s.pending_work(sid, "content") == before


def test_no_rollback_into_staging(case):
    s, sid, _, fold, _ = case
    pending = fold(False)
    with pytest.raises(ValueError):
        s.rollback_to(sid, pending.generation)


def test_no_promotion_from_unfinished_scan(case):
    s, sid, f, _, d = case
    fp = d.fetch_one("select source_root_fingerprint from scan_runs")[0]
    run = d.create_scan_run(str(f.parent), fp, "test")
    try:
        delta_scan(s, d, run, fingerprint=fp, root_path=str(f.parent))
    except (ValueError, RuntimeError):
        pass
    assert s.current_generation(sid) == 1
