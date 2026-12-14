"""Conservative coverage evidence: both sides verified, volume evidence, selection, no double counts."""

from __future__ import annotations

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.coverage import coverage, resolve_selection, source_roots
from housekeeper.reports.generator import generate_report
from housekeeper.scanner import DriveScanner


def _drives(config, database, tmp_path, layout: dict[str, dict[str, str]]) -> dict[str, int]:
    scanner = DriveScanner(database, config)
    for name, files in layout.items():
        root = tmp_path / name
        root.mkdir()
        for filename, text in files.items():
            (root / filename).write_text(text, encoding="utf-8")
        scanner.scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    return {item["name"]: item["id"] for item in source_roots(database)}


def _execute(database, sql, params=()):
    database.connect().execute(sql, params)
    database.connect().commit()


def test_target_side_without_verified_link_does_not_cover(config, database, tmp_path):
    ids = _drives(config, database, tmp_path, {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}})
    assert coverage(database, ids["a"])["buckets"]["covered"]["count"] == 1
    _execute(
        database,
        """UPDATE entry_content_links SET hash_verified=0 WHERE entry_id IN (
             SELECT id FROM current_entries WHERE source_root_id=?)""",
        (ids["b"],),
    )
    result = coverage(database, ids["a"])
    assert result["buckets"]["covered"]["count"] == 0
    assert result["buckets"]["unique"]["count"] == 1  # a itself is verified; no verified match found
    assert any("no verified hash" in note for note in result["caveats"])  # target incompleteness shown


def test_source_side_unverified_link_is_unknown(config, database, tmp_path):
    ids = _drives(config, database, tmp_path, {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}})
    _execute(
        database,
        """UPDATE entry_content_links SET link_status='STALE' WHERE entry_id IN (
             SELECT id FROM current_entries WHERE source_root_id=?)""",
        (ids["a"],),
    )
    result = coverage(database, ids["a"])
    assert result["buckets"]["unknown"]["count"] == 1
    assert result["buckets"]["covered"]["count"] == 0


def test_size_disagreement_between_entry_and_content_is_unknown(config, database, tmp_path):
    ids = _drives(config, database, tmp_path, {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}})
    _execute(database, "UPDATE content_objects SET size_bytes=size_bytes+1")
    result = coverage(database, ids["a"])
    assert result["buckets"]["unknown"]["count"] == 1
    assert result["buckets"]["covered"]["count"] == 0


def test_same_volume_and_independent_evidence_are_separated(config, database, tmp_path):
    ids = _drives(
        config,
        database,
        tmp_path,
        {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}},
    )
    # Volume identity missing on both: a match exists, but it is not independent evidence.
    _execute(database, "UPDATE source_roots SET filesystem_uuid=NULL")
    evidence = coverage(database, ids["a"])["evidence"]
    assert evidence["volume_unknown"]["count"] == 1 and evidence["independent"]["count"] == 0
    _execute(database, "UPDATE source_roots SET filesystem_uuid='vol-1'")
    evidence = coverage(database, ids["a"])["evidence"]
    assert evidence["same_volume"]["count"] == 1 and evidence["independent"]["count"] == 0
    _execute(database, "UPDATE source_roots SET filesystem_uuid='vol-2' WHERE id=?", (ids["b"],))
    result = coverage(database, ids["a"])
    assert result["evidence"]["independent"]["count"] == 1
    assert result["buckets"]["covered"]["count"] == 1


def test_file_matching_several_targets_is_counted_once(config, database, tmp_path):
    ids = _drives(
        config,
        database,
        tmp_path,
        {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}, "c": {"x.txt": "same"}},
    )
    result = coverage(database, ids["a"], against=[ids["b"], ids["c"]])
    assert result["buckets"]["covered"]["count"] == 1
    assert result["total_files"] == 1
    assert [item["matched_files"] for item in result["by_target"]] == [1, 1]
    assert sum(result["evidence"][kind]["count"] for kind in result["evidence"]) == 1


def test_selection_is_validated_and_excludes_self(config, database, tmp_path):
    ids = _drives(config, database, tmp_path, {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}})
    source, targets, rejected = resolve_selection(
        database, ids["a"], [ids["a"], ids["b"], ids["b"], 9999]
    )
    assert (source, targets, rejected) == (ids["a"], [ids["b"]], [9999])
    with pytest.raises(ValueError):
        resolve_selection(database, 9999)
    result = coverage(database, ids["a"], against=[9999])
    assert result["buckets"]["covered"]["count"] == 0  # invalid target never widens to "everything"
    assert result["rejected_against"] == [9999]


def test_result_carries_snapshot_scope_and_caveats(config, database, tmp_path):
    ids = _drives(
        config,
        database,
        tmp_path,
        {"a": {"x.txt": "same", "solo.txt": "only here"}, "b": {"x.txt": "same"}},
    )
    result = coverage(database, ids["a"])
    assert result["info"]["files"] == 2 and result["info"]["snapshot_at"]
    assert result["targets"][0]["name"] == "b"
    assert result["unique_files"] or result["buckets"]["unknown"]["count"]
    if result["buckets"]["unique"]["count"]:
        assert any("not proof of uniqueness" in note for note in result["caveats"])


def test_report_states_evidence_limits(config, database, tmp_path):
    _drives(config, database, tmp_path, {"a": {"x.txt": "same"}, "b": {"x.txt": "same"}})
    html = generate_report("coverage", database, config).read_text(encoding="utf-8")
    assert "not proof that" in html
    assert "independent storage" in html
    assert html.lower().count("safe to delete") == 1
