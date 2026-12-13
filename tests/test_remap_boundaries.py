"""Boundary cases for the incremental exact-duplicate remap.

These are the corners the happy-path suites (``test_incremental_analysis``, ``test_incremental_remap``)
do not reach, and each one guards a way the bulk ``prior_entry_id -> entry_id`` remap could otherwise
publish something a full pass would not:

  * a *filtered* single-run scope must not be silently widened to the whole inventory by the fast path;
  * an unchanged copy that quietly *lost* its verified link must retire/refresh its group, never be
    remapped onto a current entry that no longer carries a verified link (a stale, unverifiable member);
  * unchanged entries whose prior ids span more than one baseline run are ambiguous and must fall back.

The inventory is built directly with stable, explicit ids (the shape the delta-live layer presents),
so the exact id reallocation and link state each case needs can be set up precisely.
"""

from __future__ import annotations

import hashlib
import json

from housekeeper.analysers import incremental_analysis as inc
from housekeeper.analysers.duplicate_publication import publish_groups
from housekeeper.analysers.exact_duplicates import _is_unfiltered_single_run
from housekeeper.analysers.incremental_analysis import (
    _PRIOR_RUN_AMBIGUOUS,
    _lost_verification_content_ids,
    _previous_run_id,
    plan_exact_remap,
)
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.database import Database

# --------------------------------------------------------------------------- stable-id fixtures


def _workspace(tmp_path, name):
    config = load_config(workspace_override=tmp_path / name)
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _enable_delta(monkeypatch, config, generation: int | None = 5):
    config.data["incremental"]["delta_enabled"] = True
    monkeypatch.setattr(inc, "_live_generation", lambda database, cfg, run_id: generation)


def _source(database, fp="drive-fp", mount="/drive"):
    conn = database.connect()
    return int(
        conn.execute(
            "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
            "VALUES(?,?,?) RETURNING id",
            ("drive", fp, mount),
        ).fetchone()[0]
    )


def _run(database):
    run = database.create_scan_run("/drive", "drive-fp", "cfg")
    database.connect().execute(
        "UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP WHERE id=?", (run,)
    )
    return run


def _promote(database, source_id, run):
    conn = database.connect()
    conn.execute(
        "UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source_id)
    )
    conn.commit()


def _content(database, tag):
    full_hash = hashlib.sha256(tag.encode()).hexdigest()
    conn = database.connect()
    conn.execute(
        "INSERT OR IGNORE INTO content_objects(hash_algorithm,full_hash,size_bytes) "
        "VALUES('sha256',?,?)",
        (full_hash, len(tag)),
    )
    return int(
        conn.execute(
            "SELECT id FROM content_objects WHERE full_hash=? AND size_bytes=?", (full_hash, len(tag))
        ).fetchone()[0]
    )


def _file(database, run, source_id, rel, content_id, entry_id, *, verified=True):
    conn = database.connect()
    size = int(
        conn.execute("SELECT size_bytes FROM content_objects WHERE id=?", (content_id,)).fetchone()[0]
    )
    conn.execute(
        """INSERT INTO filesystem_entries(id,scan_run_id,source_root_id,source_root,absolute_path,
               relative_path,name,suffix,entry_type,size_bytes,modified_at,device_id,
               inode_or_file_id,scan_status)
           VALUES(?,?,?,'/drive',?,?,?,'','file',?,1000.0,1,?,'OK')""",
        (entry_id, run, source_id, f"/drive/{rel}", rel, rel.rsplit("/", 1)[-1], size,
         500_000 + entry_id),
    )
    conn.execute(
        "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,size_verified,hash_verified) "
        "VALUES(?,?,?,?,?)",
        (entry_id, content_id, "VERIFIED" if verified else "PENDING", 1, 1 if verified else 0),
    )
    conn.commit()
    return entry_id


def _change(database, run, entry_id, rel, status, *, prior=None):
    evidence = {} if prior is None else {"prior_entry_id": prior}
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status,evidence_json) "
        "VALUES(?,?,?,?,?)",
        (run, entry_id, rel, status, json.dumps(evidence)),
    )
    conn.commit()


# --------------------------------------------------------------------------- filtered-scope guard


def test_is_unfiltered_single_run_accepts_only_a_plain_single_run_scope():
    assert _is_unfiltered_single_run(AnalyserScope.for_run(7))
    # Not a single run.
    assert not _is_unfiltered_single_run(AnalyserScope(scan_run_ids=frozenset({7, 8})))
    assert not _is_unfiltered_single_run(AnalyserScope())
    assert not _is_unfiltered_single_run(AnalyserScope.all_history())
    # A single run plus any narrowing facet must stand the fast path down.
    for narrowed in (
        AnalyserScope.for_run(7, under="/drive/sub"),
        AnalyserScope.for_run(7, source_id=3),
        AnalyserScope.for_run(7, detected_mime="image/png"),
        AnalyserScope.for_run(7, extensions=frozenset({".jpg"})),
        AnalyserScope.for_run(7, size_min=1),
        AnalyserScope.for_run(7, size_max=1),
        AnalyserScope.for_run(7, older_than="2020-01-01"),
        AnalyserScope.for_run(7, newer_than="2020-01-01"),
        AnalyserScope.for_run(7, classification="ARCHIVE"),
        AnalyserScope.for_run(7, only_unique=True),
        AnalyserScope.for_run(7, only_duplicate_candidates=True),
        AnalyserScope.for_run(7, content_object_ids=frozenset({1})),
    ):
        assert not _is_unfiltered_single_run(narrowed), narrowed


def test_filtered_scope_never_consults_the_remap_plan(tmp_path, monkeypatch):
    """A subtree-scoped exact run must publish through its own predicate, not the fast path.

    If the fast path engaged, ``affected_content_ids`` would bypass the ``under`` predicate and widen
    the publication to the whole inventory — so the plan must simply never be consulted.
    """
    from housekeeper.analysers import exact_duplicates as exact

    config, database = _workspace(tmp_path, "filtered")
    _enable_delta(monkeypatch, config)
    source = _source(database)
    run = _run(database)
    cc = _content(database, "AAAA")
    _file(database, run, source, "sub/a.bin", cc, 1)
    _file(database, run, source, "sub/b.bin", cc, 2)
    _promote(database, source, run)
    _change(database, run, 1, "sub/a.bin", "UNCHANGED", prior=1)
    _change(database, run, 2, "sub/b.bin", "UNCHANGED", prior=2)

    consulted: list[int] = []
    real_plan = inc.plan_exact_remap

    def spy(db, cfg, run_id):
        consulted.append(run_id)
        return real_plan(db, cfg, run_id)

    # _group_verified imports plan_exact_remap from incremental_analysis at call time, so patching the
    # attribute on that module is what the fast path would actually resolve.
    monkeypatch.setattr(inc, "plan_exact_remap", spy)

    exact._group_verified(database, AnalyserScope.for_run(run, under="/drive/sub"), None, config)
    assert consulted == []  # the filtered scope refused the fast path up front
    database.close()


# --------------------------------------------------------------------------- lost-verification guard


def _baseline_group_two_runs(database, monkeypatch, config, *, b_verified):
    """Publish a 2-member group in run ``prev`` with reallocated ids in run ``run``.

    In ``run`` the two files are UNCHANGED (new ids, prior ids in ``prev``) but the second copy's
    current link is verified only when ``b_verified`` is true.
    """
    _enable_delta(monkeypatch, config)
    source = _source(database)
    prev = _run(database)
    run = _run(database)
    cc = _content(database, "AAAA")
    # Baseline run: two verified copies, published while prev is the current inventory.
    _file(database, prev, source, "a.bin", cc, 10)
    _file(database, prev, source, "b.bin", cc, 11)
    _promote(database, source, prev)
    publish_groups(database, AnalyserScope.for_run(prev), None)
    assert database.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups")["n"] == 1
    # Current run: fresh ids carried from prev; b may have lost its verified link.
    _file(database, run, source, "a.bin", cc, 20)
    _file(database, run, source, "b.bin", cc, 21, verified=b_verified)
    _promote(database, source, run)
    _change(database, run, 20, "a.bin", "UNCHANGED", prior=10)
    _change(database, run, 21, "b.bin", "UNCHANGED", prior=11)
    return source, prev, run, cc


def test_lost_verification_marks_content_dirty(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "lost")
    _, _prev, run, cc = _baseline_group_two_runs(database, monkeypatch, config, b_verified=False)
    # The dedicated detector sees the dropped verification keyed on the prior link.
    assert _lost_verification_content_ids(database, run) == frozenset({cc})
    plan = plan_exact_remap(database, config, run)
    assert plan is not None
    assert cc in plan.content_ids  # routed through full membership derivation, not the bulk remap
    database.close()


def test_lost_verification_retires_instead_of_remapping_a_stale_member(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "lost-retire")
    _, _prev, run, _cc = _baseline_group_two_runs(database, monkeypatch, config, b_verified=False)
    plan = plan_exact_remap(database, config, run)
    assert plan is not None
    publish_groups(
        database, AnalyserScope.for_run(run), None,
        affected_content_ids=plan.content_ids, remap_run_id=plan.run_id,
    )
    # Only one verified copy remains, so a full pass would retire the group — and so must the remap.
    assert database.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups")["n"] == 0
    # No published member was repointed onto the unverified current entry (id 21).
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM exact_duplicate_members WHERE entry_id=21"
    )["n"] == 0
    # Nor onto any entry lacking a current verified link.
    stale = database.fetch_one(
        """SELECT COUNT(*) n FROM exact_duplicate_members m
           WHERE NOT EXISTS (SELECT 1 FROM entry_content_links l
             WHERE l.entry_id=m.entry_id AND l.link_status='VERIFIED'
               AND l.hash_verified=1 AND l.size_verified=1)"""
    )["n"]
    assert stale == 0
    database.close()


def test_retained_verification_still_remaps_normally(tmp_path, monkeypatch):
    """The mirror case: both copies keep their verified link, so the group is remapped, not retired."""
    config, database = _workspace(tmp_path, "kept")
    _, _prev, run, cc = _baseline_group_two_runs(database, monkeypatch, config, b_verified=True)
    assert _lost_verification_content_ids(database, run) == frozenset()
    plan = plan_exact_remap(database, config, run)
    assert plan is not None and cc not in plan.content_ids
    counts = publish_groups(
        database, AnalyserScope.for_run(run), None,
        affected_content_ids=plan.content_ids, remap_run_id=plan.run_id,
    )
    assert counts["retired"] == 0 and counts["remapped"] >= 2
    group = database.fetch_one("SELECT member_count FROM exact_duplicate_groups")
    assert group["member_count"] == 2
    # Both members are the current run's fresh, verified ids.
    members = {
        r["entry_id"]
        for r in database.fetch_all("SELECT entry_id FROM exact_duplicate_members")
    }
    assert members == {20, 21}
    database.close()


# --------------------------------------------------------------------------- ambiguous baseline guard


def test_previous_run_id_reports_the_single_baseline(tmp_path):
    _config, database = _workspace(tmp_path, "single-prior")
    source = _source(database)
    prev = _run(database)
    run = _run(database)
    cc = _content(database, "AAAA")
    _file(database, prev, source, "a.bin", cc, 10)
    _file(database, prev, source, "b.bin", cc, 11)
    _file(database, run, source, "a.bin", cc, 20)
    _file(database, run, source, "b.bin", cc, 21)
    _change(database, run, 20, "a.bin", "UNCHANGED", prior=10)
    _change(database, run, 21, "b.bin", "UNCHANGED", prior=11)
    assert _previous_run_id(database, run) == prev
    database.close()


def test_previous_run_id_is_none_without_unchanged_rows(tmp_path):
    _config, database = _workspace(tmp_path, "no-prior")
    source = _source(database)
    run = _run(database)
    cc = _content(database, "AAAA")
    _file(database, run, source, "a.bin", cc, 20)
    _change(database, run, 20, "a.bin", "NEW")
    assert _previous_run_id(database, run) is None
    database.close()


def test_ambiguous_prior_runs_fall_back_to_a_full_pass(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "ambiguous")
    _enable_delta(monkeypatch, config)
    source = _source(database)
    p1 = _run(database)
    p2 = _run(database)
    run = _run(database)
    cc = _content(database, "AAAA")
    # Two prior copies living in *different* baseline runs.
    _file(database, p1, source, "a.bin", cc, 10)
    _file(database, p2, source, "b.bin", cc, 11)
    # Carried into the current run with fresh ids.
    _file(database, run, source, "a.bin", cc, 20)
    _file(database, run, source, "b.bin", cc, 21)
    _promote(database, source, run)
    _change(database, run, 20, "a.bin", "UNCHANGED", prior=10)
    _change(database, run, 21, "b.bin", "UNCHANGED", prior=11)

    assert _previous_run_id(database, run) == _PRIOR_RUN_AMBIGUOUS
    # The ambiguity must force a conservative full pass rather than remap against a guessed baseline.
    assert plan_exact_remap(database, config, run) is None
    database.close()
