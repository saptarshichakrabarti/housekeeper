"""End-to-end integration tests for the delta shadow inventory and incremental analysis pipeline.

Exercises the real ``DriveScanner`` (with ``native_walk`` falling back to ``os.scandir`` when no
native core is available), real ``delta.live`` folding and parity validation, real
``plan_exact_remap`` / ``plan_rollup_cache`` planning, ``run_exact_duplicate_analysis``,
``run_directory_overlap_analysis``, actual ``current_*`` views / report context reads, opt-out
parity, and the CLI ``inventory`` vs ``inventory --force-legacy`` JSONL contract.

No faked or stable entry IDs and no monkeypatching of ``delta.live`` or either incremental planner.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.analysers.incremental_analysis import plan_exact_remap
from housekeeper.analysers.rollup_cache import plan_rollup_cache
from housekeeper.cli import main as cli_main
from housekeeper.config import AppConfig, load_config
from housekeeper.core import native_walk
from housekeeper.database import Database
from housekeeper.delta import live
from housekeeper.reports.contexts import (
    build_duplicates_context,
    build_inventory_context,
    build_summary_context,
)
from housekeeper.reuse import snapshot_token
from housekeeper.scanner import DriveScanner

_SUMMARY_FIELDS = (
    "recursive_file_count",
    "recursive_directory_count",
    "recursive_size_bytes",
    "unique_full_hash_count",
    "duplicate_file_count",
    "extension_distribution_json",
    "earliest_modified_at",
    "latest_modified_at",
    "content_signature",
)


@pytest.fixture
def native_fallback_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Ensure ``incremental.native_walk=True`` exercises the real ``os.scandir`` fallback."""
    monkeypatch.setenv("HOUSEKEEPER_CORE", str(tmp_path / "nonexistent-housekeeper-core"))
    native_walk.reset_backends()
    try:
        yield
    finally:
        native_walk.reset_backends()


def _build_disposable_tree(root: Path) -> Path:
    (root / "alpha" / "inner").mkdir(parents=True)
    (root / "beta").mkdir()
    (root / "gamma").mkdir()
    (root / "unchanged" / "sub").mkdir(parents=True)
    (root / "empty").mkdir()

    # Group A (2 copies): untouched across churn.
    (root / "alpha" / "keep_a1.txt").write_text("group-a-shared-content-001", encoding="utf-8")
    (root / "beta" / "keep_a2.txt").write_text("group-a-shared-content-001", encoding="utf-8")

    # Group B (2 copies): one copy deleted during churn -> group must retire.
    (root / "beta" / "retire_b1.txt").write_text("group-b-retire-content-002", encoding="utf-8")
    (root / "gamma" / "retire_b2.txt").write_text("group-b-retire-content-002", encoding="utf-8")

    # Group C (3 copies): one copy deleted during churn -> group shrinks to 2 copies.
    (root / "alpha" / "shrink_c1.txt").write_text("group-c-three-way-content-003", encoding="utf-8")
    (root / "beta" / "shrink_c2.txt").write_text("group-c-three-way-content-003", encoding="utf-8")
    (root / "gamma" / "shrink_c3.txt").write_text("group-c-three-way-content-003", encoding="utf-8")

    # Group D (2 copies): both copies deleted during churn -> group must retire completely.
    (root / "gamma" / "gone_d1.txt").write_text("group-d-vanish-content-004", encoding="utf-8")
    (root / "gamma" / "gone_d2.txt").write_text("group-d-vanish-content-004", encoding="utf-8")

    # Unique files.
    (root / "alpha" / "inner" / "unique_a.txt").write_text("alpha-inner-unique", encoding="utf-8")
    (root / "unchanged" / "sub" / "u1.txt").write_text("unchanged-subtree-unique", encoding="utf-8")
    (root / "top.txt").write_text("top-level-unique", encoding="utf-8")
    return root


def _apply_small_churn(root: Path) -> None:
    (root / "gamma" / "retire_b2.txt").unlink()
    (root / "gamma" / "shrink_c3.txt").unlink()
    (root / "gamma" / "gone_d1.txt").unlink()
    (root / "gamma" / "gone_d2.txt").unlink()
    (root / "alpha" / "inner" / "new_unique.txt").write_text(
        "brand-new-unique-file-after-churn", encoding="utf-8"
    )
    (root / "alpha" / "inner" / "new_dup1.txt").write_text(
        "brand-new-duplicate-pair-005", encoding="utf-8"
    )
    (root / "beta" / "new_dup2.txt").write_text(
        "brand-new-duplicate-pair-005", encoding="utf-8"
    )


def _open_workspace(
    tmp_path: Path, name: str, *, delta_enabled: bool, native_walk_enabled: bool
) -> tuple[AppConfig, Database]:
    config = load_config(workspace_override=tmp_path / name)
    config.section("incremental")["delta_enabled"] = delta_enabled
    config.section("incremental")["native_walk"] = native_walk_enabled
    config.section("performance")["overrides"] = {"traversal_workers": 1}
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _scan(database: Database, config: AppConfig, root: Path, *, incremental: bool) -> int:
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=incremental)
    assert scanner.last_run_id is not None
    return int(scanner.last_run_id)


def _run_entry_ids(database: Database, run_id: int, entry_type: str | None = None) -> set[int]:
    if entry_type is None:
        rows = database.fetch_all(
            "SELECT id FROM filesystem_entries WHERE scan_run_id=?", (run_id,)
        )
    else:
        rows = database.fetch_all(
            "SELECT id FROM filesystem_entries WHERE scan_run_id=? AND entry_type=?",
            (run_id, entry_type),
        )
    return {int(row["id"]) for row in rows}


def _dir_ids_by_path(database: Database, run_id: int) -> dict[str, int]:
    return {
        str(row["relative_path"]): int(row["id"])
        for row in database.fetch_all(
            "SELECT id, relative_path FROM filesystem_entries "
            "WHERE scan_run_id=? AND entry_type='directory'",
            (run_id,),
        )
    }


def _content_id_for_path(database: Database, run_id: int, relative_path: str) -> int:
    row = database.fetch_one(
        """SELECT l.content_object_id AS cid
           FROM filesystem_entries e
           JOIN entry_content_links l ON l.entry_id=e.id
           WHERE e.scan_run_id=? AND e.relative_path=?""",
        (run_id, relative_path),
    )
    assert row is not None
    return int(row["cid"])


def _current_entries_snapshot(database: Database) -> list[tuple[str, str, int]]:
    return [
        (str(row["relative_path"]), str(row["entry_type"]), int(row["size_bytes"] or 0))
        for row in database.fetch_all(
            "SELECT relative_path, entry_type, size_bytes "
            "FROM current_entries ORDER BY relative_path"
        )
    ]


def _current_duplicate_snapshot(database: Database) -> dict[str, tuple[str, tuple[str, ...]]]:
    groups = database.fetch_all(
        """SELECT g.id, g.full_hash, ce.relative_path AS canonical_path
           FROM current_exact_duplicate_groups g
           JOIN current_entries ce ON ce.id=g.canonical_entry_id
           ORDER BY g.full_hash"""
    )
    snapshot: dict[str, tuple[str, tuple[str, ...]]] = {}
    for group in groups:
        members = tuple(
            str(row["relative_path"])
            for row in database.fetch_all(
                """SELECT e.relative_path
                   FROM current_exact_duplicate_members m
                   JOIN current_entries e ON e.id=m.entry_id
                   WHERE m.group_id=?
                   ORDER BY e.relative_path""",
                (int(group["id"]),),
            )
        )
        snapshot[str(group["full_hash"])] = (str(group["canonical_path"]), members)
    return snapshot


def _directory_summaries_snapshot(database: Database, run_id: int) -> dict[str, tuple[Any, ...]]:
    return {
        str(row["relative_path"]): tuple(row[field] for field in _SUMMARY_FIELDS)
        for row in database.fetch_all(
            """SELECT e.relative_path, d.*
               FROM directory_summaries d
               JOIN filesystem_entries e ON e.id=d.entry_id
               WHERE e.scan_run_id=?
               ORDER BY e.relative_path""",
            (run_id,),
        )
    }


def _scalar_int(database: Database, sql: str) -> int:
    row = database.fetch_one(sql)
    assert row is not None
    return int(row["n"])


def _assert_no_stale_group_memberships(
    database: Database, config: AppConfig, run_id: int
) -> None:
    stale_members = database.fetch_all(
        """SELECT m.group_id, m.entry_id, e.scan_run_id, e.relative_path
           FROM exact_duplicate_members m
           JOIN filesystem_entries e ON e.id=m.entry_id
           WHERE e.scan_run_id<>?""",
        (run_id,),
    )
    assert stale_members == []

    stale_canonicals = database.fetch_all(
        """SELECT g.id, g.canonical_entry_id, e.scan_run_id, e.relative_path
           FROM exact_duplicate_groups g
           JOIN filesystem_entries e ON e.id=g.canonical_entry_id
           WHERE e.scan_run_id<>?""",
        (run_id,),
    )
    assert stale_canonicals == []

    stale_edges = database.fetch_all(
        """SELECT r.source_id, r.target_id, e.scan_run_id, e.relative_path
           FROM relationships r
           JOIN filesystem_entries e ON e.id=r.target_id
           WHERE r.relationship_type='EXACT_DUPLICATE_MEMBER'
             AND r.target_type='ENTRY'
             AND e.scan_run_id<>?""",
        (run_id,),
    )
    assert stale_edges == []

    raw_groups = _scalar_int(database, "SELECT COUNT(*) AS n FROM exact_duplicate_groups")
    cur_groups = _scalar_int(database, "SELECT COUNT(*) AS n FROM current_exact_duplicate_groups")
    assert raw_groups == cur_groups

    raw_members = _scalar_int(database, "SELECT COUNT(*) AS n FROM exact_duplicate_members")
    cur_members = _scalar_int(database, "SELECT COUNT(*) AS n FROM current_exact_duplicate_members")
    assert raw_members == cur_members

    summary_ctx = build_summary_context(database, config)
    dup_ctx = build_duplicates_context(database, config)
    assert summary_ctx["exact_duplicate_groups"] == cur_groups
    assert dup_ctx["total_groups"] == cur_groups


def test_unchanged_rescan_remaps_live_delta_duplicates_and_summaries(
    tmp_path: Path, native_fallback_env: None
) -> None:
    root = _build_disposable_tree(tmp_path / "drive")
    config, database = _open_workspace(
        tmp_path, "ws-unchanged", delta_enabled=True, native_walk_enabled=True
    )
    try:
        run1 = _scan(database, config, root, incremental=False)
        assert live.store_path(database).exists()
        gen1 = live.live_generation(database, config, run1)
        assert gen1 == 1
        assert live.verify_parity(database, config, run1) is True
        token1 = snapshot_token(database, run1)
        assert token1.startswith("delta:")

        run_exact_duplicate_analysis(database, config)
        run_directory_overlap_analysis(database, config)
        baseline_dups = _current_duplicate_snapshot(database)
        baseline_summaries = _directory_summaries_snapshot(database, run1)
        assert len(baseline_dups) == 4

        # Unchanged rescan: real scanner allocates brand-new entry IDs (no stable-id fakes).
        run2 = _scan(database, config, root, incremental=True)
        assert run2 != run1
        run1_ids = _run_entry_ids(database, run1)
        run2_ids = _run_entry_ids(database, run2)
        assert run1_ids and run2_ids and run1_ids.isdisjoint(run2_ids)

        gen2 = live.live_generation(database, config, run2)
        assert gen2 == 2
        assert live.verify_parity(database, config, run2) is True
        assert snapshot_token(database, run2) == token1

        # Both incremental planners engage organically against the real live generation.
        exact_plan = plan_exact_remap(database, config, run2)
        assert exact_plan is not None
        assert exact_plan.run_id == run2
        assert exact_plan.generation == gen2
        assert exact_plan.content_ids == frozenset()

        rollup_plan = plan_rollup_cache(database, config, run2)
        assert rollup_plan is not None
        assert rollup_plan.run_id == run2
        assert rollup_plan.generation == gen2
        assert rollup_plan.dirty_ids == frozenset()
        assert set(rollup_plan.remap.values()) == set(_dir_ids_by_path(database, run2).values())

        run_exact_duplicate_analysis(database, config)
        run_directory_overlap_analysis(database, config)

        _assert_no_stale_group_memberships(database, config, run2)
        assert _current_duplicate_snapshot(database) == baseline_dups

        # Live reader agrees with current_entries on every entry.
        live_paths = [
            (r["relative_path"], r["entry_type"], r["size_bytes"])
            for r in live.iter_live_entries(database, config, run2)
        ]
        assert live_paths == _current_entries_snapshot(database)

        # Remapped directory summaries equal both the prior run and a fresh full rebuild.
        remapped_summaries = _directory_summaries_snapshot(database, run2)
        assert remapped_summaries == baseline_summaries
        build_directory_summaries(database, config)
        assert remapped_summaries == _directory_summaries_snapshot(database, run2)

        # Actual current report reads reflect run2 cleanly.
        inv_ctx = build_inventory_context(database, config)
        assert sum(int(row["n"]) for row in inv_ctx["directories"]) == 12
    finally:
        database.close()


def test_small_churn_and_deletions_remap_without_stale_memberships(
    tmp_path: Path, native_fallback_env: None
) -> None:
    root = _build_disposable_tree(tmp_path / "drive")
    config, database = _open_workspace(
        tmp_path, "ws-churn", delta_enabled=True, native_walk_enabled=True
    )
    try:
        run1 = _scan(database, config, root, incremental=False)
        run_exact_duplicate_analysis(database, config)
        run_directory_overlap_analysis(database, config)

        cid_keep_a = _content_id_for_path(database, run1, "alpha/keep_a1.txt")
        cid_retire_b = _content_id_for_path(database, run1, "beta/retire_b1.txt")
        cid_shrink_c = _content_id_for_path(database, run1, "alpha/shrink_c1.txt")
        cid_gone_d = _content_id_for_path(database, run1, "gamma/gone_d1.txt")

        _apply_small_churn(root)
        run2 = _scan(database, config, root, incremental=True)
        gen2 = live.live_generation(database, config, run2)
        assert gen2 == 2
        assert live.verify_parity(database, config, run2) is True
        assert snapshot_token(database, run2) != snapshot_token(database, run1)

        # Real exact remap plan excludes untouched Group A and dirties retired/shrunk/gone groups.
        exact_plan = plan_exact_remap(database, config, run2)
        assert exact_plan is not None
        assert exact_plan.generation == gen2
        assert cid_keep_a not in exact_plan.content_ids
        assert {cid_retire_b, cid_shrink_c, cid_gone_d}.issubset(exact_plan.content_ids)

        # Real rollup cache plan remaps untouched subtrees and dirties only changed ancestor spines.
        rollup_plan = plan_rollup_cache(database, config, run2)
        assert rollup_plan is not None
        assert rollup_plan.generation == gen2
        run2_dirs = _dir_ids_by_path(database, run2)
        for clean_dir in ("unchanged", "unchanged/sub", "empty"):
            assert run2_dirs[clean_dir] in rollup_plan.remap.values()
            assert run2_dirs[clean_dir] not in rollup_plan.dirty_ids
        for dirty_dir in ("alpha", "alpha/inner", "beta", "gamma"):
            assert run2_dirs[dirty_dir] in rollup_plan.dirty_ids

        run_exact_duplicate_analysis(database, config)
        run_directory_overlap_analysis(database, config)

        # Zero stale group memberships, canonical pointers, or relationship edges after deletion.
        _assert_no_stale_group_memberships(database, config, run2)

        # Verify surviving, shrunk, retired, and newly created groups via actual current reads.
        remaining_group_cids = {
            int(row["content_object_id"])
            for row in database.fetch_all(
                "SELECT content_object_id FROM exact_duplicate_groups"
            )
        }
        assert cid_keep_a in remaining_group_cids
        assert cid_shrink_c in remaining_group_cids
        assert cid_retire_b not in remaining_group_cids
        assert cid_gone_d not in remaining_group_cids

        current_dups = _current_duplicate_snapshot(database)
        member_sets = {members for _canonical, members in current_dups.values()}
        assert member_sets == {
            ("alpha/keep_a1.txt", "beta/keep_a2.txt"),
            ("alpha/shrink_c1.txt", "beta/shrink_c2.txt"),
            ("alpha/inner/new_dup1.txt", "beta/new_dup2.txt"),
        }

        dup_ctx = build_duplicates_context(database, config)
        assert dup_ctx["total_groups"] == 3
        ctx_member_sets = {
            tuple(sorted(m["relative_path"] for m in g["members"])) for g in dup_ctx["groups"]
        }
        assert ctx_member_sets == member_sets

        # Incremental directory summaries match a full rebuild on every field.
        incremental_summaries = _directory_summaries_snapshot(database, run2)
        build_directory_summaries(database, config)
        assert incremental_summaries == _directory_summaries_snapshot(database, run2)
    finally:
        database.close()


def test_opt_out_parity_and_midstream_disable(
    tmp_path: Path, native_fallback_env: None
) -> None:
    root = _build_disposable_tree(tmp_path / "drive")
    delta_cfg, delta_db = _open_workspace(
        tmp_path, "ws-delta", delta_enabled=True, native_walk_enabled=True
    )
    legacy_cfg, legacy_db = _open_workspace(
        tmp_path, "ws-legacy", delta_enabled=False, native_walk_enabled=False
    )
    try:
        # Step 1: initial scan + analysis.
        d_run1 = _scan(delta_db, delta_cfg, root, incremental=False)
        l_run1 = _scan(legacy_db, legacy_cfg, root, incremental=False)
        assert not live.store_path(legacy_db).exists()
        assert live.live_generation(legacy_db, legacy_cfg, l_run1) is None
        run_exact_duplicate_analysis(delta_db, delta_cfg)
        run_directory_overlap_analysis(delta_db, delta_cfg)
        run_exact_duplicate_analysis(legacy_db, legacy_cfg)
        run_directory_overlap_analysis(legacy_db, legacy_cfg)

        # Step 2: unchanged rescan.
        d_run2 = _scan(delta_db, delta_cfg, root, incremental=True)
        l_run2 = _scan(legacy_db, legacy_cfg, root, incremental=True)
        assert plan_exact_remap(delta_db, delta_cfg, d_run2) is not None
        assert plan_exact_remap(legacy_db, legacy_cfg, l_run2) is None
        assert plan_rollup_cache(legacy_db, legacy_cfg, l_run2) is None
        run_exact_duplicate_analysis(delta_db, delta_cfg)
        run_directory_overlap_analysis(delta_db, delta_cfg)
        run_exact_duplicate_analysis(legacy_db, legacy_cfg)
        run_directory_overlap_analysis(legacy_db, legacy_cfg)

        # Step 3: small churn + deletions.
        _apply_small_churn(root)
        d_run3 = _scan(delta_db, delta_cfg, root, incremental=True)
        l_run3 = _scan(legacy_db, legacy_cfg, root, incremental=True)
        assert live.live_generation(delta_db, delta_cfg, d_run3) == 3
        assert plan_exact_remap(delta_db, delta_cfg, d_run3) is not None
        assert plan_rollup_cache(delta_db, delta_cfg, d_run3) is not None
        assert plan_exact_remap(legacy_db, legacy_cfg, l_run3) is None
        run_exact_duplicate_analysis(delta_db, delta_cfg)
        run_directory_overlap_analysis(delta_db, delta_cfg)
        run_exact_duplicate_analysis(legacy_db, legacy_cfg)
        run_directory_overlap_analysis(legacy_db, legacy_cfg)

        # Exact parity between delta+native-fallback and pure legacy opt-out.
        assert _current_entries_snapshot(delta_db) == _current_entries_snapshot(legacy_db)
        assert _current_duplicate_snapshot(delta_db) == _current_duplicate_snapshot(legacy_db)
        assert _directory_summaries_snapshot(delta_db, d_run3) == _directory_summaries_snapshot(
            legacy_db, l_run3
        )
        d_summary = build_summary_context(delta_db, delta_cfg)
        l_summary = build_summary_context(legacy_db, legacy_cfg)
        for key in (
            "file_count",
            "byte_count",
            "exact_duplicate_groups",
            "exact_duplicate_bytes",
            "content_objects",
        ):
            assert d_summary[key] == l_summary[key]

        # Step 4: mid-stream opt-out on the delta workspace preserves full parity.
        delta_cfg.section("incremental")["delta_enabled"] = False
        delta_cfg.section("incremental")["native_walk"] = False
        (root / "beta" / "new_dup2.txt").unlink()
        d_run4 = _scan(delta_db, delta_cfg, root, incremental=True)
        l_run4 = _scan(legacy_db, legacy_cfg, root, incremental=True)

        assert live.live_generation(delta_db, delta_cfg, d_run4) is None
        assert plan_exact_remap(delta_db, delta_cfg, d_run4) is None
        assert plan_rollup_cache(delta_db, delta_cfg, d_run4) is None
        assert not snapshot_token(delta_db, d_run4).startswith("delta:")
        assert list(live.iter_live_entries(delta_db, delta_cfg, d_run4)) == list(
            live._iter_legacy_entries(delta_db, d_run4)
        )

        run_exact_duplicate_analysis(delta_db, delta_cfg)
        run_directory_overlap_analysis(delta_db, delta_cfg)
        run_exact_duplicate_analysis(legacy_db, legacy_cfg)
        run_directory_overlap_analysis(legacy_db, legacy_cfg)

        _assert_no_stale_group_memberships(delta_db, delta_cfg, d_run4)
        assert _current_entries_snapshot(delta_db) == _current_entries_snapshot(legacy_db)
        assert _current_duplicate_snapshot(delta_db) == _current_duplicate_snapshot(legacy_db)
        assert _directory_summaries_snapshot(delta_db, d_run4) == _directory_summaries_snapshot(
            legacy_db, l_run4
        )
        assert d_run1 < d_run2 < d_run3 < d_run4
    finally:
        delta_db.close()
        legacy_db.close()


def test_cli_inventory_json_field_parity_live_vs_force_legacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], native_fallback_env: None
) -> None:
    root = _build_disposable_tree(tmp_path / "drive")
    workspace = tmp_path / "ws-cli"
    cfg_path = tmp_path / "housekeeper.yaml"
    cfg_path.write_text(
        "incremental:\n"
        "  delta_enabled: true\n"
        "  native_walk: true\n"
        "performance:\n"
        "  overrides:\n"
        "    traversal_workers: 1\n",
        encoding="utf-8",
    )
    base_args = ["--config", str(cfg_path), "--workspace", str(workspace)]

    assert cli_main([*base_args, "--quiet", "scan", str(root)]) == 0
    capsys.readouterr()

    assert cli_main([*base_args, "inventory"]) == 0
    live_captured = capsys.readouterr()
    assert "live inventory (generation " in live_captured.err

    assert cli_main([*base_args, "inventory", "--force-legacy"]) == 0
    legacy_captured = capsys.readouterr()
    assert "legacy inventory" in legacy_captured.err

    live_records = [
        json.loads(line) for line in live_captured.out.splitlines() if line.strip()
    ]
    legacy_records = [
        json.loads(line) for line in legacy_captured.out.splitlines() if line.strip()
    ]
    assert live_records and len(live_records) == len(legacy_records)
    assert set(live_records[0].keys()) == set(legacy_records[0].keys())
    assert live_records == legacy_records
