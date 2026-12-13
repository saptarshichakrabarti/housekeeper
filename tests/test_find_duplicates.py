"""One-drive duplicate search reads only size collisions and never changes review groups."""

import json
import os
from pathlib import Path

from housekeeper.analysers.exact_duplicates import (
    _member_query,
    find_duplicates,
    run_exact_duplicate_analysis,
)
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.cli import main
from housekeeper.scanner import DriveScanner


def test_find_duplicates_reuse_and_verify(tmp_path, capsys):
    source = tmp_path / "source"
    source.mkdir()
    (source / "unique").write_bytes(b"longer")
    (source / "a").write_bytes(b"abc")
    (source / "b").write_bytes(b"abc")
    (source / "other").write_bytes(b"xyz")
    args = ["--workspace", str(tmp_path / "hk"), "find-duplicates", str(source), "--json"]

    def run(*flags):
        assert main([*args, *flags]) == 0
        return json.loads(capsys.readouterr().out)

    first = run()
    assert first["files"] == 4
    assert first["files_hashed"] == 3
    assert first["bytes_hashed"] == 9
    assert first["duplicate_groups"] == 1
    assert first["redundant_bytes"] == 3
    html = Path(first["report"]).read_text()
    assert "1 full-hash groups" in html
    assert "Only copies on this source" in html
    assert ">a</td>" in html and ">b</td>" in html
    second = run("--no-reports")
    assert second["bytes_hashed"] == 0 and second["duplicate_groups"] == 1
    assert "report" not in second
    old = (source / "b").stat()
    (source / "b").write_bytes(b"def")
    os.utime(source / "b", ns=(old.st_atime_ns, old.st_mtime_ns))
    checked = run("--verify")
    assert checked["bytes_hashed"] == 9
    assert checked["duplicate_groups"] == checked["redundant_bytes"] == 0


def test_hard_links_and_scope(config, database, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    for name in ("left", "right"):
        (other / name).write_bytes(b"same")
    DriveScanner(database, config).scan(other)
    run_exact_duplicate_analysis(database, config)
    members = database.fetch_all("SELECT * FROM exact_duplicate_members ORDER BY entry_id")
    assert len(members) == 2
    source = tmp_path / "drive"
    source.mkdir()
    (source / "file").write_bytes(b"same")
    (source / "alias").hardlink_to(source / "file")
    result = find_duplicates(database, config, source)
    assert result["duplicate_groups"] == 1
    assert result["files_hashed"] == result["hard_links_reused"] == 1
    assert result["redundant_bytes"] == 0
    assert "hard link" in Path(result["report"]).read_text()
    assert database.fetch_all("SELECT * FROM exact_duplicate_members ORDER BY entry_id") == members


def test_member_query_seeks_to_content(database):
    sql, params = _member_query(AnalyserScope.for_run(42))
    plan = " ".join(
        row["detail"] for row in database.fetch_all("EXPLAIN QUERY PLAN " + sql, (1, *params))
    )
    assert "idx_link_content" in plan
    assert "LIST SUBQUERY" not in plan


def test_rewrite_with_restored_mtime_invalidates_cached_hash(tmp_path, database, config):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "b"
    (source / "a").write_bytes(b"abc")
    target.write_bytes(b"abc")
    assert find_duplicates(database, config, source, report=False)["duplicate_groups"] == 1
    old = target.stat()
    target.write_bytes(b"xyz")
    os.utime(target, ns=(old.st_atime_ns, old.st_mtime_ns))
    if target.stat().st_ctime_ns == old.st_ctime_ns:
        # Simulate an earlier ctime on filesystems with coarse timestamps or creation time.
        database.execute(
            "UPDATE filesystem_entries SET metadata_changed_at_ns=metadata_changed_at_ns-1 "
            "WHERE relative_path='b'"
        )
        database.connect().commit()
    result = find_duplicates(database, config, source, report=False)
    assert result["duplicate_groups"] == 0
    assert result["bytes_hashed"] == 3
