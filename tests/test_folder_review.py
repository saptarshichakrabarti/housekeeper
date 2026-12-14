"""Conservative exact folder review on isolated synthetic trees.

Held invariants: preview reads only; "identical" needs complete verified agreement; unsafe pairs are
skipped with a reason, never approved; apply re-derives and refuses a stale fingerprint; nothing on
disk is ever moved or removed.
"""

from __future__ import annotations

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.canonical.roles import assign_canonical_roles
from housekeeper.policies import classify_all_entries
from housekeeper.review.decisions import create_session, record_decision
from housekeeper.review.folders import apply_folder, folder_preview
from housekeeper.scanner import DriveScanner


def _scan(database, config, root):
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    assign_canonical_roles(database)
    classify_all_entries(database, config)
    return database.fetch_one("SELECT MAX(id) id FROM scan_runs")["id"]


def _id(database, rel):
    return database.fetch_one(
        "SELECT id FROM current_entries WHERE relative_path=?", (rel,)
    )["id"]


def _canon_to_keep(database):
    """Make the canonical copy of every group the one under Keep/ (or the lowest id otherwise)."""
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


@pytest.fixture
def trees(config, database, tmp_path):
    root = tmp_path / "drive"
    for side in ("Keep", "Extra"):
        (root / side / "sub").mkdir(parents=True)
        (root / side / "empty").mkdir()
        (root / side / "a.txt").write_text("alpha payload", encoding="utf-8")
        (root / side / "sub" / "b.txt").write_text("beta payload", encoding="utf-8")
    run = _scan(database, config, root)
    _canon_to_keep(database)
    session = create_session(database, "folder-session")
    return database, config, root, run, session


def _current(database, session):
    return {
        (r["target_id"], r["decision"])
        for r in database.fetch_all(
            "SELECT target_id,decision FROM review_decisions WHERE review_session_id=? AND current=1",
            (session,),
        )
    }


def test_identical_folders_propose_only_file_pairs_and_move_nothing(trees):
    database, _c, root, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "identical"
    assert plan["counts"]["would_approve"] == 2 and plan["counts"]["matched"] == 4  # sub, empty, a.txt, sub/b.txt
    assert not plan["skipped"]
    assert all(not p["extra"]["relative_path"].startswith("/") for p in plan["pairs"])
    assert _current(database, session) == set()  # preview wrote nothing

    result = apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (result["kept"], result["approved"]) == (2, 2)
    assert _current(database, session) == {
        (_id(database, "Keep/a.txt"), "MARK_KEEP"),
        (_id(database, "Keep/sub/b.txt"), "MARK_KEEP"),
        (_id(database, "Extra/a.txt"), "APPROVE_FOR_REVIEW"),
        (_id(database, "Extra/sub/b.txt"), "APPROVE_FOR_REVIEW"),
    }
    assert (root / "Extra" / "a.txt").exists() and (root / "Extra" / "empty").is_dir()
    # idempotent
    again = apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (again["kept"], again["approved"]) == (0, 0)


def test_changed_file_is_overlap_with_no_approval_for_it(trees):
    database, config, root, _run, _session = trees
    (root / "Extra" / "sub" / "b.txt").write_text("changed!!!!!!", encoding="utf-8")
    run = _scan(database, config, root)
    _canon_to_keep(database)
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "overlap"
    assert plan["different"] == ["sub/b.txt"]
    assert [p["extra"]["path_in_folder"] for p in plan["pairs"]] == ["a.txt"]


def test_extra_and_missing_entries_are_overlap(trees):
    database, config, root, _run, _session = trees
    (root / "Extra" / "new.txt").write_text("only here", encoding="utf-8")
    (root / "Keep" / "sub" / "b.txt").unlink()
    run = _scan(database, config, root)
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "overlap"
    assert plan["only_in_extra"] == ["new.txt", "sub/b.txt"]
    assert plan["only_in_keep"] == []


def test_unknown_hash_blocks_identical_and_approval(trees):
    database, _c, _root, run, _session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE file_signatures SET full_hash=NULL,hash_status='ERROR' WHERE entry_id=?",
        (_id(database, "Extra/a.txt"),),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "overlap"
    assert plan["incomplete"] == ["extra:a.txt"]
    assert "a.txt" not in [p["extra"]["path_in_folder"] for p in plan["pairs"]]


def test_unreadable_entry_blocks_identical(trees):
    database, _c, _root, run, _session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE filesystem_entries SET scan_status='ERROR' WHERE id=?",
        (_id(database, "Keep/empty"),),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "overlap" and plan["incomplete"] == ["keep:empty"]


def test_protected_child_is_skipped_but_content_still_identical(trees):
    database, _c, _root, run, session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE classifications SET classification='PROTECTED' WHERE entry_id=?",
        (_id(database, "Extra/sub/b.txt"),),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "identical"
    assert [s["extra"]["path_in_folder"] for s in plan["skipped"]] == ["sub/b.txt"]
    assert "PROTECTED" in plan["skipped"][0]["reason"]
    apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (_id(database, "Extra/sub/b.txt"), "APPROVE_FOR_REVIEW") not in _current(database, session)


def test_keeper_conflicting_with_canonical_is_skipped(trees):
    database, _c, _root, run, _session = trees
    conn = database.connect()
    conn.execute(
        "UPDATE exact_duplicate_groups SET canonical_entry_id=? WHERE id=("
        "SELECT group_id FROM exact_duplicate_members WHERE entry_id=?)",
        (_id(database, "Extra/a.txt"), _id(database, "Extra/a.txt")),
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert [s["extra"]["path_in_folder"] for s in plan["skipped"]] == ["a.txt"]
    assert "canonical" in plan["skipped"][0]["reason"]
    assert [p["extra"]["path_in_folder"] for p in plan["pairs"]] == ["sub/b.txt"]


def test_offline_keeper_is_skipped_and_files_stay(trees):
    database, _c, root, run, _session = trees
    (root / "Keep" / "a.txt").unlink()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert [s["extra"]["path_in_folder"] for s in plan["skipped"]] == ["a.txt"]
    assert "not available" in plan["skipped"][0]["reason"]


def test_membership_change_between_preview_and_apply_is_refused(trees):
    database, _c, _root, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    conn = database.connect()
    conn.execute(
        "UPDATE classifications SET classification='PROTECTED' WHERE entry_id=?",
        (_id(database, "Extra/a.txt"),),
    )
    conn.commit()
    with pytest.raises(ValueError, match="out of date"):
        apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert _current(database, session) == set()


def test_rescan_makes_old_preview_unusable(trees):
    database, config, root, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    _scan(database, config, root)
    with pytest.raises(ValueError):
        apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert _current(database, session) == set()


def test_existing_decision_conflict_is_not_flipped(trees):
    database, _c, _root, run, session = trees
    extra = _id(database, "Extra/a.txt")
    record_decision(database, session, "ENTRY", extra, "MARK_KEEP")
    plan = folder_preview(database, run, "Keep", "Extra")
    result = apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
    assert (extra, "MARK_KEEP") in _current(database, session)
    assert any(s["entry_id"] == extra for s in result["skipped"])


def test_unicode_and_case_differences_match_but_collisions_are_ambiguous(config, database, tmp_path):
    root = tmp_path / "drive"
    (root / "Keep").mkdir(parents=True)
    (root / "Extra").mkdir()
    (root / "Keep" / "résumé.txt").write_text("cv", encoding="utf-8")
    (root / "Extra" / "RÉSUMÉ.txt").write_text("cv", encoding="utf-8")
    run = _scan(database, config, root)
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "identical" and plan["counts"]["matched"] == 1
    conn = database.connect()
    conn.execute(
        "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,"
        "entry_type,size_bytes,scan_status) SELECT scan_run_id,source_root,absolute_path||'x',"
        "'Extra/'||'résumé.TXT',name,entry_type,size_bytes,scan_status "
        "FROM filesystem_entries WHERE relative_path LIKE 'Extra/%'"
    )
    conn.commit()
    plan = folder_preview(database, run, "Keep", "Extra")
    assert plan["relation"] == "overlap" and plan["ambiguous"]


def test_bad_folder_arguments_are_rejected(trees):
    database, _c, _root, run, session = trees
    for keep, extra in (("Keep", "Keep"), ("Keep", "Keep/sub"), ("", "Extra"), ("../x", "Extra"), ("Keep", "Missing")):
        with pytest.raises(ValueError):
            folder_preview(database, run, keep, extra)
    with pytest.raises(ValueError, match="fingerprint"):
        apply_folder(database, session, run, "Keep", "Extra", "")
    with pytest.raises(ValueError, match="unknown review session"):
        apply_folder(database, 9999, run, "Keep", "Extra", "x")


def test_immutable_session_refused(trees):
    database, _c, _root, run, session = trees
    plan = folder_preview(database, run, "Keep", "Extra")
    conn = database.connect()
    conn.execute("UPDATE review_sessions SET status='LOCKED' WHERE id=?", (session,))
    conn.commit()
    with pytest.raises(ValueError, match="immutable"):
        apply_folder(database, session, run, "Keep", "Extra", plan["fingerprint"])
