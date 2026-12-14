"""Cross-process transfer lock, atomic snapshot registration, orphan sweep, policy revalidation."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from housekeeper import transfer_plan
from housekeeper.restore import restore_transaction
from housekeeper.transfer_lock import TransferBusy, transfer_lock
from housekeeper.transfer_plan import execute_plan, prepare_plan, sweep_orphans
from tests.test_transfer_plan import _session


def _hold_lock_in_other_process(workspace):
    code = textwrap.dedent(
        f"""
        import sys, time
        from housekeeper.transfer_lock import transfer_lock
        with transfer_lock({str(workspace)!r}):
            print("held", flush=True)
            sys.stdin.readline()
        """
    )
    import housekeeper

    env = {**os.environ, "PYTHONPATH": str(Path(housekeeper.__file__).parent.parent)}
    p = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
    )
    assert p.stdout.readline().strip() == "held"
    return p


def _release(p):
    p.stdin.write("\n")
    p.stdin.flush()
    p.wait(timeout=10)


def test_lock_is_reentrant_and_exclusive_across_processes(tmp_path):
    with transfer_lock(tmp_path), transfer_lock(tmp_path):
        pass
    p = _hold_lock_in_other_process(tmp_path)
    try:
        with pytest.raises(TransferBusy), transfer_lock(tmp_path):
            pass
    finally:
        _release(p)
    with transfer_lock(tmp_path):  # free again once the holder exits
        pass


def test_lock_released_when_holder_dies(tmp_path):
    p = _hold_lock_in_other_process(tmp_path)
    p.kill()
    p.wait()
    with transfer_lock(tmp_path):
        pass


def test_plan_execute_and_prepare_refuse_while_other_process_holds_lock(config, database, tmp_path):
    sid, src, _, review = _session(config, database, tmp_path)
    pid = prepare_plan(database, sid, review)["plan_id"]
    p = _hold_lock_in_other_process(database.path.parent)
    try:
        with pytest.raises(TransferBusy):
            execute_plan(database, pid, yes=True)
        with pytest.raises(TransferBusy):
            prepare_plan(database, sid, review)
        from housekeeper.review_mover import move_approved_entries

        with pytest.raises(TransferBusy):
            move_approved_entries([], review, database, dry_run=True)
        tx = database.path.parent / "manifests" / "transaction-x.jsonl"
        tx.parent.mkdir(exist_ok=True)
        tx.write_text("")
        with pytest.raises(TransferBusy):
            restore_transaction(tx, yes=True, database=database)
    finally:
        _release(p)
    assert src.exists()
    execute_plan(database, pid, yes=True)  # plan survived the refused attempts
    assert not src.exists()


def test_registration_is_atomic_and_failure_leaves_nothing(config, database, tmp_path, monkeypatch):
    sid, _src, _, review = _session(config, database, tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(transfer_plan, "_plan_id", boom)  # runs after the snapshot is registered
    with pytest.raises(OSError):
        prepare_plan(database, sid, review)
    monkeypatch.undo()
    plans = database.path.parent / "plans"
    assert not list(plans.glob("plan-*"))
    assert database.fetch_one("SELECT COUNT(*) n FROM review_snapshots")["n"] == 0
    assert database.fetch_one("SELECT analysis_snapshot_id a FROM review_sessions WHERE id=?", (sid,))["a"] is None


def test_session_change_during_registration_registers_nothing(config, database, tmp_path):
    sid, _, entry_id, _ = _session(config, database, tmp_path)
    rev = transfer_plan._session_revision(database, sid)
    from housekeeper.review.decisions import record_decision

    record_decision(database, sid, "ENTRY", entry_id, "REJECT")
    with pytest.raises(ValueError, match="changed during preparation"):
        transfer_plan._register_snapshot(database, sid, rev, "d" * 64, "n" * 32)
    assert database.fetch_one("SELECT COUNT(*) n FROM review_snapshots")["n"] == 0


def test_sweep_removes_orphans_but_keeps_live_and_claimed(config, database, tmp_path):
    sid, _src, _, review = _session(config, database, tmp_path)
    plans = database.path.parent / "plans"
    live = prepare_plan(database, sid, review)
    # crash simulation: snapshot registered + manifest written, plan record never written
    nonce = "a" * 32
    transfer_plan._register_snapshot(database, sid, transfer_plan._session_revision(database, sid), "e" * 64, nonce)
    (plans / f"plan-{nonce}.manifest.jsonl").write_text("{}")
    (plans / f"plan-{'b' * 32}.tmp").write_text("{")
    with transfer_lock(database.path.parent):
        removed = sweep_orphans(database)
    assert removed == {"files": 2, "snapshots": 1}
    assert database.fetch_one("SELECT COUNT(*) n FROM review_snapshots")["n"] == 1
    execute_plan(database, live["plan_id"], yes=True)  # live plan untouched by sweep
    with transfer_lock(database.path.parent):
        assert sweep_orphans(database) == {"files": 0, "snapshots": 0}  # claimed plan kept as evidence
    assert json.loads(database.fetch_one("SELECT snapshot_json s FROM review_snapshots")["s"])["plan_nonce"]


def test_policy_revision_change_makes_plan_stale(config, database, tmp_path):
    sid, src, _, review = _session(config, database, tmp_path)
    pid = prepare_plan(database, sid, review)["plan_id"]
    conn = database.connect()
    conn.execute("UPDATE review_sessions SET policy_version='2' WHERE id=?", (sid,))
    conn.commit()
    with pytest.raises(ValueError, match="stale"):
        execute_plan(database, pid, yes=True)
    assert src.exists()
    conn.execute("UPDATE review_sessions SET policy_version='1' WHERE id=?", (sid,))
    conn.commit()
    # policy changing between validation and claim is caught by the final check
    plan_body = transfer_plan._load(database, pid)[1]
    conn.execute("UPDATE review_sessions SET policy_version='3' WHERE id=?", (sid,))
    conn.commit()
    with pytest.raises(ValueError, match="policy changed"):
        transfer_plan._final_check(database, plan_body)
