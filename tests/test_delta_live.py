"""PR 6 production integration: the scanner folds completed runs into a sidecar, readers stay safe.

These exercise the seam in ``delta/live.py`` and its wiring into the scanner and ``reuse``:

* off by default — nothing is folded and every reader is legacy;
* on — a completed scan is folded and the live reader reproduces the legacy inventory exactly;
* the live reader fails closed — a historical run, a stale mapping after rollback, a disabled feature or
  an unwritten mapping all fall back to the legacy table rather than serving a wrong generation;
* a shadow fold error never disturbs the completed scan or the legacy inventory;
* the reuse snapshot token is change-keyed and monotonic across unchanged rescans.
"""

from __future__ import annotations

import hashlib

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, live
from housekeeper.reuse import snapshot_token
from housekeeper.scanner import DriveScanner


@pytest.fixture
def workspace(tmp_path):
    config = load_config(workspace_override=tmp_path / "ws")
    # Deterministic single-threaded walk, matching the rest of the delta suite.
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
    scanner.scan(root)
    return int(scanner.last_run_id)


def _enable(config):
    config.section("incremental")["delta_enabled"] = True
    return config


def _reader_digest(rows):
    """Digest of the uniform reader row shape, so delta and legacy readers can be compared directly."""
    h = hashlib.sha256()
    for r in rows:
        h.update(
            f"{r['relative_path']}\0{r['entry_type']}\0{r['size_bytes']}\0{r['mtime_ns']}\0"
            f"{r['ctime_ns']}\0{r['device_id']}\0{r['inode_or_file_id']}\0{r['nlink']}\n".encode()
        )
    return h.hexdigest()


def _legacy_rows(database, run_id):
    return list(live._iter_legacy_entries(database, run_id))


def test_disabled_by_default_folds_nothing_and_reader_is_legacy(workspace):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    # No sidecar is created, and the reader serves the legacy inventory.
    assert not live.store_path(database).exists()
    assert live.delta_enabled(config) is False
    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False
    rows = list(live.iter_live_entries(database, config, run_id))
    assert rows == _legacy_rows(database, run_id)
    assert len(rows) == database.fetch_one(
        "SELECT COUNT(*) n FROM filesystem_entries WHERE scan_run_id=? AND relative_path<>''",
        (run_id,),
    )["n"]


def test_enabled_scan_folds_and_live_reader_matches_legacy(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    # The scanner folded the completed run into the sidecar automatically.
    assert live.store_path(database).exists()
    generation = live.live_generation(database, config, run_id)
    assert generation is not None and generation >= 1
    # The live reader reproduces the legacy inventory exactly, and the parity guard agrees.
    assert _reader_digest(live.iter_live_entries(database, config, run_id)) == _reader_digest(
        _legacy_rows(database, run_id)
    )
    assert live.verify_parity(database, config, run_id) is True
    # The fold wrote a mapping and a real content digest.
    store = live._open_store(database)
    try:
        row = store.conn.execute(
            "SELECT generation,revision,parity_digest FROM live_run_map WHERE run_id=?", (run_id,)
        ).fetchone()
        assert row["generation"] == generation
        assert row["parity_digest"] == live.legacy_digest(database, run_id)
    finally:
        store.close()


def test_live_reader_follows_changes_and_stays_in_parity(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    _scan(database, config, root)

    (root / "a" / "f1.txt").write_text("one, now substantially longer")  # change
    (root / "b" / "f3.txt").unlink()  # remove
    (root / "a" / "f4.txt").write_text("brand new")  # add
    run2 = _scan(database, config, root)

    generation = live.live_generation(database, config, run2)
    assert generation is not None
    assert live.verify_parity(database, config, run2) is True
    paths = {r["relative_path"] for r in live.iter_live_entries(database, config, run2)}
    assert "a/f4.txt" in paths
    assert "b/f3.txt" not in paths


def test_historical_run_fails_closed_to_legacy(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    (root / "a" / "f1.txt").write_text("a change so run1 is no longer current")
    run2 = _scan(database, config, root)

    # run2 is the current generation; run1 is history.
    assert live.live_generation(database, config, run2) is not None
    assert live.live_generation(database, config, run1) is None
    # The reader still returns run1's own inventory, read from the legacy table.
    assert _reader_digest(live.iter_live_entries(database, config, run1)) == _reader_digest(
        _legacy_rows(database, run1)
    )


def test_mapping_is_revision_correlated_and_fails_closed_after_rollback(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    (root / "a" / "f1.txt").write_text("a regression we will roll back")
    run2 = _scan(database, config, root)

    assert live.live_generation(database, config, run2) is not None

    # Roll the sidecar back to run1's generation out of band. This bumps the revision counter, so the
    # mappings recorded for both runs no longer validate: run2's generation is gone and run1's recorded
    # revision is stale. The reader must now fail closed for both.
    store = live._open_store(database)
    try:
        row = store.conn.execute(
            "SELECT source_id,generation FROM live_run_map WHERE run_id=?", (run1,)
        ).fetchone()
        store.rollback_to(int(row["source_id"]), int(row["generation"]))
    finally:
        store.close()

    assert live.live_generation(database, config, run2) is None
    assert live.live_generation(database, config, run1) is None
    # And the reader still answers correctly, from legacy, for the run that is current again.
    assert _reader_digest(live.iter_live_entries(database, config, run1)) == _reader_digest(
        _legacy_rows(database, run1)
    )


def test_crash_between_promote_and_mapping_falls_back_then_recovers(workspace, monkeypatch):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)  # feature off here: run1 is not auto-folded

    # Fold run1 by hand, but simulate a crash after the promotion commits and before the mapping is
    # written. The generation is current in the store, yet there is no row for the reader to trust.
    _enable(config)

    def boom(*_args, **_kwargs):
        raise RuntimeError("crash after promote, before mapping")

    monkeypatch.setattr(live, "_record_mapping", boom)
    with pytest.raises(RuntimeError):
        live.fold_completed_run(database, config, run1)
    monkeypatch.undo()

    # No mapping exists, so the reader fails closed to the legacy inventory — never the orphan generation.
    assert live.live_generation(database, config, run1) is None
    assert _reader_digest(live.iter_live_entries(database, config, run1)) == _reader_digest(
        _legacy_rows(database, run1)
    )

    # A later scan folds cleanly and the reader recovers — the orphaned generation was harmless.
    (root / "a" / "f2.txt").write_text("a later, clean change")
    run2 = _scan(database, config, root)
    assert live.live_generation(database, config, run2) is not None
    assert live.verify_parity(database, config, run2) is True


def test_shadow_fold_error_never_breaks_the_scan(workspace, monkeypatch):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")

    # Any failure inside the fold is swallowed; the scan still completes and the legacy inventory is whole.
    def explode(*_args, **_kwargs):
        raise RuntimeError("shadow store is on fire")

    monkeypatch.setattr(live, "fold_completed_run", explode)
    counts = DriveScanner(database, config).scan(root)
    assert counts["files"] == 3  # f1, f2, f3

    run_id = int(
        database.fetch_one("SELECT MAX(id) id FROM scan_runs WHERE status='COMPLETE'")["id"]
    )
    assert (
        database.fetch_one(
            "SELECT COUNT(*) n FROM filesystem_entries WHERE scan_run_id=? AND relative_path<>''",
            (run_id,),
        )["n"]
        == 5  # a, a/f1.txt, a/f2.txt, b, b/f3.txt
    )
    # Nothing was folded, so the reader is legacy and parity is (correctly) unavailable.
    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False


def test_opt_out_reverts_to_legacy_reader(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    # Disabling the feature is a complete rollback to legacy: the sidecar still exists on disk, but no
    # reader consults it, and the token derivation stops preferring it.
    config.section("incremental")["delta_enabled"] = False
    assert live.store_path(database).exists()
    assert live.live_generation(database, config, run_id) is None
    assert _reader_digest(live.iter_live_entries(database, config, run_id)) == _reader_digest(
        _legacy_rows(database, run_id)
    )


def test_snapshot_token_is_change_keyed_and_monotonic(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    token1 = snapshot_token(database, run1)
    assert token1.startswith("delta:")  # the delta-backed token is in use

    run2 = _scan(database, config, root)  # identical tree
    token2 = snapshot_token(database, run2)
    assert token2 == token1  # an unchanged rescan does not advance the token

    (root / "a" / "f1.txt").write_text("content that genuinely changed")
    run3 = _scan(database, config, root)
    token3 = snapshot_token(database, run3)
    assert token3 != token1  # a real change does advance it
    assert token3.startswith("delta:")


def test_snapshot_token_falls_back_to_legacy_without_a_sidecar(workspace):
    config, database, tmp_path = workspace  # feature off: no sidecar at all
    root = _tree(tmp_path / "drive")
    run1 = _scan(database, config, root)
    token1 = snapshot_token(database, run1)
    assert not token1.startswith("delta:")  # the legacy derivation is authoritative

    run2 = _scan(database, config, root)
    assert snapshot_token(database, run2) == token1  # still stable across an unchanged rescan


def test_parity_guard_detects_a_diverged_sidecar(workspace):
    config, database, tmp_path = workspace
    _enable(config)
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.verify_parity(database, config, run_id) is True

    # Tamper with a stored version so the sidecar no longer reproduces the legacy inventory. The guard
    # recomputes both digests, so it catches the divergence rather than trusting the fold-time evidence.
    store = DeltaStore(live.store_path(database))
    try:
        store.conn.execute("UPDATE delta_version SET size_bytes=size_bytes+1")
    finally:
        store.close()
    assert live.verify_parity(database, config, run_id) is False
