"""`housekeeper analytics` and `housekeeper watch` must be strictly read-only.

These exercise the real CLI entry point (``housekeeper.cli.main``) rather than calling helpers
directly, so they cover the exact ``_ctx`` wiring a user hits: analytics opens a read-only snapshot
of whatever inventory already exists and never initializes, migrates or creates the database (not
even when the path is missing), and watch never touches the workspace at all.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from housekeeper.cli import main
from housekeeper.config import load_config
from housekeeper.database import Database


def _seed(path) -> None:
    """A tiny COMPLETE inventory written through a normal writer, then closed."""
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
    conn.execute("UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP")
    conn.execute("UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source))
    database.refresh_current_inventory_views()
    conn.commit()
    database.close()


def _fingerprint(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "workspace"
    return ws, load_config(workspace_override=ws).database_path


def test_analytics_json_over_real_cli_leaves_db_untouched(workspace, capsys):
    ws, db_path = workspace
    _seed(db_path)
    before = _fingerprint(db_path)

    rc = main(["--workspace", str(ws), "analytics", "summary", "--engine", "sqlite", "--json"])
    assert rc == 0

    out = capsys.readouterr().out
    payload = json.loads(out)  # a single, complete JSON object on stdout
    assert payload["report"] == "summary"
    assert payload["engine"] == "sqlite"
    assert payload["rows"]  # the seeded inventory produced a summary row

    # The authoritative database is byte-for-byte what it was before the read-only report ran.
    assert _fingerprint(db_path) == before


def test_analytics_missing_database_errors_without_creating(workspace, capsys):
    ws, db_path = workspace
    assert not db_path.exists()

    with pytest.raises(SystemExit):
        main(["--workspace", str(ws), "analytics", "summary", "--engine", "sqlite", "--json"])

    # No empty database materialised, and no workspace tree scaffolded just to read it.
    assert not db_path.exists()
    assert not ws.exists()
    # Nothing partial on stdout; the failure is a clean refusal before any output is written.
    assert capsys.readouterr().out == ""


def test_watch_never_touches_the_workspace(workspace, monkeypatch):
    ws, db_path = workspace
    seen = {}

    def _fake_serve(root):
        seen["root"] = root
        return 0

    import housekeeper.delta.watch as watch_module

    monkeypatch.setattr(watch_module, "serve", _fake_serve)

    rc = main(["--workspace", str(ws), "watch", "/some/root"])

    assert rc == 0
    assert seen["root"] == "/some/root"
    # watch spawns no daemon here and must not have created the workspace or its database.
    assert not db_path.exists()
    assert not ws.exists()
