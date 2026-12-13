"""PR 6 shadow store: parity with the legacy inventory, change-proportional writes, atomic promotion.

These are the gates the redesign must pass before any cutover: a delta generation must reproduce the
legacy current inventory exactly, a rescan of an unchanged tree must write nothing, a reader on the
previous generation must not see a half-written one, pruning must keep the retained window readable,
and rollback must restore an earlier generation.
"""

from __future__ import annotations

import hashlib

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, delta_scan
from housekeeper.scanner import DriveScanner


def _legacy_digest(database, run_id):
    """The same per-entry digest delta_scan builds, computed straight from filesystem_entries.

    Times are the genuine nanoseconds the scanner captured at enumeration, with the same seconds
    fallback delta_scan uses for inventories written before those columns existed — so the delta
    generation must reproduce this exactly, timestamps included.
    """
    h = hashlib.sha256()
    for r in database.fetch_all(
        "SELECT relative_path,entry_type,size_bytes,"
        "COALESCE(modified_at_ns, CAST(ROUND(modified_at*1000000000.0) AS INTEGER), 0) mtime_ns,"
        "COALESCE(metadata_changed_at_ns, CAST(ROUND(metadata_changed_at*1000000000.0) AS INTEGER), 0) ctime_ns,"
        "device_id,inode_or_file_id,nlink FROM filesystem_entries "
        "WHERE scan_run_id=? AND relative_path<>'' ORDER BY relative_path",
        (run_id,),
    ):
        dev = int(r["device_id"]) if r["device_id"] is not None else -1
        ino = int(r["inode_or_file_id"]) if r["inode_or_file_id"] is not None else -1
        nlink = int(r["nlink"]) if r["nlink"] is not None else 1
        h.update(
            f"{r['relative_path']}\0{r['entry_type']}\0{int(r['size_bytes'] or 0)}\0"
            f"{int(r['mtime_ns'])}\0{int(r['ctime_ns'])}\0{dev}\0{ino}\0{nlink}\n".encode()
        )
    return h.hexdigest()


@pytest.fixture
def workspace(tmp_path):
    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["overrides"] = {"traversal_workers": 1}
    database = Database(config.database_path)
    database.initialize()
    yield config, database, tmp_path
    database.close()


def _tree(root):
    (root / "a").mkdir(parents=True)
    (root / "a" / "f1.txt").write_text("one")
    (root / "a" / "f2.txt").write_text("two")
    (root / "b").mkdir()
    (root / "b" / "f3.txt").write_text("three")
    return root


def _scan(database, config, root):
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=False)
    return int(scanner.last_run_id)


def _fingerprint(database, run_id):
    return database.fetch_one(
        "SELECT source_root_fingerprint fp,source_root root FROM scan_runs WHERE id=?", (run_id,)
    )


def test_delta_generation_equals_the_legacy_inventory(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    store = DeltaStore(tmp_path / "delta.db")
    meta = _fingerprint(database, run_id)
    result = delta_scan(store, database, run_id, fingerprint=meta["fp"], root_path=meta["root"])
    assert result.baseline is True
    assert result.added == database.fetch_one(
        "SELECT COUNT(*) n FROM filesystem_entries WHERE scan_run_id=? AND relative_path<>''", (run_id,)
    )["n"]
    assert store.digest(result.source_id) == _legacy_digest(database, run_id)
    store.close()


def test_unchanged_rescan_writes_nothing(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    store = DeltaStore(tmp_path / "delta.db")
    run1 = _scan(database, config, root)
    meta = _fingerprint(database, run1)
    delta_scan(store, database, run1, fingerprint=meta["fp"], root_path=meta["root"])
    versions_before = store.conn.execute("SELECT COUNT(*) FROM delta_version").fetchone()[0]
    members_before = store.conn.execute("SELECT COUNT(*) FROM delta_membership").fetchone()[0]

    run2 = _scan(database, config, root)  # identical tree, new run
    result = delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    assert (result.added, result.changed, result.removed) == (0, 0, 0)
    assert store.conn.execute("SELECT COUNT(*) FROM delta_version").fetchone()[0] == versions_before
    assert store.conn.execute("SELECT COUNT(*) FROM delta_membership").fetchone()[0] == members_before
    # The new generation still reads as the same inventory.
    assert store.digest(result.source_id) == _legacy_digest(database, run2)
    store.close()


def test_add_change_and_remove_are_proportional(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    store = DeltaStore(tmp_path / "delta.db")
    run1 = _scan(database, config, root)
    meta = _fingerprint(database, run1)
    base = delta_scan(store, database, run1, fingerprint=meta["fp"], root_path=meta["root"])

    (root / "a" / "f1.txt").write_text("one changed, longer body")  # change
    (root / "b" / "f3.txt").unlink()  # remove
    (root / "a" / "f4.txt").write_text("brand new")  # add
    run2 = _scan(database, config, root)
    result = delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    assert store.digest(result.source_id) == _legacy_digest(database, run2)
    # The previous generation still reads as the original inventory — history is intact.
    assert store.digest(result.source_id, generation=base.generation) == _legacy_digest(database, run1)
    changes = {r["path"]: r["kind"] for r in store.changes(result.source_id, result.generation)}
    # The three touched paths, plus their parent directories whose mtime the add/remove changed.
    # Nothing outside the touched paths' ancestry appears — the write is proportional to the change.
    assert changes["a/f1.txt"] == "CHANGED"
    assert changes["b/f3.txt"] == "REMOVED"
    assert changes["a/f4.txt"] == "NEW"
    assert result.added == 1 and result.removed == 1
    assert set(changes) <= {"a/f1.txt", "b/f3.txt", "a/f4.txt", "a", "b"}
    assert all(c == "CHANGED" for p, c in changes.items() if p in ("a", "b"))
    store.close()


def test_promotion_is_atomic_under_a_fault(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    store = DeltaStore(tmp_path / "delta.db")
    run1 = _scan(database, config, root)
    meta = _fingerprint(database, run1)
    delta_scan(store, database, run1, fingerprint=meta["fp"], root_path=meta["root"])
    good = store.digest(store.ensure_source(meta["fp"], meta["root"]))

    (root / "a" / "f2.txt").write_text("a change that will fail to promote")
    run2 = _scan(database, config, root)

    def boom(point):
        if point == "before_promote_commit":
            raise RuntimeError("crash during promotion")

    store.fault_hook = boom
    with pytest.raises(RuntimeError):
        delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    store.fault_hook = None
    source_id = store.ensure_source(meta["fp"], meta["root"])
    # The current pointer never moved, so the reader still sees the previous, whole inventory.
    assert store.digest(source_id) == good
    # A fresh attempt recovers the abandoned staging generation and succeeds.
    result = delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    assert result.promoted
    assert store.digest(source_id) == _legacy_digest(database, run2)
    store.close()


def test_pruned_history_keeps_the_retained_window_readable(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    store = DeltaStore(tmp_path / "delta.db")
    meta = None
    digests = []
    for i in range(4):
        (root / "a" / "f1.txt").write_text(f"body revision {i}")
        run = _scan(database, config, root)
        meta = meta or _fingerprint(database, run)
        result = delta_scan(store, database, run, fingerprint=meta["fp"], root_path=meta["root"])
        digests.append((result.generation, _legacy_digest(database, run)))
    source_id = store.ensure_source(meta["fp"], meta["root"])
    store.prune(source_id, keep_last=2)
    # The two most recent generations still read correctly; the revision counter never regressed.
    for generation, digest in digests[-2:]:
        assert store.digest(source_id, generation=generation) == digest
    assert store.revision(source_id) >= 4
    store.close()


def test_rollback_restores_an_earlier_generation(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    store = DeltaStore(tmp_path / "delta.db")
    run1 = _scan(database, config, root)
    meta = _fingerprint(database, run1)
    base = delta_scan(store, database, run1, fingerprint=meta["fp"], root_path=meta["root"])
    good = _legacy_digest(database, run1)

    (root / "a" / "f1.txt").write_text("a regression we will roll back")
    run2 = _scan(database, config, root)
    delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])

    store.rollback_to(base.source_id, base.generation)
    assert store.digest(base.source_id) == good
    store.close()
