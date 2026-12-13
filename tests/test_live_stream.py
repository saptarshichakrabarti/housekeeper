"""Streaming and durable-marker guards for the PR 6 live reader (``delta/live.py``).

These complement ``test_delta_live_guard.py`` by pinning down the three properties that follow-up changed:

* :func:`live.iter_live_entries` *streams* a validated generation — it builds one output record per
  ``next()`` under a single pinned read snapshot, never a whole-inventory Python list up front;
* abandoning or exhausting that stream always rolls back and closes the pinned snapshot (no leaked read
  transaction, no leaked connection); and
* a run id reused by a purged/restored or rescanned legacy database — whose wholesale-replaced
  ``device_metadata_json`` lost the random fold marker — is refused by every reader even when its id,
  fingerprint and timestamps still match, and is served again only once the exact marker is restored.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3

import pytest

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import live
from housekeeper.delta.store import DeltaStore as _StoreClass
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
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=False)
    return int(scanner.last_run_id)


def _legacy(database, run_id):
    return list(live._iter_legacy_entries(database, run_id))


def _fingerprint(database, run_id):
    row = database.fetch_one(
        "SELECT source_root_fingerprint AS fp FROM scan_runs WHERE id=?", (run_id,)
    )
    return str(row["fp"])


def _mapping_marker(database, run_id):
    store = live._open_store(database)
    try:
        row = store.conn.execute(
            "SELECT marker FROM live_run_map WHERE run_id=?", (run_id,)
        ).fetchone()
        return str(row["marker"]) if row else None
    finally:
        store.close()


def _set_legacy_metadata(database, fingerprint, metadata: dict):
    database.execute(
        "UPDATE source_roots SET device_metadata_json=? WHERE source_fingerprint=?",
        (json.dumps(metadata, sort_keys=True), fingerprint),
    )
    database.connect().commit()


# ---------------------------------------------------------------------------- laziness


def test_iter_live_entries_builds_records_lazily(workspace, monkeypatch):
    """Records are constructed one per ``next()``, never materialised into a whole-inventory list."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert live.live_generation(database, config, run_id) is not None

    legacy = _legacy(database, run_id)
    assert len(legacy) >= 3  # a, a/f1, a/f2, b, b/f3 — more than one row to prove laziness with

    built = {"n": 0}
    real_record = live._live_record

    def counting_record(row):
        built["n"] += 1
        return real_record(row)

    monkeypatch.setattr(live, "_live_record", counting_record)

    gen = live.iter_live_entries(database, config, run_id)
    try:
        first = next(gen)
        assert built["n"] == 1  # exactly one record built so far, not the whole generation
        second = next(gen)
        assert built["n"] == 2
        assert [first, second] == legacy[:2]
    finally:
        gen.close()


def test_iter_live_entries_full_stream_matches_legacy(workspace):
    """Streaming the whole generation yields precisely the legacy inventory, in order."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)


# ----------------------------------------------------------------------------- cleanup


def _spy_close(monkeypatch):
    closed = []
    real = live._close_live_stream

    def spy(store):
        closed.append(store)
        real(store)

    monkeypatch.setattr(live, "_close_live_stream", spy)
    return closed


def test_abandoned_stream_closes_pinned_snapshot(workspace, monkeypatch):
    """Stopping early rolls back and closes the pinned read snapshot — no leaked transaction/connection."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    closed = _spy_close(monkeypatch)
    gen = live.iter_live_entries(database, config, run_id)
    next(gen)  # open the snapshot and emit one live row, then walk away
    gen.close()

    assert len(closed) == 1
    # The connection is closed, so any use of it now raises rather than lingering in a read transaction.
    with pytest.raises(sqlite3.ProgrammingError):
        closed[0].conn.execute("SELECT 1")


def test_exhausted_stream_closes_pinned_snapshot(workspace, monkeypatch):
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    closed = _spy_close(monkeypatch)
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)

    assert len(closed) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        closed[0].conn.execute("SELECT 1")


# --------------------------------------------------------------- mid-stream fault propagates


def test_midstream_fault_propagates_without_duplicating(workspace, monkeypatch):
    """A fault *after* the first live row is raised, not papered over with a fresh legacy read.

    Falling back to legacy mid-stream would re-emit every path the live read already yielded. So once a
    live row is out, a later sidecar error must propagate; only a fault before the first row falls back.
    """
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)

    real_entries = _StoreClass.entries
    calls = {"n": 0}

    def flaky_entries(self, source_id, generation=None):
        calls["n"] += 1
        # The first call is the parity re-hash during validation — let it read cleanly so the generation
        # validates; the second call is the streamed read, where we fault after the first row.
        if calls["n"] == 1:
            yield from real_entries(self, source_id, generation)
            return
        # Close the delegate while the pinned connection is still open, so its cleanup
        # does not run after the store closes (which would raise an unraisable
        # sqlite3.ProgrammingError during generator finalisation).
        with contextlib.closing(real_entries(self, source_id, generation)) as it:
            yield next(it)
            raise sqlite3.OperationalError("injected mid-stream fault")

    monkeypatch.setattr(_StoreClass, "entries", flaky_entries)

    seen = []
    with pytest.raises(sqlite3.OperationalError):
        seen.extend(live.iter_live_entries(database, config, run_id))
    assert len(seen) == 1  # the one row before the fault — no legacy top-up, no duplicates


# ------------------------------------------------------- reused id invalidated by the marker


def test_missing_marker_invalidates_reused_run_id(workspace):
    """A rescanned/restored legacy db whose metadata lost the marker is refused, then re-served when
    the exact marker is restored — proving the correlation is the marker, not the reusable run id."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    fingerprint = _fingerprint(database, run_id)

    # The fold minted a marker, stored it in the mapping and wrote it into the legacy metadata.
    marker = _mapping_marker(database, run_id)
    assert marker
    assert live.live_generation(database, config, run_id) is not None
    assert live.live_snapshot_token(database, run_id) is not None

    # A plain rescan (or a purge/restore) replaces device_metadata_json wholesale, dropping the marker,
    # while the run id, fingerprint and timestamps are all unchanged — the pure reused-id case.
    _set_legacy_metadata(database, fingerprint, {"storage_profile": "ssd"})
    assert live.live_generation(database, config, run_id) is None
    assert live.verify_parity(database, config, run_id) is False
    assert live.live_snapshot_token(database, run_id) is None
    # Still a clean, complete fallback — no duplicated or missing rows.
    assert list(live.iter_live_entries(database, config, run_id)) == _legacy(database, run_id)

    # A *different* workspace's marker must not match either.
    _set_legacy_metadata(
        database, fingerprint, {"storage_profile": "ssd", live._LEGACY_MARKER_KEY: "deadbeef"}
    )
    assert live.live_generation(database, config, run_id) is None

    # Restore exactly the marker the fold recorded (preserving the other metadata) and the mapping is
    # trusted again — the live read returns, coexisting with the storage profile beside it.
    _set_legacy_metadata(
        database, fingerprint, {"storage_profile": "ssd", live._LEGACY_MARKER_KEY: marker}
    )
    assert live.live_generation(database, config, run_id) is not None
    assert live.live_snapshot_token(database, run_id) is not None


def test_fold_marker_coexists_with_other_metadata(workspace):
    """The fold writes its marker with ``json_set``, leaving the scanner's storage profile intact."""
    config, database, tmp_path = workspace
    root = _tree(tmp_path / "drive")
    run_id = _scan(database, config, root)
    fingerprint = _fingerprint(database, run_id)

    row = database.fetch_one(
        "SELECT device_metadata_json AS meta FROM source_roots WHERE source_fingerprint=?",
        (fingerprint,),
    )
    metadata = json.loads(row["meta"])
    assert metadata.get(live._LEGACY_MARKER_KEY) == _mapping_marker(database, run_id)
    assert "storage_profile" in metadata  # the scanner's own key survived the fold's json_set
