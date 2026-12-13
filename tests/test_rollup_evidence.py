"""Evidence-based invalidation and conservative fallback for ``rollup_cache``.

Verifies that ``UNCHANGED`` file rows whose ``file_signatures.full_hash`` changed, appeared, or
disappeared between runs still invalidate their ancestor directories, and that an ``UNCHANGED`` file
lacking ``prior_entry_id`` forces a conservative ``None`` fallback rather than risking stale remaps.
"""

from __future__ import annotations

from housekeeper.analysers import incremental_analysis, rollup_cache
from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.hashing import workspace_hash_algorithm
from housekeeper.scanner import DriveScanner

_FIELDS = (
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


def _build_tree(root):
    (root / "alpha" / "inner").mkdir(parents=True)
    (root / "beta").mkdir()
    (root / "gamma").mkdir()
    (root / "alpha" / "a1.txt").write_text("alpha one", encoding="utf-8")
    (root / "alpha" / "inner" / "a2.bin").write_text("alpha two unique payload", encoding="utf-8")
    (root / "beta" / "b1.txt").write_text("shared body", encoding="utf-8")
    (root / "gamma" / "g1.txt").write_text("shared body", encoding="utf-8")


def _enable_delta(config, monkeypatch, generation: int = 1) -> None:
    config.section("incremental")["delta_enabled"] = True
    monkeypatch.setattr(
        incremental_analysis, "_live_generation", lambda database, cfg, run_id: generation
    )


def _run_ids(database) -> list[int]:
    return [int(r["id"]) for r in database.fetch_all("SELECT id FROM scan_runs ORDER BY id")]


def _dir_ids(database, run_id: int) -> dict[str, int]:
    return {
        r["relative_path"]: int(r["id"])
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries "
            "WHERE scan_run_id=? AND entry_type='directory'",
            (run_id,),
        )
    }


def _file_id(database, run_id: int, relative_path: str) -> int:
    row = database.fetch_one(
        "SELECT id FROM filesystem_entries "
        "WHERE scan_run_id=? AND relative_path=? AND entry_type='file'",
        (run_id, relative_path),
    )
    assert row is not None
    return int(row["id"])


def _summaries_for_run(database, run_id: int) -> dict[str, tuple]:
    return {
        r["relative_path"]: tuple(r[k] for k in _FIELDS)
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id WHERE e.scan_run_id=?",
            (run_id,),
        )
    }


def _set_file_hash(database, config, entry_id: int, full_hash: str | None) -> None:
    conn = database.connect()
    if full_hash is None:
        conn.execute("DELETE FROM file_signatures WHERE entry_id=?", (entry_id,))
    else:
        # Fixtures must record the workspace's own algorithm; a hardcoded 'sha256' would mix
        # algorithms with the scanner's BLAKE3 rows and fail the rescan's single-algorithm invariant.
        algorithm = workspace_hash_algorithm(database, config.section("hashing")["algorithm"])
        conn.execute(
            """INSERT INTO file_signatures(entry_id,full_hash,hash_algorithm,hash_status)
               VALUES(?,?,?,'OK')
               ON CONFLICT(entry_id) DO UPDATE
                 SET full_hash=excluded.full_hash,
                     hash_algorithm=excluded.hash_algorithm,hash_status='OK'""",
            (entry_id, full_hash, algorithm),
        )
    conn.commit()


def _setup_unchanged_rescan(config, database, tmp_path, monkeypatch, *, prior_hash: str | None):
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    run1 = _run_ids(database)[0]
    _set_file_hash(database, config, _file_id(database, run1, "alpha/inner/a2.bin"), prior_hash)
    build_directory_summaries(database, config)

    DriveScanner(database, config).scan(root, incremental=True)
    run_exact_duplicate_analysis(database, config)
    run2 = _run_ids(database)[1]
    change = database.fetch_one(
        "SELECT change_status FROM scan_entry_changes WHERE scan_run_id=? AND relative_path=?",
        (run2, "alpha/inner/a2.bin"),
    )
    assert change is not None and change["change_status"] == "UNCHANGED"
    _enable_delta(config, monkeypatch)
    return run1, run2


def _assert_only_alpha_spine_dirty(database, plan: rollup_cache.RollupCachePlan, run2: int) -> None:
    ids = _dir_ids(database, run2)
    dirty_dir_paths = {p for p, i in ids.items() if i in plan.dirty_ids}
    expected_dirty = {"alpha", "alpha/inner"}
    if "" in ids:
        expected_dirty.add("")
    assert dirty_dir_paths == expected_dirty
    for clean in ("beta", "gamma"):
        assert ids[clean] in plan.remap.values()
        assert ids[clean] not in plan.dirty_ids


def test_unchanged_entry_with_changed_file_signature_hash_dirties_ancestors(
    config, database, tmp_path, monkeypatch
):
    """An UNCHANGED file whose full_hash changed invalidates its ancestors and matches rebuild."""
    run1, run2 = _setup_unchanged_rescan(
        config, database, tmp_path, monkeypatch, prior_hash="1" * 64
    )
    _set_file_hash(database, config, _file_id(database, run2, "alpha/inner/a2.bin"), "2" * 64)

    dirty = rollup_cache._dirty_paths(database, run2)
    assert dirty == {"", "alpha", "alpha/inner"}

    plan = rollup_cache.plan_rollup_cache(database, config, run2)
    assert plan is not None
    _assert_only_alpha_spine_dirty(database, plan, run2)

    run_directory_overlap_analysis(database, config)
    incremental = _summaries_for_run(database, run2)
    assert incremental["alpha/inner"] != _summaries_for_run(database, run1)["alpha/inner"]

    build_directory_summaries(database, config, AnalyserScope.for_run(run2))
    assert _summaries_for_run(database, run2) == incremental


def test_unchanged_entry_with_new_file_signature_hash_dirties_ancestors(
    config, database, tmp_path, monkeypatch
):
    """An UNCHANGED file that gains a full_hash invalidates its ancestors and matches rebuild."""
    _run1, run2 = _setup_unchanged_rescan(config, database, tmp_path, monkeypatch, prior_hash=None)
    _set_file_hash(database, config, _file_id(database, run2, "alpha/inner/a2.bin"), "a" * 64)

    dirty = rollup_cache._dirty_paths(database, run2)
    assert dirty == {"", "alpha", "alpha/inner"}

    plan = rollup_cache.plan_rollup_cache(database, config, run2)
    assert plan is not None
    _assert_only_alpha_spine_dirty(database, plan, run2)

    run_directory_overlap_analysis(database, config)
    incremental = _summaries_for_run(database, run2)
    assert incremental["alpha/inner"][3] == 1  # unique_full_hash_count gained

    build_directory_summaries(database, config, AnalyserScope.for_run(run2))
    assert _summaries_for_run(database, run2) == incremental


def test_unchanged_entry_with_missing_file_signature_hash_dirties_ancestors(
    config, database, tmp_path, monkeypatch
):
    """An UNCHANGED file whose full_hash disappeared invalidates its ancestor spine."""
    _run1, run2 = _setup_unchanged_rescan(
        config, database, tmp_path, monkeypatch, prior_hash="b" * 64
    )
    _set_file_hash(database, config, _file_id(database, run2, "alpha/inner/a2.bin"), None)

    dirty = rollup_cache._dirty_paths(database, run2)
    assert dirty == {"", "alpha", "alpha/inner"}

    plan = rollup_cache.plan_rollup_cache(database, config, run2)
    assert plan is not None
    _assert_only_alpha_spine_dirty(database, plan, run2)

    run_directory_overlap_analysis(database, config)
    incremental = _summaries_for_run(database, run2)
    assert incremental["alpha/inner"][3] == 0  # unique_full_hash_count lost

    build_directory_summaries(database, config, AnalyserScope.for_run(run2))
    assert _summaries_for_run(database, run2) == incremental


def test_unchanged_entry_without_prior_entry_id_falls_back_conservatively(
    config, database, tmp_path, monkeypatch
):
    """An UNCHANGED file lacking prior_entry_id is ambiguous and forces a full rebuild."""
    _run1, run2 = _setup_unchanged_rescan(
        config, database, tmp_path, monkeypatch, prior_hash="c" * 64
    )
    conn = database.connect()
    conn.execute(
        "UPDATE scan_entry_changes SET evidence_json='{}' "
        "WHERE scan_run_id=? AND relative_path=? AND change_status='UNCHANGED'",
        (run2, "alpha/inner/a2.bin"),
    )
    conn.commit()

    assert rollup_cache._dirty_paths(database, run2) is None
    assert rollup_cache.plan_rollup_cache(database, config, run2) is None

    run_directory_overlap_analysis(database, config)
    fallback = _summaries_for_run(database, run2)
    assert fallback

    build_directory_summaries(database, config, AnalyserScope.for_run(run2))
    assert _summaries_for_run(database, run2) == fallback


def test_dirty_paths_excludes_changed_file_paths(config, database, tmp_path, monkeypatch):
    """Changed files only accumulate ancestor directory paths, never the file paths themselves."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)

    (root / "alpha" / "inner" / "a2.bin").write_text(
        "alpha two modified with more bytes", encoding="utf-8"
    )
    DriveScanner(database, config).scan(root, incremental=True)
    run_exact_duplicate_analysis(database, config)
    run2 = _run_ids(database)[1]
    _enable_delta(config, monkeypatch)

    dirty = rollup_cache._dirty_paths(database, run2)
    assert dirty is not None
    assert "alpha/inner/a2.bin" not in dirty
    assert {"", "alpha", "alpha/inner"}.issubset(dirty)
