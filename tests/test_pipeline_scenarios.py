"""Deterministic contracts for the PR 1 measurement scenarios: counts and statuses, never timings.

Each test pins what the corresponding scenario is *for* — the duplicate groups it should find, the
durable state a pause must leave, the change a preserved-mtime rewrite must still be caught as — and
leaves the latency fields unasserted, because wall-clock numbers are observations, not thresholds.
Fixtures are tiny so the suite stays cheap.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
# The scenarios module imports its sibling ``benchmark_pipeline`` by name, so the benchmarks
# directory must be importable before it loads.
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

_SPEC = importlib.util.spec_from_file_location(
    "benchmark_pipeline_scenarios", _BENCH_DIR / "benchmark_pipeline_scenarios.py"
)
assert _SPEC and _SPEC.loader
scenarios = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(scenarios)


def test_registry_lists_every_public_scenario():
    # The CLI and these tests must agree on the scenario set; a function added without registration
    # would silently never run.
    assert set(scenarios.SCENARIOS) == {
        "time_to_first_verified_group",
        "dashboard_p95",
        "pause_to_durable_stop",
        "temp_high_water",
        "sample_vs_forced_oracle",
        "two_sources",
        "one_percent_edits",
        "directory_rename",
        "permission_errors",
        "preserved_mtime",
        "opt_in_metadata_runs",
    }


def test_time_to_first_verified_group_reports_a_real_latency(tmp_path):
    result = scenarios.time_to_first_verified_group(tmp_path, files=40, file_bytes=256)
    assert result["duplicate_groups"] == 20  # paired: one group per pair
    assert result["time_to_first_verified_group_seconds"] > 0
    phases = result["phase_elapsed_seconds"]
    assert phases["scan"] <= phases["identity"] <= phases["group_publication"]


def test_dashboard_p95_returns_ordered_percentiles_per_query(tmp_path):
    result = scenarios.dashboard_p95(tmp_path, files=60, file_bytes=256, iterations=25)
    assert set(result["milliseconds"]) == {
        "overview",
        "inventory",
        "duplicates",
        "entries_keyset_page",
    }
    for stats in result["milliseconds"].values():
        assert stats["n"] == 25
        assert stats["p50"] <= stats["p95"] <= stats["p99"] <= stats["max"]


def test_pause_to_durable_stop_leaves_a_consistent_inventory(tmp_path):
    result = scenarios.pause_to_durable_stop(tmp_path, files=40, file_bytes=256)
    assert result["paused"] is True
    assert result["rescan_run_status"] == "INTERRUPTED"
    assert result["job_status"] == "PAUSED"
    # The current inventory is the earlier complete scan, untouched by the paused rescan.
    assert result["current_inventory_unchanged"] is True
    assert result["rescan_resumable"] is True
    assert result["durable_consistent"] is True


def test_temp_high_water_measures_the_workspace_footprint(tmp_path):
    result = scenarios.temp_high_water(tmp_path, files=40, file_bytes=512)
    assert result["duplicate_groups"] == 0  # same-size-unique: distinct content, no groups
    assert result["workspace_high_water_bytes"] > 0
    assert result["db_high_water_bytes"] > 0


def test_sample_vs_forced_oracle_matches_the_full_hash_and_reads_less(tmp_path):
    result = scenarios.sample_vs_forced_oracle(tmp_path, size=1200)
    assert result["groups_identical"] is True
    assert result["redundant_bytes_identical"] is True
    assert result["duplicate_groups"]["sampled"] == result["duplicate_groups"]["oracle"] == 1
    # The five distinct-prefix files are spared a full read; nothing else is.
    assert result["files_eliminated"] == 5
    assert result["bytes_saved"] == 5 * 1200
    assert result["sampled_bytes"] > 0


def test_two_sources_separate_cross_source_from_within_source_groups(tmp_path):
    result = scenarios.two_sources(tmp_path, file_bytes=800)
    assert result["sources"] == 2
    assert result["total_groups"] == 2
    assert result["cross_source_groups"] == 1
    assert result["within_source_groups"] == 1


def test_one_percent_edits_rehashes_only_the_changed_files(tmp_path):
    result = scenarios.one_percent_edits(tmp_path, files=300, file_bytes=512)
    assert result["files_edited"] == 3
    assert result["first_scan_hashed"] == 300
    assert result["rescan_changes"].get("UNCHANGED") == 297
    assert result["rescan_changes"].get("CONTENT_POSSIBLY_CHANGED") == 3
    assert result["rescan_files_rehashed"] == 3
    assert result["only_changed_rehashed"] is True


def test_directory_rename_is_detected_as_a_move(tmp_path):
    result = scenarios.directory_rename(tmp_path, files=30, file_bytes=512)
    assert result["move_candidates_under_new_name"] == 30
    assert result["all_moves_detected"] is True
    # The renamed directory ``alpha`` itself goes MISSING alongside its 30 files, so 31 entries
    # disappear from the old path, not 30 — the directory entry is inventoried too.
    assert result["rescan_changes"].get("MISSING") == 31


def test_permission_errors_are_recorded_and_the_scan_still_completes(tmp_path):
    result = scenarios.permission_errors(tmp_path, readable_files=15, file_bytes=256)
    assert result["run_status"] == "COMPLETE"
    assert result["completed_despite_errors"] is True
    if result["permission_enforced"]:
        assert result["scan_errors"] >= 1
        assert result["failed_directories"] >= 1
        # The readable part of the tree is inventoried in full despite the locked subtree.
        assert result["readable_files_inventoried"] == 15
    else:  # root or a mode-ignoring filesystem: the restriction could not be applied
        assert result["readable_files_inventoried"] >= 15


def test_preserved_mtime_rewrite_is_still_detected(tmp_path):
    result = scenarios.preserved_mtime(tmp_path, file_bytes=1024)
    assert result["change_status"] == "CONTENT_POSSIBLY_CHANGED"
    assert result["change_detected"] is True
    # The stale digest must not be carried forward: the file was rehashed to its new content.
    assert result["stale_hash_rejected"] is True


def test_opt_in_metadata_runs_analyse_once_then_reuse(tmp_path):
    result = scenarios.opt_in_metadata_runs(tmp_path, files=20)
    assert result["first_run"]["completed"] == 10  # half the files duplicate the other half
    assert result["first_run"]["errors"] == 0
    assert result["artifacts_completed"] == 10
    assert result["second_run"]["completed"] == 0
    assert result["second_run"]["skipped"] == 10
    assert result["artifacts_reused_on_rerun"] is True


def test_default_fixtures_leave_no_locked_directory_behind(tmp_path):
    # A permission scenario that failed to restore mode bits would make cleanup impossible; prove the
    # tree is fully traversable afterwards.
    scenarios.permission_errors(tmp_path, readable_files=5, file_bytes=128)
    for path in tmp_path.rglob("*"):
        if path.is_dir():
            assert os.access(path, os.R_OK | os.X_OK)
