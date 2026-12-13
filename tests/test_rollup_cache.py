"""Incremental directory rollups that survive entry-id reallocation (rollup_cache).

Every test drives the real :class:`DriveScanner`, which allocates a fresh ``filesystem_entries`` row per
run, so the summaries the cache remaps are keyed on genuinely new ids — there is no id-stability trick.
The invariant under test is parity: an incrementally refreshed run must carry exactly the summaries a
full rebuild of that run would, on every field a reader uses, under the new ids.
"""


from housekeeper.analysers import incremental_analysis, rollup_cache
from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.directory_rollup import rollup_run
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.analysers.scope import AnalyserScope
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
    """A tree with several independent subtrees, so a change in one leaves the others clean."""
    (root / "alpha" / "inner").mkdir(parents=True)
    (root / "beta").mkdir()
    (root / "gamma" / "deep" / "deeper").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "alpha" / "a1.txt").write_text("alpha one", encoding="utf-8")
    (root / "alpha" / "inner" / "a2.bin").write_text("alpha two", encoding="utf-8")
    (root / "beta" / "b1.txt").write_text("shared body", encoding="utf-8")
    (root / "beta" / "b2.md").write_text("beta two", encoding="utf-8")
    (root / "gamma" / "g1.txt").write_text("shared body", encoding="utf-8")
    (root / "gamma" / "deep" / "deeper" / "g2.txt").write_text("gamma two", encoding="utf-8")
    (root / "top.txt").write_text("top level", encoding="utf-8")


def _enable_delta(config, monkeypatch, generation=1):
    """Turn the fast path on and pretend the delta layer is live for every run."""
    config.section("incremental")["delta_enabled"] = True
    monkeypatch.setattr(
        incremental_analysis, "_live_generation", lambda database, cfg, run_id: generation
    )


def _run_ids(database):
    return [int(r["id"]) for r in database.fetch_all("SELECT id FROM scan_runs ORDER BY id")]


def _dir_ids(database, run_id):
    return {
        r["relative_path"]: int(r["id"])
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries "
            "WHERE scan_run_id=? AND entry_type='directory'",
            (run_id,),
        )
    }


def _summaries_for_run(database, run_id):
    return {
        r["relative_path"]: tuple(r[k] for k in _FIELDS)
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id WHERE e.scan_run_id=?",
            (run_id,),
        )
    }


def _scan_and_hash(database, config, root, *, incremental):
    DriveScanner(database, config).scan(root, incremental=incremental)
    run_exact_duplicate_analysis(database, config)


def test_incremental_refresh_matches_full_rebuild(config, database, tmp_path, monkeypatch):
    """After a real rescan, the incremental refresh equals a full rebuild on every field and new id."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    _scan_and_hash(database, config, root, incremental=False)
    build_directory_summaries(database, config)

    # A content edit under alpha and a brand-new file under beta: alpha and the root go dirty, the
    # gamma and empty subtrees stay clean and must be remapped.
    (root / "alpha" / "a1.txt").write_text("alpha one, revised and longer", encoding="utf-8")
    (root / "beta" / "b3.txt").write_text("beta three", encoding="utf-8")
    _scan_and_hash(database, config, root, incremental=True)

    run1, run2 = _run_ids(database)
    assert run1 != run2
    _enable_delta(config, monkeypatch)
    run_directory_overlap_analysis(database, config)
    incremental = _summaries_for_run(database, run2)
    assert incremental  # the run was summarised at all

    # New membership: nothing under run2 reuses a run1 entry id.
    run1_ids = set(_dir_ids(database, run1).values())
    run2_summary_ids = {
        int(r["entry_id"])
        for r in database.fetch_all(
            "SELECT d.entry_id FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id WHERE e.scan_run_id=?",
            (run2,),
        )
    }
    assert run2_summary_ids and run2_summary_ids.isdisjoint(run1_ids)
    assert run2_summary_ids == set(_dir_ids(database, run2).values())

    # The ground truth: a full rebuild of exactly run2.
    build_directory_summaries(database, config, AnalyserScope.for_run(run2))
    assert _summaries_for_run(database, run2) == incremental


def test_unchanged_rescan_streams_nothing(config, database, tmp_path, monkeypatch):
    """An identical rescan recomputes no directory: the whole refresh is an id remap."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    _scan_and_hash(database, config, root, incremental=False)
    build_directory_summaries(database, config)
    run1 = _run_ids(database)[0]
    expected = _summaries_for_run(database, run1)

    _scan_and_hash(database, config, root, incremental=True)
    run2 = _run_ids(database)[1]
    _enable_delta(config, monkeypatch)

    calls = []
    real = rollup_cache.rollup_run

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(rollup_cache, "rollup_run", spy)
    run_directory_overlap_analysis(database, config)

    assert calls == []  # nothing streamed
    assert _summaries_for_run(database, run2) == expected  # remapped, value-for-value


def test_plan_remaps_clean_subtrees_and_dirties_only_the_spine(config, database, tmp_path, monkeypatch):
    """A change under alpha dirties alpha and the root only; sibling subtrees are remapped."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    _scan_and_hash(database, config, root, incremental=False)
    build_directory_summaries(database, config)

    (root / "alpha" / "inner" / "a2.bin").write_text("alpha two, grown", encoding="utf-8")
    _scan_and_hash(database, config, root, incremental=True)
    run2 = _run_ids(database)[1]
    _enable_delta(config, monkeypatch)

    plan = rollup_cache.plan_rollup_cache(database, config, run2)
    assert plan is not None
    ids = _dir_ids(database, run2)

    dirty_paths = {p for p, i in ids.items() if i in plan.dirty_ids}
    expected_dirty = {"alpha", "alpha/inner"}
    if "" in ids:  # the synthetic root exists only when the scanner recorded a '' entry
        expected_dirty.add("")
    assert dirty_paths == expected_dirty
    # Every other directory is remapped, not recomputed, and onto its new id.
    for path in ("beta", "gamma", "gamma/deep", "gamma/deep/deeper", "empty"):
        assert ids[path] in plan.remap.values()
        assert ids[path] not in plan.dirty_ids


def test_full_fallback_without_delta(config, database, tmp_path, monkeypatch):
    """With the feature off, or the delta layer absent, no plan is produced (safe full pass)."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    _scan_and_hash(database, config, root, incremental=False)
    build_directory_summaries(database, config)
    (root / "alpha" / "a1.txt").write_text("changed and longer still", encoding="utf-8")
    _scan_and_hash(database, config, root, incremental=True)
    run2 = _run_ids(database)[1]

    # Feature off: None regardless of the delta layer.
    assert rollup_cache.plan_rollup_cache(database, config, run2) is None
    # Feature on but delta layer not live: still None.
    config.section("incremental")["delta_enabled"] = True
    monkeypatch.setattr(incremental_analysis, "_live_generation", lambda *a: None)
    assert rollup_cache.plan_rollup_cache(database, config, run2) is None


def test_first_scan_has_no_baseline(config, database, tmp_path, monkeypatch):
    """A first scan records no change set, so there is nothing to remap from — full pass."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    _scan_and_hash(database, config, root, incremental=False)
    run1 = _run_ids(database)[0]
    _enable_delta(config, monkeypatch)
    assert rollup_cache.plan_rollup_cache(database, config, run1) is None


def test_spill_threshold_is_transparent(config, database, tmp_path):
    """The disk-backed per-file column spill produces byte-for-byte identical rollup rows."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    # Enough files that a threshold of 2 forces several spilled blocks and a mapped read-back.
    for i in range(12):
        (root / "beta" / f"extra_{i}.dat").write_text(f"filler {i}", encoding="utf-8")
    _scan_and_hash(database, config, root, incremental=False)
    run1 = _run_ids(database)[0]
    directories = [
        (int(r["id"]), r["relative_path"])
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries "
            "WHERE scan_run_id=? AND entry_type='directory'",
            (run1,),
        )
    ]
    file_count = database.fetch_one(
        "SELECT COUNT(*) n FROM filesystem_entries WHERE scan_run_id=? AND entry_type='file'",
        (run1,),
    )["n"]
    assert file_count > 2  # the spill path is actually exercised

    in_memory = rollup_run(database, directories, run1, 0)
    spilled = rollup_run(database, directories, run1, 2)
    assert spilled == in_memory
    assert in_memory  # not a vacuous comparison


def test_spill_via_config_is_transparent(config, database, tmp_path):
    """build_directory_summaries honours the config threshold and is identical with or without spill."""
    root = tmp_path / "drive"
    root.mkdir()
    _build_tree(root)
    for i in range(8):
        (root / "gamma" / f"g_extra_{i}.txt").write_text(f"g {i}", encoding="utf-8")
    _scan_and_hash(database, config, root, incremental=False)
    run1 = _run_ids(database)[0]

    build_directory_summaries(database, config)  # default: no spill
    without_spill = _summaries_for_run(database, run1)

    config.section("directory_overlap")["rollup_spill_threshold"] = 3
    build_directory_summaries(database, config)  # same builder, forced through the spill path
    assert _summaries_for_run(database, run1) == without_spill
    assert without_spill
