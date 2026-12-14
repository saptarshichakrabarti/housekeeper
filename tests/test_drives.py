"""My drives library: stored-data only, rename validation. Synthetic data only."""

from __future__ import annotations

import pytest

from housekeeper.database import Database
from housekeeper.drives import drive_library, rename_source


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "inv.sqlite")
    d.initialize()
    return d


def _source(db, name, fp, path, uuid=None, snapshot=True, attempt=None):
    c = db.connect()
    run = None
    if snapshot:
        run = c.execute(
            "INSERT INTO scan_runs(source_root,source_root_fingerprint,status,completed_at,files_seen,bytes_seen) "
            "VALUES(?,?,'COMPLETE','2026-01-01',5,500)",
            (path, fp),
        ).lastrowid
    sid = c.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,filesystem_uuid,last_mount_path,"
        "latest_complete_scan_run_id) VALUES(?,?,?,?,?)",
        (name, fp, uuid, path, run),
    ).lastrowid
    if attempt:
        c.execute(
            "INSERT INTO scan_runs(source_root,source_root_fingerprint,status,errors_seen) VALUES(?,?,?,2)",
            (path, fp, attempt),
        )
    c.commit()
    return sid


def test_library_never_touches_missing_path(db):
    _source(db, "Photos", "fp1", "/definitely/not/mounted/xyz", uuid="U1", attempt="INTERRUPTED")
    _source(db, "Docs", "fp2", "/also/missing")
    drives = drive_library(db)
    a, b = drives
    assert (a["kind"], b["kind"]) == ("drive", "folder")
    assert a["connection"] == "not_checked" and not a["needs_resolution"]
    assert a["files"] == 5 and a["bytes"] == 500 and a["last_indexed"] == "2026-01-01"
    assert a["latest_attempt"]["status"] == "INTERRUPTED" and a["errors"] == 2
    assert a["historical"] is True


def test_reused_mount_point_is_identity_uncertain(db):
    _source(db, "Old", "fpA", "/Volumes/Backup", uuid="U1")
    _source(db, "New", "fpB", "/Volumes/Backup", uuid="U2")
    assert all(d["connection"] == "identity_uncertain" and d["needs_resolution"] for d in drive_library(db))


def test_never_scanned_source(db):
    _source(db, "Empty", "fpE", "/e", snapshot=False)
    (d,) = drive_library(db)
    assert d["last_indexed"] is None and d["files"] == 0 and d["latest_attempt"] is None


def test_rename_changes_name_only(db):
    sid = _source(db, "Old", "fp1", "/p")
    assert rename_source(db, sid, "  My   Photos ") == "My Photos"
    (d,) = drive_library(db)
    assert d["name"] == "My Photos" and d["path_hint"] == "/p"
    assert db.fetch_one("SELECT source_fingerprint f FROM source_roots")["f"] == "fp1"


@pytest.mark.parametrize("bad", ["", "   ", "x" * 121, "a\x00b", "a\nb\x07"])
def test_rename_rejects_bad_names(db, bad):
    sid = _source(db, "Old", "fp1", "/p")
    with pytest.raises(ValueError):
        rename_source(db, sid, bad)
    assert drive_library(db)[0]["name"] == "Old"


def test_rename_unknown_source(db):
    with pytest.raises(KeyError):
        rename_source(db, 999, "x")
