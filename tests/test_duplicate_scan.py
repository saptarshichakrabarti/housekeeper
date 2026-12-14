"""A4: run_duplicate_scan — scoped, review-ready exact groups from synthetic temp trees only."""

from __future__ import annotations

import json
import os

import pytest

import housekeeper.duplicate_scan as ds
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.jobs import JobPaused
from housekeeper.review import wizard


@pytest.fixture
def ws(tmp_path):
    config = load_config(workspace_override=tmp_path / "ws")
    database = Database(config.database_path)
    database.initialize()
    yield config, database, tmp_path
    database.close()


def _files(root, files):
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return root


def _job_types(database):
    return {r["job_type"] for r in database.fetch_all("SELECT job_type FROM jobs")}


def test_two_identical_and_one_same_size_different(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha", "copy-long.bin": b"alpha", "other.bin": b"bravo"})
    out = ds.run_duplicate_scan(database, config, src)
    json.dumps(out)  # JSON-ready
    assert isinstance(out["errors"], int) and out["errors"] == 0
    assert isinstance(out["scan_run_id"], int) and not out["partial"]
    assert out["groups"] == 1 and out["candidate_files"] == 1
    group = out["eligible"][0]
    assert group["keeper"]["relative_path"] == "a.bin"
    assert [c["relative_path"] for c in group["candidates"]] == ["copy-long.bin"]
    assert out["estimated_redundant_bytes"] == 5
    # the different file is never offered
    assert "other.bin" not in json.dumps(out["eligible"])
    # deep stages never ran
    assert not _job_types(database) & {
        "CONTENT_ANALYSIS", "DOCUMENT_SIMILARITY", "IMAGE_ANALYSIS",
        "PROJECT_ANALYSIS", "REPORT_GENERATION", "QUICKSTART",
    }
    # parity with the manual scoped pipeline: wizard keep-canonical proposes the same approvals
    plan = wizard.preview(database, "keep-canonical")
    manual = {m["entry_id"] for g in plan["groups"] if not g["skipped"] for m in g["approve"]}
    assert manual == {c["entry_id"] for c in group["candidates"]}


def test_replacement_at_saved_path_requires_new_workspace(ws):
    config, database, tmp = ws
    root = _files(tmp / "drive", {"a": b"one"})
    original = ds.run_duplicate_scan(database, config, root)
    root.rename(tmp / "old-drive")
    _files(root, {"a": b"new"})
    with pytest.raises(ValueError, match="identity has changed"):
        ds.run_duplicate_scan(database, config, root)
    assert database.fetch_one("SELECT latest_complete_scan_run_id FROM source_roots")[0] == original["scan_run_id"]


def test_zero_matches(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a": b"one", "b": b"two!"})
    out = ds.run_duplicate_scan(database, config, src)
    assert out["groups"] == 0 and out["errors"] == 0 and out["eligible"] == []


def test_protected_member_blocks_the_group(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.txt": b"secret", ".ssh/id.txt": b"secret"})
    out = ds.run_duplicate_scan(database, config, src)
    assert out["groups"] == 0
    assert out["exclusions"]["blocked_groups"] == 1
    assert "PROTECTED" in json.dumps(out["blocked"])


def test_hard_link_is_never_offered(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha"})
    os.link(src / "a.bin", src / "a-link.bin")
    out = ds.run_duplicate_scan(database, config, src)
    assert out["groups"] == 0
    assert out["candidate_files"] == 0


def test_missing_classification_cannot_bypass_protections(ws, monkeypatch):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha", "b-long.bin": b"alpha"})
    # classification stage produces nothing: protections unevaluated => nothing is offered
    monkeypatch.setattr("housekeeper.policies.classify_all_entries", lambda *a, **k: {})
    out = ds.run_duplicate_scan(database, config, src)
    assert out["groups"] == 0 and out["exclusions"]["blocked_groups"] == 1
    assert "protections not evaluated" in json.dumps(out["blocked"])


def test_second_drive_keeper_outside_scope_is_a_conflict_not_a_rewrite(ws):
    config, database, tmp = ws
    a = _files(tmp / "a", {"k.bin": b"shared", "k2.bin": b"shared"})
    b = _files(tmp / "b-much-longer-directory-name", {"x1.bin": b"shared", "x2.bin": b"shared"})
    first = ds.run_duplicate_scan(database, config, a)
    assert first["groups"] == 1
    second = ds.run_duplicate_scan(database, config, b)
    assert second["groups"] == 0
    assert [c["reason"] for c in second["conflicts"]] == ["KEEPER_OUT_OF_SCOPE"]
    # global fact preserved: one group of four, keeper still on drive A
    g = database.fetch_one(
        "SELECT g.member_count n, e.absolute_path p FROM exact_duplicate_groups g "
        "JOIN filesystem_entries e ON e.id=g.canonical_entry_id"
    )
    assert g["n"] == 4
    assert "b-much-longer" not in g["p"]
    # drive A's own result is unaffected
    again = ds.run_duplicate_scan(database, config, a)
    assert again["groups"] == 1 and again["scan_run_id"] != second["scan_run_id"]


def test_rescan_after_change_is_consistent(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha", "b-long.bin": b"alpha"})
    first = ds.run_duplicate_scan(database, config, src)
    (src / "b-long.bin").write_bytes(b"changed")
    second = ds.run_duplicate_scan(database, config, src)
    assert first["groups"] == 1 and second["groups"] == 0


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_unreadable_file_makes_partial_and_leaves_same_size_group_unavailable(ws):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha", "b-long.bin": b"alpha", "locked.bin": b"zzzzz"})
    os.chmod(src / "locked.bin", 0)
    try:
        out = ds.run_duplicate_scan(database, config, src)
    finally:
        os.chmod(src / "locked.bin", 0o644)
    assert out["errors"] >= 1 and out["partial"]
    assert out["groups"] == 0
    assert out["exclusions"]["uncertain_groups"] == 1


def test_pause_then_resume_completes_with_same_scope(ws, monkeypatch):
    config, database, tmp = ws
    src = _files(tmp / "src", {"a.bin": b"alpha", "b-long.bin": b"alpha"})
    real = ds._ensure_candidate_links

    def pause(*args, **kwargs):
        raise JobPaused("paused for test")

    monkeypatch.setattr(ds, "_ensure_candidate_links", pause)
    with pytest.raises(JobPaused):
        ds.run_duplicate_scan(database, config, src)
    root = database.fetch_one("SELECT id,status FROM jobs WHERE job_type=?", (ds.ROOT_JOB_TYPE,))
    assert root["status"] == "PAUSED"
    monkeypatch.setattr(ds, "_ensure_candidate_links", real)
    out = ds.run_duplicate_scan(database, config, src, resumes=int(root["id"]))
    assert out["groups"] == 1 and out["resumes"] == root["id"]
    scope = json.loads(
        database.fetch_one(
            "SELECT scope_json FROM jobs WHERE id=?", (out["root_job_id"],)
        )["scope_json"]
    )
    assert scope["resumes"] == root["id"] and scope["profile"] == ds.PROFILE


def test_missing_or_file_source_fails_fast(ws):
    config, database, tmp = ws
    with pytest.raises(FileNotFoundError):
        ds.run_duplicate_scan(database, config, tmp / "nope")
    (tmp / "f").write_bytes(b"x")
    with pytest.raises(NotADirectoryError):
        ds.run_duplicate_scan(database, config, tmp / "f")
