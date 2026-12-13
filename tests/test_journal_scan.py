"""Journal-assisted narrowed rescans in the real scanner (opt-in `incremental.journal_enabled`).

Every test drives the real :class:`DriveScanner` against a temporary tree with a *fake* change journal
installed where the out-of-tree adapter would live (``housekeeper.delta.journal_runtime.get_journal``).
The contract under test is that a narrowed rescan produces an inventory identical to a full walk of the
same tree, and that every doubt falls back to a full walk.
"""

from __future__ import annotations

import sys
import types

import pytest

from housekeeper.config import load_config
from housekeeper.core import counters
from housekeeper.database import Database
from housekeeper.delta.journal import JournalCapabilities, JournalGap
from housekeeper.jobs import JobPaused
from housekeeper.scanner import DriveScanner


class FakeJournal:
    """A scriptable :class:`~housekeeper.delta.journal.ChangeJournal` for the tests.

    ``changes`` is the set of relative directory paths ``changed_directories`` reports; ``gap`` makes it
    raise :class:`JournalGap`; ``volume`` is the durable id compared against the stored cursor.
    ``current_cursor`` advances each time it is read, so a test can tell one scan's stored cursor from
    the next.
    """

    def __init__(self, volume: str = "volume-A") -> None:
        self.capabilities = JournalCapabilities(durable_volume_id=True, reports_directories=True)
        self.volume = volume
        self.changes: set[str] = set()
        self.gap = False
        self._cursor = 0
        self.cursor_reads = 0
        self.changed_queries: list[str] = []

    def volume_id(self) -> str | None:
        return self.volume

    def current_cursor(self) -> str:
        self.cursor_reads += 1
        self._cursor += 1
        return f"cursor-{self._cursor}"

    def changed_directories(self, cursor: str):
        self.changed_queries.append(cursor)
        if self.gap:
            raise JournalGap("simulated journal gap")
        return set(self.changes)


def _install_journal(monkeypatch, journal: FakeJournal) -> None:
    module = types.ModuleType("housekeeper.delta.journal_runtime")
    module.get_journal = lambda root: journal  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.delta.journal_runtime", module)


def _tree(root):
    """A small three-directory tree: A, B and C, each with three text files."""
    for name in ("A", "B", "C"):
        directory = root / name
        directory.mkdir(parents=True)
        for index in range(3):
            (directory / f"f{index}.txt").write_text(f"{name}-{index}", encoding="utf-8")
    return root


def _inventory(database) -> dict:
    """The current inventory as a path -> stat tuple map, for entry-for-entry comparison."""
    return {
        row["relative_path"]: (
            row["entry_type"],
            row["size_bytes"],
            row["is_hidden"],
            row["is_symlink"],
            row["modified_at_ns"],
        )
        for row in database.fetch_all(
            "SELECT relative_path,entry_type,size_bytes,is_hidden,is_symlink,modified_at_ns "
            "FROM current_entries"
        )
    }


def _full_scan(tmp_path, name: str, root):
    """A fresh workspace that full-walks ``root`` once, for use as the parity oracle."""
    config = load_config(workspace_override=tmp_path / name)
    database = Database(config.database_path)
    database.initialize()
    DriveScanner(database, config).scan(root, incremental=False)
    return database


def _cursor_row(database, run_id: int):
    return database.fetch_one(
        "SELECT volume_id,cursor,config_hash FROM scan_journal_cursors WHERE scan_run_id=?",
        (run_id,),
    )


@pytest.fixture
def journal(monkeypatch):
    j = FakeJournal()
    _install_journal(monkeypatch, j)
    return j


@pytest.fixture
def enabled(config):
    config.section("incremental")["journal_enabled"] = True
    return config


# --------------------------------------------------------------------------- baseline & cursor


def test_baseline_full_walk_stores_cursor(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)
    # The first journal-assisted scan is a full walk (no prior cursor) but records the pre-walk cursor
    # keyed by the completed run, so the next scan can narrow from it.
    row = _cursor_row(database, scanner.last_run_id)
    assert row is not None
    assert row["volume_id"] == "volume-A"
    assert row["cursor"] == "cursor-1"
    assert len(_inventory(database)) == 12  # 3 dirs + 9 files


def test_cursor_captured_before_the_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    # current_cursor is read exactly once per scan, at capture time, before any directory is read.
    DriveScanner(database, enabled).scan(root)
    assert journal.cursor_reads == 1


# --------------------------------------------------------------------------- narrowing is correct


def _baseline_then_change(enabled, database, journal, root):
    """Full-walk ``root``, then mutate directory A and point the journal at it; return nothing."""
    DriveScanner(database, enabled).scan(root)
    (root / "A" / "f0.txt").write_text("A-0-modified-and-longer", encoding="utf-8")  # changed
    (root / "A" / "f3.txt").write_text("A-3-brand-new", encoding="utf-8")  # added
    (root / "A" / "f1.txt").unlink()  # removed
    journal.changes = {"A"}


def test_narrowed_rescan_matches_a_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    _baseline_then_change(enabled, database, journal, root)

    scanner = DriveScanner(database, enabled)
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts["journal_narrowed_scans"] == 1

    # Entry for entry, the narrowed run equals a full walk of the final tree.
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_narrowed_rescan_records_the_right_changes(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    _baseline_then_change(enabled, database, journal, root)
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)
    run = scanner.last_run_id

    changes = {
        row["relative_path"]: row["change_status"]
        for row in database.fetch_all(
            "SELECT relative_path,change_status FROM scan_entry_changes WHERE scan_run_id=?", (run,)
        )
    }
    assert changes["A/f0.txt"] == "CONTENT_POSSIBLY_CHANGED"
    assert changes["A/f3.txt"] == "NEW"
    assert changes["A/f1.txt"] == "MISSING"
    # Copied-forward entries under untouched directories are UNCHANGED, not re-reported.
    assert changes["B/f0.txt"] == "UNCHANGED"
    assert changes["C/f2.txt"] == "UNCHANGED"


def test_narrowing_only_stats_the_reported_subtree(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    _baseline_then_change(enabled, database, journal, root)
    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)
    # A holds at most four entries after the edit; B and C (six files + two dirs) are never stat-ed.
    assert counts["stat_calls"] <= 5


def test_copied_forward_signatures_are_reused(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    baseline = database.fetch_one("SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1")["id"]
    # Attach a verified content hash to an untouched file, exactly as the hashing stage would.
    entry = database.fetch_one(
        "SELECT id FROM filesystem_entries WHERE scan_run_id=? AND relative_path='B/f0.txt'",
        (baseline,),
    )["id"]
    database.connect().execute(
        "INSERT INTO file_signatures(entry_id,full_hash,hash_algorithm,hash_status,full_hash_computed_at)"
        " VALUES(?,?,?,?,CURRENT_TIMESTAMP)",
        (entry, "deadbeef", "blake3", "OK"),
    )
    database.connect().commit()

    (root / "A" / "f0.txt").write_text("changed", encoding="utf-8")
    journal.changes = {"A"}
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)

    carried = database.fetch_one(
        "SELECT s.full_hash FROM file_signatures s JOIN filesystem_entries e ON e.id=s.entry_id "
        "WHERE e.scan_run_id=? AND e.relative_path='B/f0.txt'",
        (scanner.last_run_id,),
    )
    assert carried is not None and carried["full_hash"] == "deadbeef"


def test_nothing_changed_copies_whole_inventory_without_walking(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    journal.changes = set()  # the journal reports no changed directories

    with counters.recording() as counts:
        scanner = DriveScanner(database, enabled)
        scanner.scan(root)
    assert counts["journal_narrowed_scans"] == 1
    assert counts["stat_calls"] == 0  # not a single directory is re-read
    assert len(_inventory(database)) == 12


# --------------------------------------------------------------------------- fall back to full walk


def test_journal_gap_forces_a_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    # A file in an *unreported* directory changes on disk; only a full walk would notice.
    (root / "B" / "f0.txt").write_text("secretly-much-longer-content", encoding="utf-8")
    journal.gap = True

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)
    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_volume_mismatch_forces_a_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("secretly-much-longer-content", encoding="utf-8")
    journal.changes = {"A"}
    journal.volume = "a-different-volume"  # remounted / different drive since the cursor

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)
    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_config_change_forces_a_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("secretly-much-longer-content", encoding="utf-8")
    journal.changes = {"A"}
    # Any configuration change since the cursor was taken invalidates narrowing.
    enabled.section("reporting")["large_file_threshold_bytes"] = 123

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)
    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_force_rehash_ignores_the_journal(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("secretly-much-longer-content", encoding="utf-8")
    journal.changes = {"A"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root, force_rehash=True)
    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_disabled_by_default_touches_no_journal(config, database, tmp_path):
    """Without the opt-in flag the journal module is never even imported."""
    sentinel = types.ModuleType("housekeeper.delta.journal_runtime")

    def explode(root):
        raise AssertionError("journal consulted while the feature was disabled")

    sentinel.get_journal = explode  # type: ignore[attr-defined]
    original = sys.modules.get("housekeeper.delta.journal_runtime")
    sys.modules["housekeeper.delta.journal_runtime"] = sentinel
    try:
        root = _tree(tmp_path / "src")
        DriveScanner(database, config).scan(root)  # config has no journal_enabled key
        assert database.fetch_one(
            "SELECT COUNT(*) n FROM sqlite_master WHERE type='table' AND name='scan_journal_cursors'"
        )["n"] == 0
    finally:
        if original is None:
            del sys.modules["housekeeper.delta.journal_runtime"]
        else:
            sys.modules["housekeeper.delta.journal_runtime"] = original


# --------------------------------------------------------------------------- never advance on failure


def test_interrupted_narrowed_run_stores_no_cursor(enabled, database, journal, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    baseline = database.fetch_one("SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1")["id"]
    (root / "A" / "f0.txt").write_text("changed", encoding="utf-8")
    journal.changes = {"A"}

    # The walk of the one reported directory is interrupted after the narrowed baseline was staged.
    def boom(directory, sort_limit):
        raise JobPaused("simulated interruption")

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(boom))
    scanner = DriveScanner(database, enabled)
    with pytest.raises(JobPaused):
        scanner.scan(root)

    run = scanner.last_run_id
    assert database.fetch_one("SELECT status FROM scan_runs WHERE id=?", (run,))["status"] == "INTERRUPTED"
    # No cursor is stored for an incomplete run, so the next scan re-derives from the last full run.
    assert _cursor_row(database, run) is None
    assert _cursor_row(database, baseline) is not None


def test_missing_reported_directory_is_handled(enabled, database, journal, tmp_path):
    """A reported directory that was deleted outright is reconciled, not walked."""
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    import shutil

    shutil.rmtree(root / "A")  # the whole reported directory is gone
    journal.changes = {"A"}
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)

    inventory = _inventory(database)
    assert not any(path == "A" or path.startswith("A/") for path in inventory)
    # B and C survive untouched.
    assert "B/f0.txt" in inventory and "C/f2.txt" in inventory
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert inventory == _inventory(oracle)
    finally:
        oracle.close()
