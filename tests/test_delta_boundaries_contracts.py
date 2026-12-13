"""Permanent PR 6 shadow-store boundary contracts from the fourth independent audit.

These pin the edge-case invariants the delta store must hold before any cutover:

* ``test_other_source_must_not_replace_current_inventory`` — a scan run of a different drive (a
  different fingerprint) cannot be folded into this source;
* ``test_dirty_versions_resolvable_after_prune`` — pruning keeps every physical version an outstanding
  content-work key still names, vacated versions included;
* ``test_rollback_invalidates_completed_derivations`` — rolling back reschedules the derived work the
  undone generations had already completed;
* ``test_independent_files_with_unknown_ids`` — two files with unreadable device/inode do not share a
  physical version merely because their size and timestamps coincide.

Reproduced verbatim from the audit's ``test_delta_boundaries.py``.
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


def test_other_source_must_not_replace_current_inventory(case):
    s, sid, f, _, db = case
    other = f.parent.parent / "second"
    other.mkdir()
    (other / "unrelated").write_text("different")
    scanner = DriveScanner(db, load_config(workspace_override=other.parent / "ws"))
    scanner.scan(other)
    before = s.digest(sid)
    try:
        delta_scan(
            s,
            db,
            scanner.last_run_id,
            fingerprint=s.source(sid)["fingerprint"],
            root_path=str(f.parent),
        )
    except ValueError:
        pass
    assert s.digest(sid) == before


def test_dirty_versions_resolvable_after_prune(case):
    s, sid, f, fold, _ = case
    f.write_bytes(b"changed")
    fold()
    fold()
    s.prune(sid, keep_last=1)
    pending = s.pending_work(sid, "content")
    for key in pending:
        version = int(key.split(":")[1])
        assert s.conn.execute(
            "SELECT 1 FROM delta_version WHERE id=? AND source_id=?", (version, sid)
        ).fetchone(), key


def test_rollback_invalidates_completed_derivations(case):
    s, sid, f, fold, _ = case
    f.write_bytes(b"changed")
    fold()
    s.complete_work(sid, "content", 2)
    s.complete_work(sid, "directory", 2)
    s.rollback_to(sid, 1)
    assert s.pending_work(sid, "directory") or s.pending_work(sid, "content")


def test_independent_files_with_unknown_ids(case):
    s, sid, f, _, db = case
    (f.parent / "other").write_bytes(b"def")
    scanner = DriveScanner(db, load_config(workspace_override=f.parent.parent / "ws"))
    scanner.scan(f.parent)
    run = scanner.last_run_id
    db.execute(
        "UPDATE filesystem_entries SET device_id=NULL,inode_or_file_id=NULL,modified_at_ns=12345,metadata_changed_at_ns=12345 WHERE scan_run_id=?",
        (run,),
    )
    db.connect().commit()
    delta_scan(s, db, run, fingerprint=s.source(sid)["fingerprint"], root_path=str(f.parent))
    assert (
        s.conn.execute(
            "SELECT COUNT(DISTINCT version_id) FROM delta_membership WHERE valid_to IS NULL"
        ).fetchone()[0]
        == 2
    )
