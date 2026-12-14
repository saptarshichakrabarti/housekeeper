"""Status service: every state, ranking, and the read-only guarantee. Synthetic data only."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest

from housekeeper import status as status_mod
from housekeeper.config import AppConfig
from housekeeper.database import Database
from housekeeper.status import ACTION_CODES, format_status, workspace_status


def _config(tmp_path):
    return AppConfig(data={"workspace": {"database": "inventory.sqlite"}}, workspace=tmp_path)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class Fixture:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.config = _config(tmp_path)
        self.db = Database(self.config.database_path)
        self.db.initialize()
        self.c = self.db.connect()

    def source(self, name="src", connected=True, snapshot=True, attempt_status="COMPLETE", fingerprint=None):
        path = self.tmp / name
        if connected:
            path.mkdir(exist_ok=True)
        fp = fingerprint or f"fp-{name}"
        run = None
        if snapshot:
            run = self.run(path, fp, "COMPLETE")
        sr = self.c.execute(
            "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path,latest_complete_scan_run_id) VALUES(?,?,?,?)",
            (name, fp, str(path), run),
        ).lastrowid
        if attempt_status:
            self.run(path, fp, attempt_status)
        self.c.commit()
        return sr, run, path

    def run(self, path, fp, status):
        return self.c.execute(
            "INSERT INTO scan_runs(source_root,source_root_fingerprint,status,completed_at,files_seen) VALUES(?,?,?,CURRENT_TIMESTAMP,3)",
            (str(path), fp, status),
        ).lastrowid

    def job(self, status, job_type="SCAN", pid=None, parent=None, scope=None):
        self.c.execute(
            "INSERT INTO jobs(job_type,status,host,process_id,parent_job_id,scope_json) VALUES(?,?,?,?,?,?)",
            (job_type, status, __import__("platform").node(), pid or os.getpid(), parent, json.dumps(scope or {})),
        )
        self.c.commit()

    def groups(self, run, n=1):
        for i in range(n):
            gid = self.c.execute(
                "INSERT INTO exact_duplicate_groups(full_hash,size_bytes,member_count) VALUES(?,?,2)", (f"h{i}", 1)
            ).lastrowid
            for j in range(2):
                eid = self.c.execute(
                    "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,entry_type) "
                    "VALUES(?,?,?,?,?,'file')",
                    (run, "r", f"/r/{i}{j}", f"{i}{j}", f"{i}{j}"),
                ).lastrowid
                self.c.execute("INSERT INTO exact_duplicate_members(group_id,entry_id) VALUES(?,?)", (gid, eid))
        self.c.commit()

    def decision(self, decision="APPROVE_FOR_REVIEW", stale=0):
        sid = self.c.execute("INSERT INTO review_sessions(name) VALUES(?)", (f"s{os.urandom(3).hex()}",)).lastrowid
        self.c.execute(
            "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,stale) VALUES(?,'ENTRY',1,?,?)",
            (sid, decision, stale),
        )
        self.c.commit()

    def transfer(self, status):
        self.c.execute("INSERT INTO move_transactions(status) VALUES(?)", (status,))
        self.c.commit()

    def status(self, source_id=None):
        self.c.commit()
        return workspace_status(self.config, source_id)


@pytest.fixture
def fx(tmp_path):
    return Fixture(tmp_path)


def test_missing_workspace_creates_nothing(tmp_path):
    target = tmp_path / "nope"
    result = workspace_status(_config(target))
    assert result["state"] == "no_workspace"
    assert result["action"]["code"] == "setup_workspace"
    assert not target.exists()
    json.dumps(result)


def test_empty_workspace(fx):
    r = fx.status()
    assert r["state"] == "empty"
    assert r["action"]["code"] == "start_first_scan"
    assert "--workspace" in r["action"]["command"]


def test_status_is_read_only(fx):
    fx.source()
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in fx.tmp.iterdir() if p.is_file()}
    fx.db.close()  # checkpoint so the file set is stable
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in fx.tmp.iterdir() if p.is_file()}
    workspace_status(fx.config)
    after = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in fx.tmp.iterdir() if p.is_file()}
    assert before == after


def test_upgrade_required(tmp_path):
    conn = sqlite3.connect(_config(tmp_path).database_path)
    conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO schema_migrations VALUES (5)")
    conn.commit()
    conn.close()
    r = workspace_status(_config(tmp_path))
    assert (r["state"], r["action"]["code"]) == ("upgrade_required", "upgrade_workspace")


def test_not_a_database_is_inaccessible(tmp_path):
    _config(tmp_path).database_path.write_bytes(b"this is not sqlite" * 100)
    r = workspace_status(_config(tmp_path))
    assert (r["state"], r["action"]["code"]) == ("inaccessible", "check_access")


def test_busy_is_not_empty(fx, monkeypatch):
    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(status_mod.sqlite3, "connect", locked)
    r = workspace_status(fx.config)
    assert (r["state"], r["action"]["code"]) == ("busy", "retry_later")


def test_no_duplicates_nothing_to_do(fx):
    fx.source()
    r = fx.status()
    assert r["action"]["code"] == "nothing_to_do"
    assert r["latest_snapshot"]["files_seen"] == 3


def test_groups_recommend_review(fx):
    _, run, _ = fx.source()
    fx.groups(run, 2)
    r = fx.status()
    assert r["review"]["duplicate_groups"] == 2
    assert r["action"]["code"] == "review_duplicates"


def test_source_without_snapshot_first_scan_and_reconnect(fx):
    fx.source("a", snapshot=False, attempt_status=None)
    assert fx.status()["action"]["code"] == "start_first_scan"


def test_disconnected_source_without_snapshot(fx):
    fx.source("gone", connected=False, snapshot=False, attempt_status=None)
    assert fx.status()["action"]["code"] == "reconnect_source"


def test_disconnected_source_with_snapshot_warns_but_still_reviews(fx):
    _, run, _ = fx.source("gone", connected=False)
    fx.groups(run)
    r = fx.status()
    assert r["action"]["code"] == "review_duplicates"
    assert "source_disconnected" in {w["code"] for w in r["warnings"]}


def test_failed_latest_attempt_with_valid_older_snapshot(fx):
    _, run, _ = fx.source(attempt_status="FAILED")
    fx.groups(run)
    r = fx.status()
    assert r["latest_attempt"]["health"] == "failed"
    assert r["latest_snapshot"]["id"] == run
    assert "latest_attempt_incomplete" in {w["code"] for w in r["warnings"]}
    assert r["action"]["code"] == "review_duplicates"  # old snapshot is still reviewable


def test_interrupted_attempt_resumes_by_scanning(fx):
    fx.source(attempt_status="INTERRUPTED")
    r = fx.status()
    assert r["action"]["code"] == "resume_interrupted_work"
    assert " scan " in r["action"]["command"]


def test_interrupted_job_resume_command(fx):
    fx.source()
    fx.job("INTERRUPTED")
    a = fx.status()["action"]
    assert a["code"] == "resume_interrupted_work"
    assert a["command"].endswith("jobs resume 1")


def test_older_interrupted_job_superseded_by_newer_completed(fx):
    fx.source()
    fx.job("INTERRUPTED")
    fx.job("COMPLETED")
    r = fx.status()
    assert r["interrupted_jobs"] == []


def test_dead_worker_running_job_is_interrupted_not_active(fx):
    fx.source()
    fx.job("RUNNING", pid=_dead_pid())
    r = fx.status()
    assert r["active_jobs"] == []
    assert r["action"]["code"] == "resume_interrupted_work"


def test_live_job_is_active_and_child_jobs_ignored(fx):
    fx.source()
    fx.job("RUNNING")
    fx.job("RUNNING", parent=1)
    r = fx.status()
    assert len(r["active_jobs"]) == 1
    assert r["action"]["code"] == "wait_for_active_work"


def test_job_for_other_source_is_not_attributed(fx):
    sr1, _, _ = fx.source("a")
    sr2, _, p2 = fx.source("b")
    fx.job("RUNNING", scope={"source_root": str(p2)})
    assert fx.status(sr1)["active_jobs"] == []
    assert len(fx.status(sr2)["active_jobs"]) == 1


def test_status_scopes_approvals_to_selected_drive(fx):
    first, run, _ = fx.source("first")
    other, _, _ = fx.source("second")
    fx.groups(run)
    fx.decision()
    fx.decision(stale=1)
    assert fx.status(first)["review"]["ready"] == 1
    assert fx.status(first)["review"]["stale_approvals"] == 1
    assert fx.status(other)["review"]["ready"] == 0
    assert fx.status(other)["review"]["stale_approvals"] == 0


def test_ranking_table(fx):
    """Each row adds a state; the action must follow the documented order."""
    _, run, _ = fx.source()
    fx.groups(run)
    assert fx.status()["action"]["code"] == "review_duplicates"
    fx.decision()
    assert fx.status()["action"]["code"] == "review_basket"
    fx.decision(stale=1)
    assert fx.status()["action"]["code"] == "refresh_stale_approvals"
    fx.job("INTERRUPTED")
    assert fx.status()["action"]["code"] == "resume_interrupted_work"
    fx.job("RUNNING", job_type="ANALYSE")
    assert fx.status()["action"]["code"] == "wait_for_active_work"
    fx.transfer("PREPARED")
    r = fx.status()
    assert r["action"]["code"] == "resolve_transfer"
    # simultaneous warnings all stay visible
    assert r["unresolved_transfers"] == 1 and r["active_jobs"] and r["interrupted_jobs"]
    assert "unresolved_transfers" in {w["code"] for w in r["warnings"]}


def test_settled_transfers_are_not_unresolved(fx):
    fx.source()
    for s in ("MOVED", "FAILED", "DRY_RUN"):
        fx.transfer(s)
    assert fx.status()["unresolved_transfers"] == 0


def test_multiple_sources_require_choice_never_silent(fx):
    sr1, run1, _ = fx.source("a")
    fx.source("b")
    fx.groups(run1)
    r = fx.status()
    assert r["source"] is None
    assert r["action"]["code"] == "choose_source"
    picked = fx.status(sr1)
    assert picked["source"]["id"] == sr1
    assert picked["action"]["code"] == "review_duplicates"
    assert picked["action"]["source_id"] == sr1


def test_unknown_source_id(fx):
    fx.source()
    r = fx.status(999)
    assert r["state"] == "unknown_source"
    assert r["action"]["code"] == "choose_source"


def test_all_actions_use_registered_codes_and_format_runs(fx):
    _, run, _ = fx.source()
    fx.groups(run)
    r = fx.status()
    assert r["action"]["code"] in ACTION_CODES
    text = format_status(r)
    assert "Next:" in text and "duplicate group" in text
    assert isinstance(text, str)
