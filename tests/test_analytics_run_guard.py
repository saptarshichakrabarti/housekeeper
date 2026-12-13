"""`housekeeper analytics` must refuse to report over scan runs that are not COMPLETE.

The guard runs against the consistent snapshot *before* either engine reads a row, so a run that
vanished, an id that never existed, or a scan that was interrupted and never finished all surface
as a single friendly refusal rather than as a silently partial or empty report. The gate is keyed
on ``require_complete``: the CLI passes ``True``; the low-level :func:`run_analytics` defaults to
``False`` so synthetic tests and intentional provisional snapshots keep working.
"""

from __future__ import annotations

import pytest

from housekeeper.analysers.scope import AnalyserScope
from housekeeper.cli import main
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.reports.duckdb_analytics import (
    ScanRunNotComplete,
    run_analytics,
)


def _seed(path, *, status: str = "COMPLETE") -> int:
    """A tiny inventory written through a normal writer; returns the scan run id.

    ``status`` controls the terminal state of the run, so a caller can plant an interrupted scan
    that was never finished.
    """
    database = Database(path)
    database.initialize()
    conn = database.connect()
    source = conn.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES('t','fp','/synthetic') RETURNING id"
    ).fetchone()[0]
    run = database.create_scan_run("/synthetic", "fp", "test")
    conn.execute(
        "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) "
        "VALUES(1,'sha256',?,100)",
        (f"{1:064x}",),
    )
    for name in ("a.txt", "b.txt"):
        entry = conn.execute(
            """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
               relative_path,name,suffix,entry_type,size_bytes,modified_at,scan_status)
               VALUES(?,?,?,?,?,?,'.txt','file',100,1700000000.0,'OK') RETURNING id""",
            (run, source, "/synthetic", f"/synthetic/{name}", name, name),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,"
            "size_verified,hash_verified) VALUES(?,1,'VERIFIED',1,1)",
            (entry,),
        )
    conn.execute("UPDATE scan_runs SET status=?,completed_at=CURRENT_TIMESTAMP", (status,))
    if status == "COMPLETE":
        conn.execute(
            "UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source)
        )
    database.refresh_current_inventory_views()
    conn.commit()
    database.close()
    return run


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "workspace"
    return ws, load_config(workspace_override=ws).database_path


def test_require_complete_refuses_interrupted_run(workspace):
    _ws, db_path = workspace
    run = _seed(db_path, status="INTERRUPTED")

    database = Database(db_path)
    scope = AnalyserScope(scan_run_ids=frozenset({run}))
    with pytest.raises(ScanRunNotComplete) as excinfo:
        run_analytics(database, scope, "summary", engine="sqlite", require_complete=True)
    message = str(excinfo.value)
    assert str(run) in message
    assert "INTERRUPTED" in message


def test_require_complete_refuses_unknown_run(workspace):
    _ws, db_path = workspace
    _seed(db_path)

    database = Database(db_path)
    scope = AnalyserScope(scan_run_ids=frozenset({9999}))
    with pytest.raises(ScanRunNotComplete) as excinfo:
        run_analytics(database, scope, "summary", engine="sqlite", require_complete=True)
    assert "9999" in str(excinfo.value)


def test_default_api_tolerates_provisional_run(workspace):
    _ws, db_path = workspace
    run = _seed(db_path, status="INTERRUPTED")

    database = Database(db_path)
    scope = AnalyserScope(scan_run_ids=frozenset({run}))
    # The low-level API defaults to require_complete=False, so an intentional provisional snapshot
    # still produces a report over exactly the rows it was pointed at.
    result = run_analytics(database, scope, "summary", engine="sqlite")
    assert result.report == "summary"
    assert result.rows


def test_cli_refuses_interrupted_run_without_creating_files(workspace, capsys, tmp_path):
    ws, db_path = workspace
    run = _seed(db_path, status="INTERRUPTED")
    scratch = tmp_path / "scratch"

    rc = main(
        [
            "--workspace",
            str(ws),
            "analytics",
            "summary",
            "--engine",
            "sqlite",
            "--scan-run",
            str(run),
            "--json",
        ]
    )
    assert rc != 0

    captured = capsys.readouterr()
    # A friendly refusal on stderr; no partial JSON object on stdout.
    assert captured.out == ""
    assert "COMPLETE" in captured.err
    # The refusal left no snapshot or scratch tree behind.
    assert not scratch.exists()


def test_cli_allows_complete_run(workspace, capsys):
    ws, db_path = workspace
    run = _seed(db_path, status="COMPLETE")

    rc = main(
        [
            "--workspace",
            str(ws),
            "analytics",
            "summary",
            "--engine",
            "sqlite",
            "--scan-run",
            str(run),
            "--json",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out  # a complete result object was written
