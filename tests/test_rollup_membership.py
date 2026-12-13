"""Shared scoped-rollup membership: ``get_directory_hash_set`` and ``_candidate_directory_hash_sets``.

Both now gather a directory's verified-content hash set from one ordered pass per scan run instead of
one descendant query per directory. These tests pin two properties:

* **Parity** — the shared traversal returns byte-for-byte the same sets as the old per-directory
  descendant queries, across empty, repeated, multi-directory and historical (multi-run) cases.
* **Query count** — resolving every candidate directory's set costs one streaming query per run, not
  one per directory, so adding directories to a run does not add queries.
"""

import json

from housekeeper.analysers.directory_overlap import (
    _candidate_directory_hash_sets,
    build_directory_summaries,
    get_directory_hash_set,
)
from housekeeper.analysers.directory_rollup import rollup_hash_sets
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.analysers.scope import resolve_scope
from housekeeper.core import counters
from housekeeper.path_utils import descendant_path_range
from housekeeper.scanner import DriveScanner

# Substring unique to the hash-set streaming query (the rollup-summary stream selects other columns).
_HASH_STREAM = "relative_path,s.full_hash"


def _reference_candidate_sets(database, config, scope):
    """The pre-refactor implementation: one descendant query per candidate directory, run-scoped."""
    runs = sorted(scope.scan_run_ids)
    if not runs and not scope.include_history:
        return {}
    run_filter = ""
    run_params: tuple = ()
    if runs:
        run_filter = " AND e.scan_run_id IN (" + ",".join("?" for _ in runs) + ")"
        run_params = tuple(runs)
    rows = database.fetch_all(
        f"""SELECT ds.entry_id,e.scan_run_id,e.relative_path
           FROM directory_summaries ds JOIN filesystem_entries e ON e.id=ds.entry_id
           WHERE ds.recursive_file_count>=?{run_filter}""",
        (config.section("directory_overlap")["minimum_files"], *run_params),
    )
    result: dict[int, set[str]] = {}
    for row in rows:
        low, high = descendant_path_range(row["relative_path"])
        hashes = {
            r["full_hash"]
            for r in database.fetch_all(
                "SELECT s.full_hash FROM filesystem_entries e JOIN file_signatures s "
                "ON s.entry_id=e.id WHERE e.scan_run_id=? AND e.relative_path>=? "
                "AND e.relative_path<? AND s.full_hash IS NOT NULL",
                (row["scan_run_id"], low, high),
            )
        }
        if hashes:
            result[int(row["entry_id"])] = hashes
    return result


def _reference_directory_set(database, directory_id):
    """The pre-refactor ``get_directory_hash_set``: run-agnostic descendant query over all history."""
    r = database.fetch_one(
        "SELECT relative_path FROM filesystem_entries WHERE id=?", (directory_id,)
    )
    if not r:
        return set()
    low, high = descendant_path_range(r["relative_path"])
    return {
        x["full_hash"]
        for x in database.fetch_all(
            "SELECT s.full_hash FROM filesystem_entries e JOIN file_signatures s "
            "ON s.entry_id=e.id WHERE e.relative_path>=? AND e.relative_path<? "
            "AND s.full_hash IS NOT NULL",
            (low, high),
        )
    }


def _directories(database):
    return {
        r["relative_path"]: r["id"]
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries WHERE entry_type='directory'"
        )
    }


def _build_tree(root):
    """A nested tree with duplicate content within and across directories, plus an empty directory."""
    (root / "backup" / "docs").mkdir(parents=True)
    (root / "live" / "docs").mkdir(parents=True)
    (root / "empty").mkdir()
    # 'backup/docs' is a copy of 'live/docs'; 'live' additionally holds a unique file.
    for base in (root / "backup" / "docs", root / "live" / "docs"):
        (base / "a.txt").write_text("alpha body", encoding="utf-8")
        (base / "b.txt").write_text("beta body", encoding="utf-8")
        (base / "dup.txt").write_text("alpha body", encoding="utf-8")  # repeats a.txt's content
    (root / "live" / "extra.txt").write_text("only in live", encoding="utf-8")
    (root / "top.txt").write_text("root level", encoding="utf-8")


def _prepare(config, database, tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    _build_tree(root)
    config.section("directory_overlap")["minimum_files"] = 1
    config.section("directory_overlap")["minimum_bytes"] = 0
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)
    return root


def test_candidate_sets_match_per_directory_reference(config, database, tmp_path):
    _prepare(config, database, tmp_path)
    scope = resolve_scope(database, None)
    expected = _reference_candidate_sets(database, config, scope)
    assert len(expected) >= 3  # root, backup, backup/docs, live, live/docs — a real fan-out
    assert _candidate_directory_hash_sets(database, config, scope) == expected


def test_candidate_sets_are_one_query_per_run_not_per_directory(config, database, tmp_path):
    _prepare(config, database, tmp_path)
    scope = resolve_scope(database, None)
    # Count candidate directories so the assertion is meaningfully "fewer queries than directories".
    candidate_count = len(_candidate_directory_hash_sets(database, config, scope))
    assert candidate_count > 1
    with counters.recording(patterns={"hash_stream": _HASH_STREAM}) as counts:
        _candidate_directory_hash_sets(database, config, scope)
    assert counts["hash_stream"] == 1  # one scan run in scope -> exactly one streaming pass


def test_get_directory_hash_set_matches_reference_including_empty(config, database, tmp_path):
    _prepare(config, database, tmp_path)
    directories = _directories(database)
    for path, directory_id in directories.items():
        assert get_directory_hash_set(directory_id, database) == _reference_directory_set(
            database, directory_id
        ), path
    assert get_directory_hash_set(directories["empty"], database) == set()
    # A missing id is the empty set, not an error.
    assert get_directory_hash_set(10_000_000, database) == set()


def test_get_directory_hash_set_single_query(config, database, tmp_path):
    _prepare(config, database, tmp_path)
    directory_id = _directories(database)["live"]
    with counters.recording(patterns={"hash_stream": _HASH_STREAM}) as counts:
        get_directory_hash_set(directory_id, database)
    assert counts["hash_stream"] == 1


def test_historical_runs_fold_into_the_set(config, database, tmp_path):
    """Two complete snapshots of one source: the set spans history, exactly as the reference does."""
    root = _prepare(config, database, tmp_path)
    # A second full scan creates a second COMPLETE run of the same source (the historical snapshot).
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)

    # The current-inventory directory ids (latest run); the reference query spans both runs.
    scope = resolve_scope(database, None)
    current_dir_ids = {
        int(r["id"])
        for r in database.fetch_all(
            "SELECT id FROM filesystem_entries WHERE entry_type='directory' "
            "AND scan_run_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(scope.scan_run_ids)),),
        )
    }
    assert current_dir_ids
    for directory_id in current_dir_ids:
        assert get_directory_hash_set(directory_id, database) == _reference_directory_set(
            database, directory_id
        )


def test_rollup_hash_sets_empty_input():
    assert rollup_hash_sets(None, []) == {}
