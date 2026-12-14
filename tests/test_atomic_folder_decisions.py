"""Atomic bulk decisions: all-or-nothing writes, revalidation under the write lock, stale/duplicate handling."""

from __future__ import annotations

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.canonical.roles import assign_canonical_roles
from housekeeper.policies import classify_all_entries
from housekeeper.review import decisions as decisions_module
from housekeeper.review.decisions import create_session, record_decision, record_decisions_atomic
from housekeeper.review.folders import apply_folder, folder_preview
from housekeeper.scanner import DriveScanner


@pytest.fixture
def trees(config, database, tmp_path):
    root = tmp_path / "drive"
    for side in ("Keep", "Extra"):
        (root / side / "sub").mkdir(parents=True)
        (root / side / "a.txt").write_text("alpha payload", encoding="utf-8")
        (root / side / "sub" / "b.txt").write_text("beta payload", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    assign_canonical_roles(database)
    classify_all_entries(database, config)
    run = database.fetch_one("SELECT MAX(id) id FROM scan_runs")["id"]
    conn = database.connect()
    for row in database.fetch_all(
        """SELECT m.group_id,MIN(e.id) id FROM exact_duplicate_members m
           JOIN current_entries e ON e.id=m.entry_id
           WHERE e.relative_path LIKE 'Keep/%' GROUP BY m.group_id"""
    ):
        conn.execute(
            "UPDATE exact_duplicate_groups SET canonical_entry_id=? WHERE id=?",
            (row["id"], row["group_id"]),
        )
    conn.commit()
    return database, run, create_session(database, "atomic")


def _id(database, rel):
    return database.fetch_one("SELECT id FROM current_entries WHERE relative_path=?", (rel,))["id"]


def _current(database, session):
    return {
        (r["target_id"], r["decision"])
        for r in database.fetch_all(
            "SELECT target_id,decision FROM review_decisions WHERE review_session_id=? AND current=1",
            (session,),
        )
    }


def test_batch_failure_rolls_back_everything(trees):
    database, _run, session = trees
    good, bad = _id(database, "Extra/a.txt"), _id(database, "Extra/sub/b.txt")
    conn = database.connect()
    conn.execute("UPDATE classifications SET classification='PROTECTED' WHERE entry_id=?", (bad,))
    conn.commit()
    with pytest.raises(ValueError, match="approval requires"):
        record_decisions_atomic(
            database,
            session,
            [("ENTRY", good, "APPROVE_FOR_REVIEW"), ("ENTRY", bad, "APPROVE_FOR_REVIEW")],
        )
    assert _current(database, session) == set()
    assert not database.connect().in_transaction
    assert database.fetch_one("SELECT COUNT(*) n FROM review_decision_history")["n"] == 0


def test_duplicate_items_collapse_and_conflicting_ones_are_refused(trees):
    database, _run, session = trees
    keep = _id(database, "Keep/a.txt")
    result = record_decisions_atomic(
        database, session, [("ENTRY", keep, "MARK_KEEP")] * 3, source="t"
    )
    assert len(result["written"]) == 1
    assert database.fetch_one("SELECT COUNT(*) n FROM review_decisions")["n"] == 1
    again = record_decisions_atomic(database, session, [("ENTRY", keep, "MARK_KEEP")])
    assert again == {"written": [], "unchanged": [("ENTRY", keep)]}
    with pytest.raises(ValueError, match="conflicting"):
        record_decisions_atomic(
            database, session, [("ENTRY", keep, "MARK_KEEP"), ("ENTRY", keep, "SKIP")]
        )


def test_stale_matching_decision_is_refreshed_not_left_stale(trees):
    database, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    conn = database.connect()
    conn.execute("UPDATE review_decisions SET stale=1 WHERE review_session_id=?", (session,))
    conn.commit()
    result = apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (result["kept"], result["approved"]) == (2, 2)
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM review_decisions WHERE review_session_id=? AND current=1 AND stale=1",
        (session,),
    )["n"] == 0


def test_stale_conflicting_decision_is_still_not_flipped(trees):
    database, run, session = trees
    extra = _id(database, "Extra/a.txt")
    record_decision(database, session, "ENTRY", extra, "MARK_KEEP")
    conn = database.connect()
    conn.execute("UPDATE review_decisions SET stale=1 WHERE target_id=?", (extra,))
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    result = apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (extra, "MARK_KEEP") in _current(database, session)
    assert (_id(database, "Keep/a.txt"), "MARK_KEEP") not in _current(database, session)  # pair untouched
    assert any(s["entry_id"] == extra for s in result["skipped"])
    assert result["approved"] == 1  # the other pair still applies


def test_midway_write_failure_leaves_no_partial_folder_approval(trees, monkeypatch):
    database, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    real = decisions_module._write_decision
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(decisions_module, "_write_decision", flaky)
    with pytest.raises(RuntimeError):
        apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert _current(database, session) == set()
    assert not database.connect().in_transaction


def test_unverified_keeper_blocks_pair_and_writes_nothing_for_it(trees):
    database, run, session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE file_signatures SET hash_status='ERROR' WHERE entry_id=?",
        (_id(database, "Keep/a.txt"),),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert [p["extra"]["path_in_folder"] for p in plan["pairs"]] == ["sub/b.txt"]
    apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert _current(database, session) == {
        (_id(database, "Keep/sub/b.txt"), "MARK_KEEP"),
        (_id(database, "Extra/sub/b.txt"), "APPROVE_FOR_REVIEW"),
    }


def test_protected_keeper_blocks_pair(trees):
    database, run, session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE classifications SET classification='PROTECTED' WHERE entry_id=?",
        (_id(database, "Keep/sub/b.txt"),),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert [s["extra"]["path_in_folder"] for s in plan["skipped"]] == ["sub/b.txt"]
    apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (_id(database, "Extra/sub/b.txt"), "APPROVE_FOR_REVIEW") not in _current(database, session)


def test_change_after_preview_is_caught_under_the_lock_and_writes_nothing(trees):
    database, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    conn = database.connect()
    conn.execute(
        "UPDATE classifications SET classification='PROTECTED' WHERE entry_id=?",
        (_id(database, "Extra/sub/b.txt"),),
    )
    conn.commit()
    with pytest.raises(ValueError, match="out of date"):
        apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert _current(database, session) == set()
    assert not database.connect().in_transaction
