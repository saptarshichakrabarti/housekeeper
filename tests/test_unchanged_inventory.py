"""Opt-in reuse of an unchanged inventory (`incremental.reuse_unchanged_inventory`).

Every test drives the real :class:`DriveScanner` against a temporary tree. The contract: when the
feature is on and a rescan changes nothing, no new scan run is generated and not a single
``filesystem_entries`` row is written — the prior complete run stays the current inventory. The instant
anything differs, is added, removed, errored, forced, or the feature is off, the scan falls back to a
normal walk that rewrites the inventory exactly as before.
"""

from __future__ import annotations

import os
import sys
import types

import pytest

from housekeeper.config import load_config, validate_config
from housekeeper.core import counters
from housekeeper.delta.journal import JournalCapabilities
from housekeeper.scanner import DriveScanner


def _tree(root):
    """A small three-directory tree: A, B and C, each with three text files."""
    for name in ("A", "B", "C"):
        directory = root / name
        directory.mkdir(parents=True)
        for index in range(3):
            (directory / f"f{index}.txt").write_text(f"{name}-{index}", encoding="utf-8")
    return root


def _enable(config):
    config.section("incremental")["reuse_unchanged_inventory"] = True
    return config


def _runs(database) -> list[int]:
    return [row["id"] for row in database.fetch_all("SELECT id FROM scan_runs ORDER BY id")]


def _entry_rows(database) -> int:
    row = database.fetch_one("SELECT COUNT(*) AS n FROM filesystem_entries")
    return int(row["n"])


def _max_entry_id(database):
    row = database.fetch_one("SELECT MAX(id) AS m FROM filesystem_entries")
    return row["m"]


def _inventory(database) -> set[str]:
    return {
        row["relative_path"]
        for row in database.fetch_all("SELECT relative_path FROM current_entries")
    }


def _baseline(config, database, root):
    """Scan once with reuse enabled; return the baseline run id."""
    _enable(config)
    scanner = DriveScanner(database, config)
    scanner.scan(root)
    return scanner.last_run_id


# --------------------------------------------------------------------------- the reuse case


def test_unchanged_rescan_reuses_prior_run_and_writes_nothing(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    runs_before = _runs(database)
    rows_before = _entry_rows(database)
    max_id_before = _max_entry_id(database)

    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        result = scanner.scan(root)

    assert counts["inventory_reused_unchanged"] == 1
    # The reused run is the exact prior complete run — no new scan run generated.
    assert scanner.last_run_id == baseline
    assert _runs(database) == runs_before
    # Not one filesystem_entries row was written: same count, same max id.
    assert _entry_rows(database) == rows_before
    assert _max_entry_id(database) == max_id_before
    # Returned counts reflect the reused inventory (3 dirs + 9 files).
    assert result == {"files": 9, "dirs": 3, "symlinks": 0, "errors": 0, "bytes": result["bytes"]}
    assert result["files"] == 9 and result["dirs"] == 3


def test_reuse_records_a_completed_job(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    _baseline(config, database, root)
    DriveScanner(database, config).scan(root)
    job = database.fetch_one(
        "SELECT status,scope_json FROM jobs WHERE job_type='SCAN' ORDER BY id DESC LIMIT 1"
    )
    assert job["status"] == "COMPLETED"
    assert "reused_unchanged_inventory" in job["scope_json"]


def test_repeated_unchanged_rescans_keep_reusing(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    for _ in range(3):
        scanner = DriveScanner(database, config)
        scanner.scan(root)
        assert scanner.last_run_id == baseline
    assert _runs(database) == [baseline]


# --------------------------------------------------------------------------- mutations fall back


def _rescan_is_normal(config, database, root, *, baseline):
    """Assert a rescan produced a fresh run (no reuse) and return the new run id."""
    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline
    assert scanner.last_run_id in _runs(database)
    return scanner.last_run_id


def test_content_change_falls_back_to_normal_scan(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    (root / "A" / "f0.txt").write_text("A-0-much-longer-content", encoding="utf-8")
    _rescan_is_normal(config, database, root, baseline=baseline)


def test_added_file_falls_back(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    (root / "A" / "f9.txt").write_text("new", encoding="utf-8")
    _rescan_is_normal(config, database, root, baseline=baseline)
    assert (root / "A" / "f9.txt").name and "A/f9.txt" in _inventory(database)


def test_removed_file_is_not_hidden_by_reuse(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    (root / "A" / "f1.txt").unlink()
    _rescan_is_normal(config, database, root, baseline=baseline)
    # The deletion must surface — reuse must never conceal a missing entry.
    assert "A/f1.txt" not in _inventory(database)


def test_mtime_only_change_falls_back(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    target = root / "B" / "f0.txt"
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    _rescan_is_normal(config, database, root, baseline=baseline)


def test_permission_change_falls_back(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    os.chmod(root / "C" / "f2.txt", 0o600)
    _rescan_is_normal(config, database, root, baseline=baseline)


# --------------------------------------------------------------------------- errors / uncertainty


def test_unreadable_directory_falls_back(config, database, tmp_path):
    if os.geteuid() == 0:  # pragma: no cover - root bypasses permission bits
        pytest.skip("root can read any directory, so the breaker cannot be exercised")
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    locked = root / "A"
    original = locked.stat().st_mode
    os.chmod(locked, 0o000)
    try:
        scanner = DriveScanner(database, config)
        with counters.recording() as counts:
            scanner.scan(root)
    finally:
        os.chmod(locked, original)
    # An unreadable directory is uncertainty: reuse must not fire; a normal scan runs instead.
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline


# --------------------------------------------------------------------------- opt-out / forced


def test_disabled_by_default_never_reuses(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    # Note: reuse NOT enabled.
    scanner = DriveScanner(database, config)
    scanner.scan(root)
    first = scanner.last_run_id
    scanner2 = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner2.scan(root)
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner2.last_run_id != first
    assert len(_runs(database)) == 2


def test_force_rehash_never_reuses(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner.scan(root, force_rehash=True)
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline


def test_non_incremental_never_reuses(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=False)
    assert scanner.last_run_id != baseline


def test_config_change_since_baseline_falls_back(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    # A changed scan-shaping knob changes the configuration fingerprint, so the baseline no longer
    # describes the same scan and reuse must not fire.
    config.section("scanner")["excluded_names"] = ["f0.txt"]
    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline


# --------------------------------------------------------------------------- trusted journal path


class _FakeJournal:
    def __init__(self, changes: set[str] | None = None) -> None:
        self.capabilities = JournalCapabilities(
            durable_volume_id=True, reports_directories=True
        )
        self.changes = changes or set()
        self._cursor = 0

    def volume_id(self) -> str:
        return "volume-A"

    def current_cursor(self) -> str:
        self._cursor += 1
        return f"cursor-{self._cursor}"

    def changed_directories(self, cursor: str):
        return set(self.changes)


def _install_journal(monkeypatch, journal) -> None:
    module = types.ModuleType("housekeeper.delta.journal_runtime")
    module.get_journal = lambda root: journal  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.delta.journal_runtime", module)


def test_trusted_journal_no_affected_dirs_reuses(config, database, tmp_path, monkeypatch):
    journal = _FakeJournal(changes=set())
    _install_journal(monkeypatch, journal)
    config.section("incremental")["journal_enabled"] = True
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    rows_before = _entry_rows(database)

    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts["inventory_reused_unchanged"] == 1
    assert scanner.last_run_id == baseline
    assert _entry_rows(database) == rows_before


def test_trusted_journal_reporting_change_falls_back(config, database, tmp_path, monkeypatch):
    journal = _FakeJournal(changes={"A"})
    _install_journal(monkeypatch, journal)
    config.section("incremental")["journal_enabled"] = True
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    scanner = DriveScanner(database, config)
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline


# --------------------------------------------------------------------------- config contract


def test_reuse_flag_must_be_boolean():
    cfg = load_config().data
    cfg["incremental"]["reuse_unchanged_inventory"] = "false"
    with pytest.raises(ValueError, match="reuse_unchanged_inventory"):
        validate_config(cfg)


def test_reuse_flag_defaults_off():
    cfg = load_config().data
    assert cfg["incremental"]["reuse_unchanged_inventory"] is False
