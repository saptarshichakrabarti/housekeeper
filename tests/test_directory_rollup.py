"""Rollup summaries must equal the per-directory reference on every field readers use."""

import random

from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    build_directory_summaries_reference,
)
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.scanner import DriveScanner

_FIELDS = (
    "recursive_file_count",
    "recursive_size_bytes",
    "unique_full_hash_count",
    "duplicate_file_count",
    "extension_distribution_json",
    "earliest_modified_at",
    "latest_modified_at",
)


def _summaries(database):
    return {
        r["relative_path"]: tuple(r[k] for k in _FIELDS)
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id"
        )
    }


def _tree(root, seed):
    rng = random.Random(seed)
    names = ["a", "a b", "a-b", "b", "z", "é"]
    for _ in range(60):
        depth = rng.randint(1, 4)
        parts = [rng.choice(names) for _ in range(depth)]
        folder = root.joinpath(*parts)
        folder.mkdir(parents=True, exist_ok=True)
        suffix = rng.choice([".txt", ".bin", "", ".md"])
        (folder / f"f{rng.randint(0, 9)}{suffix}").write_text(
            f"content {rng.randint(0, 25)}", encoding="utf-8"
        )
    (root / "empty" / "deeper").mkdir(parents=True)
    (root / "top.txt").write_text("content 3", encoding="utf-8")


def test_rollup_matches_reference(config, database, tmp_path, monkeypatch):
    root = tmp_path / "src"
    root.mkdir()
    _tree(root, 7)
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    # Remove some signatures so unhashed files appear in counts but not in distinct counts.
    database.connect().execute(
        "UPDATE file_signatures SET full_hash=NULL WHERE entry_id%7=0"
    )
    database.connect().commit()
    build_directory_summaries_reference(database, config)
    expected = _summaries(database)
    assert expected
    build_directory_summaries(database, config)
    assert _summaries(database) == expected


def test_rollup_directory_count_and_signature(config, database, tmp_path):
    root = tmp_path / "src"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "c").mkdir()
    (root / "a" / "b" / "x.txt").write_text("same", encoding="utf-8")
    (root / "a" / "c" / "y.txt").write_text("same", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)
    rows = {
        r["relative_path"]: r
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id"
        )
    }
    assert rows["a"]["recursive_directory_count"] == 2
    assert rows["a"]["unique_full_hash_count"] == 1
    assert rows["a"]["duplicate_file_count"] == 1
    assert rows["a/b"]["content_signature"] == rows["a/c"]["content_signature"]
    assert rows["a/b"]["content_signature"].startswith("v2:")
    assert rows["a"]["content_signature"] == rows["a/b"]["content_signature"]
