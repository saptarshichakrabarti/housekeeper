"""Quickstart over a rescan that reused an unchanged inventory.

When ``incremental.reuse_unchanged_inventory`` is on and a re-run's tree is byte-for-metadata
identical to the last scan, the scanner generates no new scan run and reuses the prior one. The
newest run's own ``scan_entry_changes`` then describe what changed when *it* was first taken, not
this rescan — so quickstart must report zero actual changed entries and a since-last-scan digest
with no stale changes. A ``--full`` run, and any real mutation, must fall back to a normal scan.
"""

from __future__ import annotations

from pathlib import Path

from housekeeper.config import load_config
from housekeeper.core import counters
from housekeeper.database import Database
from housekeeper.quickstart import run_quickstart


def _drive(tmp_path: Path) -> Path:
    root = tmp_path / "drive"
    original = root / "Original"
    backup = root / "Backup"
    original.mkdir(parents=True)
    backup.mkdir(parents=True)
    for name in ("one.txt", "two.txt", "three.txt"):
        (original / name).write_text(f"shared content {name}", encoding="utf-8")
        (backup / name).write_text(f"shared content {name}", encoding="utf-8")
    (original / "main.py").write_text("print('unique')", encoding="utf-8")
    return root


def _fresh(tmp_path: Path, *, reuse: bool, name: str = "ws"):
    config = load_config(workspace_override=tmp_path / name)
    config.section("incremental")["reuse_unchanged_inventory"] = reuse
    database = Database(config.database_path)
    database.initialize()
    return database, config


def _runs(database) -> list[int]:
    return [row["id"] for row in database.fetch_all("SELECT id FROM scan_runs ORDER BY id")]


def _quickstart(database, config, root, **kwargs):
    return run_quickstart(database, config, root, generate_reports=False, **kwargs)


# --------------------------------------------------------------------------- the reuse case


def test_unchanged_rerun_reports_zero_changed_and_a_clean_digest(tmp_path):
    root = _drive(tmp_path)
    database, config = _fresh(tmp_path, reuse=True)
    _quickstart(database, config, root)
    baseline_runs = _runs(database)

    with counters.recording() as counts:
        summary = _quickstart(database, config, root)

    # The scanner reused the prior run: no new scan run, same current inventory.
    assert counts["inventory_reused_unchanged"] == 1
    assert _runs(database) == baseline_runs
    assert summary["scan_run_id"] == baseline_runs[-1]

    # Zero actual changed entries, not the prior run's stale change rows.
    assert summary["changed_entries"] == 0

    # The since-last-scan digest shows no stale changes.
    changes = summary["changes"]
    assert changes.get("reused_unchanged_inventory") is True
    assert changes.get("buckets") == {}
    assert changes.get("largest") == {}


def test_repeated_unchanged_reruns_keep_reusing(tmp_path):
    root = _drive(tmp_path)
    database, config = _fresh(tmp_path, reuse=True)
    _quickstart(database, config, root)
    baseline_runs = _runs(database)

    for _ in range(3):
        with counters.recording() as counts:
            summary = _quickstart(database, config, root)
        assert counts["inventory_reused_unchanged"] == 1
        assert summary["changed_entries"] == 0
        assert _runs(database) == baseline_runs


# --------------------------------------------------------------------------- fall-back cases


def test_full_rerun_does_not_reuse(tmp_path):
    root = _drive(tmp_path)
    database, config = _fresh(tmp_path, reuse=True)
    _quickstart(database, config, root)
    baseline_runs = _runs(database)

    with counters.recording() as counts:
        summary = _quickstart(database, config, root, full=True)

    # A full run rewrites the inventory: a new scan run, no reuse.
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert len(_runs(database)) == len(baseline_runs) + 1
    assert summary["mode"] == "full"


def test_mutation_falls_back_and_reports_real_changes(tmp_path):
    root = _drive(tmp_path)
    database, config = _fresh(tmp_path, reuse=True)
    _quickstart(database, config, root)
    baseline_runs = _runs(database)

    (root / "Original" / "added.txt").write_text("brand new", encoding="utf-8")
    with counters.recording() as counts:
        summary = _quickstart(database, config, root)

    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert len(_runs(database)) == len(baseline_runs) + 1
    # A real change is reported, and the digest is a genuine diff (not the reused view).
    assert summary["changed_entries"] and summary["changed_entries"] >= 1
    assert summary["changes"].get("reused_unchanged_inventory") is None


def test_reuse_disabled_never_reuses(tmp_path):
    root = _drive(tmp_path)
    database, config = _fresh(tmp_path, reuse=False)
    _quickstart(database, config, root)
    baseline_runs = _runs(database)

    with counters.recording() as counts:
        summary = _quickstart(database, config, root)

    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert len(_runs(database)) == len(baseline_runs) + 1
    assert summary["changes"].get("reused_unchanged_inventory") is None
