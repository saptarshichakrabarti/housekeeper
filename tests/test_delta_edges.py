"""PR 6 shadow-store: versioned directory rename edges and expanded dependency tracking.

These pin the additions that sit *beside* the membership inventory without disturbing it:

* a directory renamed or moved is recovered as a single edge move, keyed by physical identity, while the
  entry digest stays identical to the legacy inventory (``test_rename_*`` / ``test_move_*``);
* an unchanged rescan writes no edges, and a directory whose physical id cannot be read is not tracked
  (``test_unchanged_*`` / ``test_unknown_id_*``);
* edges follow rollback and prune the way memberships do (``test_rollback_*`` / ``test_prune_*``);
* a malformed self-referential edge chain resolves to *no* path rather than looping (``test_cycle_*``);
* a change, a removal and a rollback each enqueue the old and new size cohorts, the parser keys and the
  review keys, not only the content version and directory rollup (``test_dirty_*``).
"""

from __future__ import annotations

import hashlib

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, delta_scan
from housekeeper.scanner import DriveScanner


def _legacy_digest(database, run_id):
    """The per-entry digest delta_scan reproduces, computed straight from ``filesystem_entries``."""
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


def _scan(database, config, root):
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=False)
    return int(scanner.last_run_id)


def _fingerprint(database, run_id):
    return database.fetch_one(
        "SELECT source_root_fingerprint fp,source_root root FROM scan_runs WHERE id=?", (run_id,)
    )


def _fold(store, database, config, root, meta=None):
    run = _scan(database, config, root)
    meta = meta or _fingerprint(database, run)
    result = delta_scan(store, database, run, fingerprint=meta["fp"], root_path=meta["root"])
    return result, run, meta


# --------------------------------------------------------------------------- renames


def test_rename_is_tracked_by_physical_identity_without_breaking_parity(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f1.txt").write_text("one")
    (root / "a" / "f2.txt").write_text("two")
    store = DeltaStore(tmp_path / "delta.db")
    base, run1, meta = _fold(store, database, config, root)

    (root / "a").rename(root / "z")  # rename preserves the directory inode
    result, run2, _ = _fold(store, database, config, root, meta)

    # The rename is recovered as exactly one directory edge move, a -> z.
    assert result.moved == 1
    renames = store.directory_renames(result.source_id, result.generation)
    assert [(r["old_path"], r["new_path"]) for r in renames] == [("a", "z")]

    # Legacy parity is untouched: the entry digest still matches the legacy inventory, and the change
    # log still shows the old paths removed and the new ones added (the digest depends on that).
    assert store.digest(result.source_id) == _legacy_digest(database, run2)
    kinds = {r["path"]: r["kind"] for r in store.changes(result.source_id, result.generation)}
    assert kinds["z/f1.txt"] == "NEW" and kinds["a/f1.txt"] == "REMOVED"
    # The previous generation still reads as the pre-rename inventory.
    assert store.digest(result.source_id, generation=base.generation) == _legacy_digest(
        database, run1
    )
    store.close()


def test_move_into_another_directory_changes_parent(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("body")
    (root / "b").mkdir()
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)

    (root / "a").rename(root / "b" / "a")  # move a under b; inode preserved
    result, run2, _ = _fold(store, database, config, root)

    renames = store.directory_renames(result.source_id, result.generation)
    assert [(r["old_path"], r["new_path"]) for r in renames] == [("a", "b/a")]
    assert store.digest(result.source_id) == _legacy_digest(database, run2)
    store.close()


def test_rename_of_an_ancestor_reports_only_the_renamed_directory(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a" / "sub").mkdir(parents=True)
    (root / "a" / "sub" / "f.txt").write_text("deep")
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)

    (root / "a").rename(root / "z")
    result, run2, _ = _fold(store, database, config, root)

    # Only the top directory is reported; the descendant kept its own name and parent identity, so its
    # path changed but it is not itself a rename. Its edge still resolves to the new path.
    renames = store.directory_renames(result.source_id, result.generation)
    assert [(r["old_path"], r["new_path"]) for r in renames] == [("a", "z")]
    sub_key = store.conn.execute(
        "SELECT dir_key FROM delta_edge WHERE name='sub' AND valid_to IS NULL"
    ).fetchone()["dir_key"]
    assert store.directory_path(result.source_id, sub_key, result.generation) == "z/sub"
    assert store.digest(result.source_id) == _legacy_digest(database, run2)
    store.close()


# ------------------------------------------------------------------ proportionality


def test_unchanged_rescan_adds_no_edges(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("x")
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)
    edges_before = store.conn.execute("SELECT COUNT(*) FROM delta_edge").fetchone()[0]

    result, _, _ = _fold(store, database, config, root)  # identical tree, new run
    assert result.moved == 0
    assert store.conn.execute("SELECT COUNT(*) FROM delta_edge").fetchone()[0] == edges_before
    assert store.directory_renames(result.source_id, result.generation) == []
    store.close()


def test_unknown_id_directory_is_not_edge_tracked(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("x")
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)

    (root / "a" / "newdir").mkdir()
    (root / "a" / "newdir" / "g.txt").write_text("y")
    run2 = _scan(database, config, root)
    # The new directory has no readable physical identity this run.
    database.execute(
        "UPDATE filesystem_entries SET device_id=NULL,inode_or_file_id=NULL "
        "WHERE scan_run_id=? AND relative_path='a/newdir'",
        (run2,),
    )
    database.connect().commit()
    meta = _fingerprint(database, run2)
    delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])

    # No edge was claimed for the unidentifiable directory, while the directories with real ids remain.
    assert (
        store.conn.execute("SELECT COUNT(*) FROM delta_edge WHERE name='newdir'").fetchone()[0] == 0
    )
    assert store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE name='a' AND valid_to IS NULL"
    ).fetchone()[0] == 1
    store.close()


def test_present_directory_with_unreadable_id_keeps_its_edge(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("x")
    store = DeltaStore(tmp_path / "delta.db")
    _base, _, _ = _fold(store, database, config, root)
    a_key = store.conn.execute(
        "SELECT dir_key FROM delta_edge WHERE name='a' AND valid_to IS NULL"
    ).fetchone()["dir_key"]

    # The same directory is still there next run, but its device/inode could not be read. It must not be
    # treated as removed — the last known identity edge stays open rather than churning.
    run2 = _scan(database, config, root)
    database.execute(
        "UPDATE filesystem_entries SET device_id=NULL,inode_or_file_id=NULL "
        "WHERE scan_run_id=? AND relative_path='a'",
        (run2,),
    )
    database.connect().commit()
    meta = _fingerprint(database, run2)
    result = delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    assert store.directory_path(result.source_id, a_key, result.generation) == "a"
    assert result.moved == 0
    store.close()


# ------------------------------------------------------------------ rollback / prune


def test_rollback_restores_prior_edges_and_reschedules_derived_work(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("one")
    store = DeltaStore(tmp_path / "delta.db")
    base, run1, meta = _fold(store, database, config, root)
    good = _legacy_digest(database, run1)
    a_key = store.conn.execute(
        "SELECT dir_key FROM delta_edge WHERE name='a' AND valid_to IS NULL"
    ).fetchone()["dir_key"]
    for stage in ("content", "size", "parser", "review", "directory"):
        store.complete_work(base.source_id, stage, base.generation)

    (root / "a").rename(root / "z")
    moved, _, _ = _fold(store, database, config, root, meta)
    for stage in ("content", "size", "parser", "review", "directory"):
        store.complete_work(base.source_id, stage, moved.generation)

    store.rollback_to(base.source_id, base.generation)

    # The inventory and the edge both read as before the rename.
    assert store.digest(base.source_id) == good
    assert store.directory_path(base.source_id, a_key, base.generation) == "a"
    assert store.directory_renames(base.source_id, moved.generation) == []
    # Nothing the rolled-back generation opened survives; the reopened interval is open again.
    assert store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE valid_from=?", (moved.generation,)
    ).fetchone()[0] == 0
    # The derived work the undone generation had completed is rescheduled across every expanded stage.
    for stage in ("content", "size", "parser", "review", "directory"):
        assert store.pending_work(base.source_id, stage), stage
    store.close()


def test_prune_drops_closed_edges_but_keeps_the_open_window_readable(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("one")
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)

    (root / "a").rename(root / "z")
    result, _, _ = _fold(store, database, config, root)
    z_key = store.conn.execute(
        "SELECT dir_key FROM delta_edge WHERE name='z' AND valid_to IS NULL"
    ).fetchone()["dir_key"]

    stats = store.prune(result.source_id, keep_last=1)
    assert stats["edges"] >= 1
    # The interval closed by the rename is gone; the current one still resolves.
    assert store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE valid_to IS NOT NULL"
    ).fetchone()[0] == 0
    assert store.directory_path(result.source_id, z_key, result.generation) == "z"
    store.close()


def test_abandoned_staging_generation_leaves_no_edges(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("one")
    store = DeltaStore(tmp_path / "delta.db")
    _fold(store, database, config, root)
    open_before = store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE valid_to IS NULL"
    ).fetchone()[0]

    (root / "a").rename(root / "z")
    run2 = _scan(database, config, root)
    meta = _fingerprint(database, run2)

    def boom(point):
        if point == "before_promote_commit":
            raise RuntimeError("crash during promotion")

    store.fault_hook = boom
    with pytest.raises(RuntimeError):
        delta_scan(store, database, run2, fingerprint=meta["fp"], root_path=meta["root"])
    store.fault_hook = None
    source_id = store.ensure_source(meta["fp"], meta["root"])
    # The staging generation it opened (and its edge move) are undone by recovery.
    assert store.recover(source_id) == 1
    assert store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE valid_to IS NULL"
    ).fetchone()[0] == open_before
    assert store.conn.execute(
        "SELECT COUNT(*) FROM delta_edge WHERE valid_from=2 OR valid_to=2"
    ).fetchone()[0] == 0
    store.close()


# --------------------------------------------------------------------- cycle guard


def test_cycle_in_edge_chain_resolves_to_no_path(workspace):
    _config, _database, tmp_path = workspace
    store = DeltaStore(tmp_path / "delta.db")
    sid = store.ensure_source("fp", str(tmp_path))
    # A hand-built pathological chain: two identities that name each other as parent.
    store.conn.executemany(
        "INSERT INTO delta_edge(source_id,dir_key,node_id,parent_key,name,valid_from,valid_to) "
        "VALUES(?,?,?,?,?,?,?)",
        [
            (sid, "X", 1, "Y", "x", 1, None),
            (sid, "Y", 2, "X", "y", 1, None),
        ],
    )
    # The cycle guard must terminate and yield no resolved path rather than looping forever.
    assert store.directory_path(sid, "X", 1) is None
    assert store.directory_path(sid, "Y", 1) is None
    assert store.directory_renames(sid, 1) == []
    store.close()


# --------------------------------------------------------------- dependency tracking


def _node_id(store, path):
    return store.conn.execute("SELECT id FROM delta_node WHERE path=?", (path,)).fetchone()["id"]


def test_dirty_change_enqueues_old_and_new_cohorts_parser_and_review(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("one")  # 3 bytes
    store = DeltaStore(tmp_path / "delta.db")
    base, _, meta = _fold(store, database, config, root)
    node = _node_id(store, "a/f.txt")
    old_version = store.conn.execute(
        "SELECT version_id FROM delta_membership WHERE node_id=? AND valid_to IS NULL", (node,)
    ).fetchone()["version_id"]
    for stage in ("content", "size", "parser", "review", "directory"):
        store.complete_work(base.source_id, stage, base.generation)

    (root / "a" / "f.txt").write_text("one much longer body")  # new size, new content
    result, _, _ = _fold(store, database, config, root, meta)
    new_size = len("one much longer body")
    new_version = store.conn.execute(
        "SELECT version_id FROM delta_membership WHERE node_id=? AND valid_to IS NULL", (node,)
    ).fetchone()["version_id"]

    # Size cohorts: both the vacated (3) and the new size are queued.
    assert {"size:3", f"size:{new_size}"} <= set(store.pending_work(result.source_id, "size"))
    # Parser follows content: both the vacated and the new version of the changed file are queued.
    parser = set(store.pending_work(result.source_id, "parser"))
    assert {f"version:{old_version}", f"version:{new_version}"} <= parser
    # Review is keyed by the touched path's node.
    assert f"node:{node}" in store.pending_work(result.source_id, "review")
    store.close()


def test_dirty_removal_enqueues_vacated_cohorts_and_review(workspace):
    config, database, tmp_path = workspace
    root = tmp_path / "drive"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.txt").write_text("gone")  # 4 bytes
    store = DeltaStore(tmp_path / "delta.db")
    base, _, meta = _fold(store, database, config, root)
    node = _node_id(store, "a/f.txt")
    old_version = store.conn.execute(
        "SELECT version_id FROM delta_membership WHERE node_id=? AND valid_to IS NULL", (node,)
    ).fetchone()["version_id"]
    for stage in ("content", "size", "parser", "review", "directory"):
        store.complete_work(base.source_id, stage, base.generation)

    (root / "a" / "f.txt").unlink()
    result, _, _ = _fold(store, database, config, root, meta)
    assert result.removed == 1

    assert "size:4" in store.pending_work(result.source_id, "size")
    assert f"version:{old_version}" in store.pending_work(result.source_id, "parser")
    assert f"node:{node}" in store.pending_work(result.source_id, "review")
    store.close()
