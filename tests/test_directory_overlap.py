"""Directory-overlap tests: pure containment/jaccard maths and integration containment."""

from housekeeper.analysers.directory_overlap import (
    calculate_containment,
    calculate_jaccard,
    generate_candidate_directory_pairs,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.scanner import DriveScanner


def test_calculate_containment():
    assert calculate_containment({"a", "b"}, {"a", "b", "c"}) == 1.0
    assert calculate_containment({"a", "b"}, {"a"}) == 0.5
    assert calculate_containment(set(), {"a"}) == 0.0


def test_calculate_jaccard():
    assert calculate_jaccard({"a", "b"}, {"a", "b"}) == 1.0
    assert calculate_jaccard({"a"}, {"b"}) == 0.0


def test_candidate_pairs_only_for_shared_content():
    dir_hashes = {
        1: {"x", "y"},
        2: {"x", "z"},  # shares 'x' with dir 1
        3: {"q"},  # shares nothing -> never a candidate
    }
    pairs = generate_candidate_directory_pairs(dir_hashes)
    assert pairs == {(1, 2)}


def test_candidate_generation_skips_unrelated_directories():
    dir_hashes = {i: {f"unique-{i}"} for i in range(50)}
    assert generate_candidate_directory_pairs(dir_hashes) == set()


def test_full_containment_detected(config, database, tmp_path):
    root = tmp_path / "src"
    older = root / "old"
    newer = root / "new"
    older.mkdir(parents=True)
    newer.mkdir(parents=True)
    for base in (older, newer):
        (base / "a.txt").write_text("content a", encoding="utf-8")
        (base / "b.txt").write_text("content b", encoding="utf-8")
    (newer / "c.txt").write_text("only in newer", encoding="utf-8")
    config.section("directory_overlap")["minimum_files"] = 1
    config.section("directory_overlap")["minimum_bytes"] = 0
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)  # ensure full hashes exist
    run_directory_overlap_analysis(database, config)
    overlaps = database.fetch_all(
        "SELECT * FROM relationships WHERE relationship_type='MOSTLY_CONTAINED_IN'"
    )
    assert overlaps  # 'old' is fully contained in 'new'


def test_shared_hash_fanout_cap_is_64():
    from housekeeper.analysers.directory_overlap import MAX_SHARED_HASH_FANOUT

    assert MAX_SHARED_HASH_FANOUT == 64
    at_cap = {i: {"shared", f"own-{i}"} for i in range(64)}
    over_cap = {i: {"shared", f"own-{i}"} for i in range(65)}
    assert len(generate_candidate_directory_pairs(at_cap)) == 64 * 63 // 2
    assert generate_candidate_directory_pairs(over_cap) == set()


def test_distinctive_content_still_pairs_past_the_cap():
    dirs = {i: {"shared", f"own-{i}"} for i in range(65)}
    dirs[0].add("rare")
    dirs[1].add("rare")
    assert generate_candidate_directory_pairs(dirs) == {(0, 1)}


def test_nested_folders_are_not_compared(config, database, tmp_path):
    root = tmp_path / "src"
    (root / "outer" / "inner").mkdir(parents=True)
    (root / "other").mkdir()
    for base in (root / "outer" / "inner", root / "other"):
        (base / "a.txt").write_text("first body", encoding="utf-8")
        (base / "b.txt").write_text("second body", encoding="utf-8")
    config.section("directory_overlap")["minimum_files"] = 1
    config.section("directory_overlap")["minimum_bytes"] = 0
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    run_directory_overlap_analysis(database, config)
    ids = {
        r["relative_path"]: r["id"]
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries WHERE entry_type='directory'"
        )
    }
    pairs = {
        frozenset((r["source_id"], r["target_id"]))
        for r in database.fetch_all(
            "SELECT * FROM relationships WHERE relationship_type='MOSTLY_CONTAINED_IN'"
        )
    }
    assert frozenset((ids["outer/inner"], ids["other"])) in pairs  # the real copy is still found
    assert frozenset((ids["outer"], ids["outer/inner"])) not in pairs  # parent and child are not


def test_same_relative_path_in_separate_runs_is_not_nested():
    from housekeeper.analysers.directory_overlap import _is_nested

    assert not _is_nested((1, "photos"), (2, "photos"))
    assert not _is_nested((1, "photos"), (1, "photos-old"))
    assert _is_nested((1, "photos"), (1, "photos/2020"))
    assert _is_nested((1, ""), (1, "photos"))
