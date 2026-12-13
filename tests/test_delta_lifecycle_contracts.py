"""Permanent PR 6 shadow-store lifecycle contracts from the fifth independent audit.

These pin the generation-lifecycle invariants the delta store must hold before any cutover:

* ``test_unknown_ids_cannot_validate_changed_contents_across_scans`` — when device/inode and ctime are
  all unreadable, a file rewritten in place (same size, restored mtime) is not validated as unchanged
  across scans; a decision on it goes stale;
* ``test_rollback_invalidates_vacated_content`` — a rollback reschedules the content version a removed
  path vacated, not only the directory rollup;
* ``test_rollback_must_block_promotion_of_stale_stage`` — a generation staged before a rollback cannot
  be promoted afterwards, preserving the single-visible-version invariant.

Extended from the audit's ``test_delta_lifecycle.py``.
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


def test_unknown_ids_cannot_validate_changed_contents_across_scans(case):
    store, sid, f, _, db = case
    cfg = load_config(workspace_override=f.parent.parent / "ws")

    def simulate_missing_metadata():
        scanner = DriveScanner(db, cfg)
        scanner.scan(f.parent)
        run = scanner.last_run_id
        db.execute(
            """UPDATE filesystem_entries SET device_id=NULL,inode_or_file_id=NULL,
                      metadata_changed_at_ns=NULL,metadata_changed_at=NULL WHERE scan_run_id=?""",
            (run,),
        )
        db.connect().commit()
        return delta_scan(
            store, db, run, fingerprint=store.source(sid)["fingerprint"], root_path=str(f.parent)
        )

    simulate_missing_metadata()
    store.record_decision(sid, "file", "KEEP")
    old = f.stat()
    f.write_bytes(b"xyz")
    os.utime(f, ns=(old.st_atime_ns, old.st_mtime_ns))
    result = simulate_missing_metadata()
    assert store.stale_decisions(sid), result


def test_rollback_invalidates_vacated_content(case):
    s, sid, f, fold, _ = case
    (f.parent / "added").write_bytes(b"different")
    fold()
    key = "version:" + str(
        s.conn.execute(
            """SELECT version_id FROM delta_membership m JOIN delta_node n ON m.node_id=n.id WHERE n.path='added'"""
        ).fetchone()[0]
    )
    s.complete_work(sid, "content", 2)
    s.complete_work(sid, "directory", 2)
    s.rollback_to(sid, 1)
    assert "path:" in s.pending_work(sid, "directory")
    assert key in s.pending_work(sid, "content")


def test_rollback_must_block_promotion_of_stale_stage(case):
    s, sid, f, fold, _ = case
    first = s.digest(sid)
    f.write_bytes(b"second")
    fold()
    f.write_bytes(b"third")
    staged = fold(False)
    s.rollback_to(sid, 1)
    assert s.digest(sid) == first
    assert s.recover(sid) == 0
    with pytest.raises((ValueError, RuntimeError)):
        s.promote(staged)


def test_recovery_rechecks_staging_under_writer_lock(case, monkeypatch):
    """A promotion which wins the writer lock must survive recovery on another connection."""
    store, sid, f, fold, _ = case
    f.write_bytes(b"new contents")
    staged = fold(False)
    other = DeltaStore(store.path)
    begin = store.begin

    def promote_before_lock():
        other.promote(staged)
        begin()

    monkeypatch.setattr(store, "begin", promote_before_lock)
    try:
        assert store.recover(sid) == 0
        assert store.current_generation(sid) == staged.generation
        assert [row["size_bytes"] for row in store.entries(sid)] == [len(b"new contents")]
    finally:
        other.close()


def test_failed_fold_leaves_no_partial_generation(case, monkeypatch):
    store, sid, f, fold, _ = case
    before = store.digest(sid)
    f.write_bytes(b"new contents")

    def fail(*args):
        raise RuntimeError("injected classification failure")

    with monkeypatch.context() as patch:
        patch.setattr("housekeeper.delta.walk._classify", fail)
        with pytest.raises(RuntimeError, match="injected classification failure"):
            fold()
    assert store.digest(sid) == before
    assert store.recover(sid) == 0
    assert fold().changed == 1
