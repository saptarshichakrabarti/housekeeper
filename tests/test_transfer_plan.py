"""Plan preparation and execution: strict binding, stale revalidation, single use."""

import json
from pathlib import Path

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.policies import classify_all_entries
from housekeeper.review.decisions import create_session, record_decision
from housekeeper.scanner import DriveScanner
from housekeeper.transfer_plan import execute_plan, prepare_plan


def _session(config, database, tmp_path, approve=True):
    root = tmp_path.resolve() / "src"
    root.mkdir()
    for name in ("a.bin", "b.bin", "c.bin"):
        (root / name).write_bytes(b"identical-payload")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    classify_all_entries(database, config)
    member = database.fetch_one(
        "SELECT m.entry_id,e.absolute_path FROM exact_duplicate_members m "
        "JOIN filesystem_entries e ON e.id=m.entry_id WHERE is_canonical=0 LIMIT 1"
    )
    sid = create_session(database, "s")
    if approve:
        record_decision(database, sid, "ENTRY", member["entry_id"], "APPROVE_FOR_REVIEW")
    return sid, Path(member["absolute_path"]), member["entry_id"], tmp_path.resolve() / "review"


def test_prepare_returns_json_plan_without_moving(config, database, tmp_path):
    sid, src, entry_id, review = _session(config, database, tmp_path)
    plan = prepare_plan(database, sid, review)
    json.dumps(plan)
    assert plan["file_count"] == 1 and plan["files"][0]["entry_id"] == entry_id
    assert src.exists() and not review.exists()
    assert plan["dry_run_performed"] is False


def test_prepare_refuses_empty_selection(config, database, tmp_path):
    sid, _, _, review = _session(config, database, tmp_path, approve=False)
    with pytest.raises(ValueError, match="no approved"):
        prepare_plan(database, sid, review)


def test_prepare_refuses_workspace_and_existing_destination(config, database, tmp_path):
    sid, _, _, review = _session(config, database, tmp_path)
    with pytest.raises(ValueError, match="workspace"):
        prepare_plan(database, sid, database.path.parent / "review")
    rel = database.fetch_one("SELECT relative_path FROM filesystem_entries WHERE id=?",
                             (database.fetch_one("SELECT target_id FROM review_decisions")["target_id"],))
    (review / rel["relative_path"]).parent.mkdir(parents=True)
    (review / rel["relative_path"]).write_bytes(b"x")
    with pytest.raises(ValueError, match="already exists"):
        prepare_plan(database, sid, review)
    assert not list((database.path.parent / "plans").glob("plan-*"))  # failure leaves no plan


def test_dry_run_then_execute_once(config, database, tmp_path):
    sid, src, _, review = _session(config, database, tmp_path)
    pid = prepare_plan(database, sid, review)["plan_id"]
    tx = execute_plan(database, pid)  # dry run
    assert tx.exists() and src.exists()
    tx = execute_plan(database, pid, yes=True)
    assert tx.exists() and not src.exists()
    assert any(review.rglob("*.bin"))
    with pytest.raises(ValueError, match="already executed"):
        execute_plan(database, pid, yes=True)


def test_decision_change_makes_plan_stale(config, database, tmp_path):
    sid, src, entry_id, review = _session(config, database, tmp_path)
    pid = prepare_plan(database, sid, review)["plan_id"]
    record_decision(database, sid, "ENTRY", entry_id, "REJECT")
    with pytest.raises(ValueError, match="stale"):
        execute_plan(database, pid, yes=True)
    assert src.exists()


def test_source_change_makes_plan_stale(config, database, tmp_path):
    sid, src, _, review = _session(config, database, tmp_path)
    pid = prepare_plan(database, sid, review)["plan_id"]
    src.write_bytes(b"identical-payload!")
    with pytest.raises(ValueError):
        execute_plan(database, pid, yes=True)
    assert src.exists() and not review.exists()


def test_tampered_snapshot_or_plan_is_rejected(config, database, tmp_path):
    sid, src, _, review = _session(config, database, tmp_path)
    plan = prepare_plan(database, sid, review)
    plans = database.path.parent / "plans"
    manifest = next(plans.glob("plan-*.manifest.jsonl"))
    manifest.write_text(manifest.read_text() + "\n")
    with pytest.raises(ValueError, match="snapshot bytes changed"):
        execute_plan(database, plan["plan_id"], yes=True)
    with pytest.raises(ValueError, match="malformed"):
        execute_plan(database, "../../etc/passwd", yes=True)
    with pytest.raises(ValueError, match="unknown"):
        execute_plan(database, "0" * 64, yes=True)
    assert src.exists()
