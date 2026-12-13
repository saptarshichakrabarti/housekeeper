"""PR 2: incremental exact-duplicate publication on real rescans.

The real scanner allocates a fresh ``filesystem_entries`` row every run, so the previous writer's
stable-id fast path never engaged. These tests drive the publisher through *actual* rescans (new ids
each run), proving the ``prior_entry_id -> entry_id`` remap keeps the publication equal to a full
rebuild while refreshing only the content a change could have touched — never fabricating stable ids.
"""

from __future__ import annotations

import housekeeper.analysers.incremental_analysis as inc
from housekeeper.analysers.exact_duplicates import (
    _ensure_candidate_links,
    run_exact_duplicate_analysis,
)
from housekeeper.analysers.incremental_analysis import plan_exact_remap
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.scanner import DriveScanner


def _workspace(tmp_path, name):
    config = load_config(workspace_override=tmp_path / name)
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _enable_delta(config, monkeypatch):
    """Opt in and stand in for the (separately provided) live-generation health check."""
    config.data["incremental"]["delta_enabled"] = True
    monkeypatch.setattr(inc, "_live_generation", lambda *a, **k: 1)


def _views(database):
    """An id-independent snapshot of the publication, keyed on relative paths that survive a rescan."""
    groups = database.fetch_all(
        """SELECT g.full_hash,g.size_bytes,g.member_count,g.verified,g.canonical_selection_reason,
                  ce.relative_path canonical
           FROM exact_duplicate_groups g LEFT JOIN filesystem_entries ce ON ce.id=g.canonical_entry_id"""
    )
    members = database.fetch_all(
        """SELECT g.full_hash,e.relative_path,m.is_canonical,m.readable FROM exact_duplicate_members m
           JOIN exact_duplicate_groups g ON g.id=m.group_id JOIN filesystem_entries e ON e.id=m.entry_id"""
    )
    edges = database.fetch_all(
        """SELECT r.target_type,r.evidence_json,g.full_hash,COALESCE(e.relative_path,'') path
           FROM relationships r JOIN exact_duplicate_groups g ON g.id=r.source_id
           LEFT JOIN filesystem_entries e ON r.target_type='ENTRY' AND e.id=r.target_id
           WHERE r.relationship_type='EXACT_DUPLICATE_MEMBER'"""
    )
    return (
        sorted(tuple(r) for r in groups),
        sorted(tuple(r) for r in members),
        sorted(tuple(r) for r in edges),
    )


def _latest_run(database):
    return database.fetch_one("SELECT MAX(id) m FROM scan_runs")["m"]


def _write(root, layout):
    for name, body in layout.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def _full_rebuild(tmp_path, name, layout):
    """A from-scratch workspace: one plain scan of ``layout`` and a full publication, no delta."""
    config, database = _workspace(tmp_path, name)
    root = tmp_path / f"{name}-tree"
    _write(root, layout)
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    return database


def _republish_incremental(database, config):
    """Mirror ``run_exact_duplicate_analysis``'s internals so the publish counts can be inspected."""
    run_id = _latest_run(database)
    scope = AnalyserScope.for_run(run_id)
    _ensure_candidate_links(database, config, scope)
    plan = plan_exact_remap(database, config, run_id)
    assert plan is not None, "the fast path must engage on a real rescan under delta_enabled"
    from housekeeper.analysers.duplicate_publication import publish_groups

    return plan, publish_groups(
        database, scope, None, affected_content_ids=plan.content_ids, remap_run_id=plan.run_id
    )


# --- the three canonical shapes, each compared against a full rebuild of the same final tree -------

_BASE = {
    "alpha/one.bin": b"alpha-body",
    "alpha/two.bin": b"alpha-body",
    "bravo/one.txt": b"bravo-body-xx",
    "deep/nested/bravo-copy.txt": b"bravo-body-xx",
    "solo.dat": b"unique",
}


def _baseline(tmp_path, name, monkeypatch):
    config, database = _workspace(tmp_path, name)
    root = tmp_path / f"{name}-tree"
    _write(root, _BASE)
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=True)
    run_exact_duplicate_analysis(database, config)  # baseline publish, delta still off
    _enable_delta(config, monkeypatch)
    return config, database, root, scanner


def test_unchanged_rescan_remaps_without_rewriting(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    before = _views(database)
    old_entry_ids = {
        r["entry_id"] for r in database.fetch_all("SELECT entry_id FROM exact_duplicate_members")
    }

    scanner.scan(root, incremental=True)  # a genuine rescan: every entry gets a brand-new id
    plan, counts = _republish_incremental(database, config)

    # The published state is unchanged by path, but every member now points at a fresh current id.
    assert _views(database) == before
    new_entry_ids = {
        r["entry_id"] for r in database.fetch_all("SELECT entry_id FROM exact_duplicate_members")
    }
    assert new_entry_ids.isdisjoint(old_entry_ids)  # real reuse, not a fabricated stable id
    # Narrowed: nothing was refreshed, the two groups were carried forward by the bulk remap.
    assert counts["considered"] == 0
    assert counts["rewritten"] == 0
    assert counts["remapped"] >= 4  # four duplicate members (two groups of two)
    assert plan.content_ids == frozenset()


def test_unchanged_rescan_equals_full_rebuild(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    scanner.scan(root, incremental=True)
    run_exact_duplicate_analysis(database, config)  # end-to-end through _group_verified's remap
    full = _full_rebuild(tmp_path, "full", _BASE)
    assert _views(database) == _views(full)


def test_churn_refreshes_only_the_changed_content(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    # A new third copy of the alpha content appears; bravo is untouched.
    _write(root, {"alpha/three.bin": b"alpha-body"})
    scanner.scan(root, incremental=True)
    _plan, counts = _republish_incremental(database, config)

    # Only the alpha content is dirty; bravo's group is carried forward by the remap.
    assert counts["considered"] == 1
    assert counts["rewritten"] == 1
    assert counts["remapped"] >= 2  # bravo's two members remapped
    alpha = database.fetch_one(
        "SELECT member_count FROM exact_duplicate_groups WHERE size_bytes=?",
        (len(b"alpha-body"),),
    )
    assert alpha["member_count"] == 3

    final = dict(_BASE)
    final["alpha/three.bin"] = b"alpha-body"
    assert _views(database) == _views(_full_rebuild(tmp_path, "full", final))


def test_vacated_group_is_retired_untouched_group_survives(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    # Alpha loses its second copy -> its group must be retired; bravo is untouched.
    (root / "alpha" / "two.bin").unlink()
    scanner.scan(root, incremental=True)
    _plan, counts = _republish_incremental(database, config)

    assert database.fetch_one(
        "SELECT COUNT(*) n FROM exact_duplicate_groups WHERE size_bytes=?", (len(b"alpha-body"),)
    )["n"] == 0
    assert counts["retired"] == 1
    # bravo stays, remapped onto the new run's ids.
    assert database.fetch_one(
        "SELECT member_count FROM exact_duplicate_groups WHERE size_bytes=?", (len(b"bravo-body-xx"),)
    )["member_count"] == 2
    assert counts["remapped"] >= 2

    final = {k: v for k, v in _BASE.items() if k != "alpha/two.bin"}
    assert _views(database) == _views(_full_rebuild(tmp_path, "full", final))


def test_remapped_group_keeps_its_review_decision_valid(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    session = database.connect().execute(
        "INSERT INTO review_sessions(name,status) VALUES('s','OPEN')"
    ).lastrowid
    bravo = database.fetch_one(
        "SELECT id FROM exact_duplicate_groups WHERE size_bytes=?", (len(b"bravo-body-xx"),)
    )["id"]
    database.connect().execute(
        "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current) "
        "VALUES(?,?,?,?,1)",
        (session, "DUPLICATE_GROUP", bravo, "APPROVE_FOR_REVIEW"),
    )
    database.connect().commit()

    scanner.scan(root, incremental=True)  # nothing changed
    _republish_incremental(database, config)

    # The group id is stable and its membership did not change, so the decision stays valid.
    assert database.fetch_one(
        "SELECT stale FROM review_decisions WHERE target_id=?", (bravo,)
    )["stale"] == 0
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM exact_duplicate_groups WHERE id=?", (bravo,)
    )["n"] == 1


# --- the guards that must fall back to a full pass instead of remapping a stale membership ---------


def test_no_plan_without_the_operator_opt_in(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    config.data["incremental"]["delta_enabled"] = False
    scanner.scan(root, incremental=True)
    assert plan_exact_remap(database, config, _latest_run(database)) is None


def test_no_plan_when_the_delta_layer_is_not_live(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    monkeypatch.setattr(inc, "_live_generation", lambda *a, **k: None)
    scanner.scan(root, incremental=True)
    assert plan_exact_remap(database, config, _latest_run(database)) is None


def test_no_plan_on_a_first_scan_without_a_baseline(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "ws")
    root = tmp_path / "ws-tree"
    _write(root, _BASE)
    _enable_delta(config, monkeypatch)
    DriveScanner(database, config).scan(root, incremental=True)
    # First scan: no change set recorded, so there is nothing to remap from.
    assert plan_exact_remap(database, config, _latest_run(database)) is None


def test_fallback_when_previous_analysis_was_skipped(tmp_path, monkeypatch):
    config, database, root, scanner = _baseline(tmp_path, "ws", monkeypatch)
    # A rescan happens but exact analysis is *not* run on it, so the publication still references the
    # first run. A second rescan's prior_entry_id map spans only the skipped run and cannot reach the
    # published members, so the plan must refuse and let a full pass republish from scratch.
    scanner.scan(root, incremental=True)
    scanner.scan(root, incremental=True)
    assert plan_exact_remap(database, config, _latest_run(database)) is None
