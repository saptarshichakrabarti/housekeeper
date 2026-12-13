"""Guard tests for the PR 6 live-reader integration (``delta/live.py``).

These exercise the ways the sidecar could lie if it were trusted on its own word — a run id reused by a
purged-and-recreated workspace, a corrupt sidecar file, a diverged generation, a pruned history, an
incomplete scan — and assert that every one of them falls back to the authoritative legacy inventory or
to a stable reuse token rather than serving a stale or wrong live read. The legacy inventory is never
stopped, so the fallback is always available and always correct.
"""

from __future__ import annotations

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.database_maintenance import purge_runs
from housekeeper.delta import DeltaStore, live
from housekeeper.scanner import DriveScanner


@pytest.fixture
def workspace(tmp_path):
    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["overrides"] = {"traversal_workers": 1}
    config.section("incremental")["delta_enabled"] = True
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
    """Scan ``root`` with the delta shadow enabled; the scanner folds the run on completion."""
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=False)
    return int(scanner.last_run_id)


def _legacy(database, run_id):
    return list(live._iter_legacy_entries(database, run_id))


# --------------------------------------------------------------------------- happy path


def test_live_reader_matches_legacy_after_fold(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    assert live.store_path(database).exists()
    assert live.live_generation(database, config, run_id) is not None
    assert live.verify_parity(database, config, run_id) is True
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)
    assert live.live_snapshot_token(database, run_id) is not None


# ------------------------------------------------------- reused / deleted / non-current run id


def test_reused_run_id_is_not_served_live(workspace):
    """A run id reused for different content (purge + recreate) has different durable metadata.

    The mapping stores a digest of the run's immutable metadata, so changing that metadata under a
    reused id is exactly the reused-id case: the live reader must refuse the mapping and defer to legacy.
    """
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    # The same id now wears a different run's start time — the durable identity no longer matches.
    database.execute("UPDATE scan_runs SET started_at='1999-01-01 00:00:00' WHERE id=?", (run_id,))
    database.connect().commit()

    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False
    assert live.live_snapshot_token(database, run_id) is None
    # Falls back cleanly to the legacy inventory — exactly, with no duplicated or missing rows.
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


def test_deleted_run_falls_back(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    # The run the mapping names is gone from the legacy database (e.g. the operator purged history).
    # Exercise the real purge path, which clears the whole run graph in dependency-safe order rather
    # than a raw DELETE that would trip the source_roots foreign key. The live sidecar is untouched, so
    # its mapping still names a run that no longer exists in the authoritative inventory.
    purge_runs(database, config)

    assert live.live_generation(database, config, run_id) is None
    assert live.live_snapshot_token(database, run_id) is None
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


def test_non_current_run_is_not_served_live(workspace):
    """Only the source's current legacy inventory is served live; a superseded run defers to legacy."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    (root / "a" / "f4.txt").write_text("new")
    run2 = _scan(database, config, root)

    assert live.live_generation(database, config, run2) is not None
    assert live.live_generation(database, config, run1) is None
    assert list(live.iter_live_entries(database, config, run1)) == _legacy(database, run1)


# ------------------------------------------------------------------------- corrupt sidecar


def test_corrupt_sidecar_falls_back(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    # Overwrite the sidecar with bytes that are not a SQLite database and drop its WAL/shm sidefiles.
    path = live.store_path(database)
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.exists():
            side.unlink()
    path.write_bytes(b"this is not a sqlite database at all")

    # Every reader swallows the sqlite/OS error into the conservative answer rather than raising.
    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False
    assert live.live_snapshot_token(database, run_id) is None
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


def test_diverged_generation_fails_parity(workspace):
    """A sidecar whose generation no longer reproduces the legacy run is not served, even with its
    pointer and revision intact — parity is re-checked from the stored digest before any entry read."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    # Silently mutate the stored versions without touching the current pointer or revision.
    store = DeltaStore(live.store_path(database))
    store.conn.execute("UPDATE delta_version SET size_bytes=size_bytes+1")
    store.close()

    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


def test_incomplete_subtree_is_not_served_live(workspace):
    """A run that could not read part of its tree is marked incomplete and never served as live."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    store = live._open_store(database)
    store.conn.execute("UPDATE live_run_map SET incomplete=1 WHERE run_id=?", (run_id,))
    store.close()

    assert live.live_generation(database, config, run_id) is None
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


# -------------------------------------------------------------------------- reuse token


def test_token_is_stable_across_unchanged_rescan(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    token1 = live.live_snapshot_token(database, run1)
    assert token1 is not None

    run2 = _scan(database, config, root)  # identical tree, new run
    token2 = live.live_snapshot_token(database, run2)
    # Content is unchanged, so the content token must be identical — reuse keeps working across rescans.
    assert token2 == token1


def test_token_advances_only_on_change(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    token1 = live.live_snapshot_token(database, run1)

    (root / "a" / "f1.txt").write_text("one changed, longer")
    run2 = _scan(database, config, root)
    token2 = live.live_snapshot_token(database, run2)
    assert token2 is not None and token2 != token1


def test_token_survives_pruning(workspace):
    """Pruning history deletes old change rows; the persisted token must not regress because of it."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    _scan(database, config, root)
    (root / "a" / "f1.txt").write_text("changed once, longer body")
    _scan(database, config, root)
    # The current run is an *unchanged* rescan: its own generation has no change rows, so the token
    # points back at the earlier generation that recorded the change.
    run3 = _scan(database, config, root)

    token_before = live.live_snapshot_token(database, run3)
    assert token_before is not None

    # Keep only the newest generation. This deletes the change rows of the generation the token points
    # at, which is exactly the row a naive MAX(delta_change) token would read — it would regress. The
    # persisted token must hold steady.
    store = DeltaStore(live.store_path(database))
    source_id = int(store.conn.execute("SELECT MIN(id) id FROM delta_source").fetchone()["id"])
    store.prune(source_id, keep_last=1)
    store.close()

    token_after = live.live_snapshot_token(database, run3)
    assert token_after == token_before


def test_token_keys_on_random_epoch(workspace):
    """The token is ``delta:<random epoch>:<change generation>`` — keyed on a random epoch rather than
    the raw source id, so a sidecar rebuilt from scratch cannot mint a colliding token for a reused id."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    token = live.live_snapshot_token(database, run_id)
    assert token is not None and token.startswith("delta:")
    _, epoch, change = token.split(":")
    assert len(epoch) == 16  # a 16-char random hex epoch, not the short integer source id
    assert change.isdigit()
