"""Optional DuckDB analytics: SQLite reference parity, scoping, timings and fallback."""

from __future__ import annotations

import importlib.util

import pytest

from housekeeper.analysers.scope import AnalyserScope, current_inventory_runs
from housekeeper.database import Database
from housekeeper.reports import duckdb_analytics as analytics

HAS_DUCKDB = importlib.util.find_spec("duckdb") is not None
requires_duckdb = pytest.mark.skipif(not HAS_DUCKDB, reason="duckdb not installed")


def _seed(database: Database) -> int:
    """A small inventory: two verified duplicate groups plus a unique file, one COMPLETE run."""
    conn = database.connect()
    source = conn.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES('t','fp','/synthetic') RETURNING id"
    ).fetchone()[0]
    run = database.create_scan_run("/synthetic", "fp", "test")
    files = [
        # (path, suffix, size, content_object_id) — shared content id means a duplicate.
        ("/synthetic/a.txt", ".txt", 100, 1),
        ("/synthetic/b.txt", ".txt", 100, 1),
        ("/synthetic/c.txt", ".txt", 100, 1),
        ("/synthetic/sub/d.log", ".log", 500, 2),
        ("/synthetic/sub/e.log", ".log", 500, 2),
        ("/synthetic/unique.bin", ".bin", 7, 3),
    ]
    for cid, size in {(1, 100), (2, 500), (3, 7)}:
        conn.execute(
            "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) "
            "VALUES(?,?,?,?)",
            (cid, "sha256", f"{cid:064x}", size),
        )
    for path, suffix, size, cid in files:
        entry = conn.execute(
            """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
               relative_path,name,suffix,entry_type,size_bytes,modified_at,scan_status)
               VALUES(?,?,?,?,?,?,?,'file',?,?, 'OK') RETURNING id""",
            (run, source, "/synthetic", path, path[len("/synthetic/") :],
             path.rsplit("/", 1)[-1], suffix, size, 1_700_000_000.0),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,"
            "size_verified,hash_verified) VALUES(?,?, 'VERIFIED',1,1)",
            (entry, cid),
        )
    # A directory entry, so the summary distinguishes files from directories.
    conn.execute(
        """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
           relative_path,name,entry_type,size_bytes,scan_status)
           VALUES(?,?,?,?,?,?, 'directory',0,'OK')""",
        (run, source, "/synthetic", "/synthetic/sub", "sub", "sub"),
    )
    conn.execute("UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP")
    conn.execute("UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source))
    database.refresh_current_inventory_views()
    conn.commit()
    return run


@pytest.fixture
def seeded(database):
    run = _seed(database)
    return database, run


def _scope(database) -> AnalyserScope:
    return AnalyserScope(scan_run_ids=current_inventory_runs(database))


def test_summary_counts(seeded):
    database, _ = seeded
    result = analytics.run_analytics(database, _scope(database), "summary", engine="sqlite")
    assert len(result.rows) == 1
    row = result.rows[0]
    assert row["entries"] == 7
    assert row["files"] == 6
    assert row["directories"] == 1
    assert row["file_bytes"] == 3 * 100 + 2 * 500 + 7


def test_duplicates_report(seeded):
    database, _ = seeded
    result = analytics.run_analytics(database, _scope(database), "duplicates", engine="sqlite")
    row = result.rows[0]
    assert row["duplicate_groups"] == 2
    assert row["duplicate_files"] == 5
    # (3-1)*100 + (2-1)*500
    assert row["redundant_bytes"] == 2 * 100 + 1 * 500


def test_largest_groups_deterministic_and_limited(seeded):
    database, _ = seeded
    result = analytics.run_analytics(
        database, _scope(database), "largest-groups", engine="sqlite", limit=1
    )
    assert len(result.rows) == 1
    # The .log group wastes 500 bytes, more than the .txt group's 200.
    assert result.rows[0]["content_object_id"] == 2
    assert result.rows[0]["redundant_bytes"] == 500


def test_repeated_sizes(seeded):
    database, _ = seeded
    result = analytics.run_analytics(database, _scope(database), "repeated-sizes", engine="sqlite")
    row = result.rows[0]
    assert row["repeated_sizes"] == 2  # sizes 100 and 500 repeat; 7 does not
    assert row["files"] == 5


def test_scope_under_narrows(seeded):
    database, _ = seeded
    scope = AnalyserScope(
        scan_run_ids=current_inventory_runs(database), under="/synthetic/sub"
    )
    result = analytics.run_analytics(database, scope, "extensions", engine="sqlite")
    suffixes = {row["suffix"] for row in result.rows}
    assert suffixes == {".log"}


def test_empty_current_inventory_reads_nothing(database):
    # No COMPLETE run: the current inventory is empty, never prior/partial snapshots.
    scope = AnalyserScope(scan_run_ids=current_inventory_runs(database))
    result = analytics.run_analytics(database, scope, "summary", engine="sqlite")
    assert result.rows[0]["entries"] == 0


def test_timings_present(seeded):
    database, _ = seeded
    result = analytics.run_analytics(database, _scope(database), "summary", engine="sqlite")
    assert result.prep_seconds >= 0
    assert result.query_seconds >= 0


def test_authoritative_database_untouched(seeded):
    database, _ = seeded
    before = database.fetch_one("SELECT COUNT(*) AS n FROM filesystem_entries")["n"]
    analytics.run_analytics(database, _scope(database), "duplicates", engine="sqlite")
    after = database.fetch_one("SELECT COUNT(*) AS n FROM filesystem_entries")["n"]
    assert before == after


def test_unknown_report():
    with pytest.raises(ValueError):
        analytics.run_analytics(None, AnalyserScope(), "nonsense", engine="sqlite")  # type: ignore[arg-type]


def test_duckdb_required_but_missing(monkeypatch, seeded):
    database, _ = seeded
    monkeypatch.setattr(analytics, "duckdb_available", lambda: False)
    with pytest.raises(analytics.DuckDBUnavailable):
        analytics.run_analytics(database, _scope(database), "summary", engine="duckdb")


def test_auto_falls_back_to_sqlite(monkeypatch, seeded):
    database, _ = seeded
    monkeypatch.setattr(analytics, "duckdb_available", lambda: False)
    result = analytics.run_analytics(database, _scope(database), "summary", engine="auto")
    assert result.engine == "sqlite"
    assert result.fallback_reason is not None


@requires_duckdb
@pytest.mark.parametrize("report", list(analytics.REPORT_NAMES))
def test_duckdb_matches_sqlite(seeded, report):
    database, _ = seeded
    scope = _scope(database)
    reference = analytics.run_analytics(database, scope, report, engine="sqlite")
    duck = analytics.run_analytics(database, scope, report, engine="duckdb")
    assert duck.engine == "duckdb"
    assert duck.rows == reference.rows


@requires_duckdb
def test_duckdb_engine_runs_and_times(seeded):
    database, _ = seeded
    result = analytics.run_analytics(
        database, _scope(database), "largest-groups", engine="duckdb", memory_limit="256MB"
    )
    assert result.engine == "duckdb"
    assert result.rows[0]["content_object_id"] == 2
    assert result.prep_seconds >= 0
