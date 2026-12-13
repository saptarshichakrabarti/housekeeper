"""PR 3: set-based group publication must equal the reference loop, in one all-or-nothing step."""

from __future__ import annotations

import os

import pytest

import housekeeper.analysers.exact_duplicates as exact
from housekeeper.analysers.exact_duplicates import (
    GROUP_BUILDER_ENV,
    run_exact_duplicate_analysis,
)
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.jobs import JobPaused, create_job, request_pause, update_job
from housekeeper.scanner import DriveScanner


def _tree(root):
    root.mkdir(parents=True)
    (root / "deep" / "nested").mkdir(parents=True)
    bodies = {
        "a.bin": b"alpha",
        "z-copy.bin": b"alpha",
        "deep/nested/a-long-copy.bin": b"alpha",
        "b.txt": b"bravo bravo",
        "B2.TXT": b"bravo bravo",
        "solo.bin": b"only one",
        "e1": b"",
        "e2": b"",
    }
    for name, body in bodies.items():
        (root / name).write_bytes(body)
    os.link(root / "a.bin", root / "a-hardlink.bin")


def _workspace(tmp_path, name):
    config = load_config(workspace_override=tmp_path / name)
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _published(database):
    """ID-independent view of everything the publication wrote."""
    groups = database.fetch_all(
        """SELECT g.id,g.full_hash,g.size_bytes,g.member_count,g.verified,g.canonical_selection_reason,
                  ce.relative_path canonical
           FROM exact_duplicate_groups g LEFT JOIN filesystem_entries ce ON ce.id=g.canonical_entry_id"""
    )
    members = database.fetch_all(
        """SELECT g.full_hash,e.relative_path,m.is_canonical,m.readable FROM exact_duplicate_members m
           JOIN exact_duplicate_groups g ON g.id=m.group_id JOIN filesystem_entries e ON e.id=m.entry_id"""
    )
    edges = database.fetch_all(
        """SELECT r.source_type,r.target_type,r.confidence,r.evidence_json,r.relationship_version,
                  g.full_hash,COALESCE(e.relative_path,'') path
           FROM relationships r JOIN exact_duplicate_groups g ON g.id=r.source_id
           LEFT JOIN filesystem_entries e ON r.target_type='ENTRY' AND e.id=r.target_id
           WHERE r.relationship_type='EXACT_DUPLICATE_MEMBER'"""
    )
    return (
        sorted(tuple(r)[1:] for r in groups),
        # Group IDs follow digest order, as the reference allocates them.
        [r["full_hash"] for r in sorted(groups, key=lambda r: r["id"])],
        sorted(tuple(r) for r in members),
        sorted(tuple(r) for r in edges),
    )


@pytest.fixture
def both(tmp_path, monkeypatch):
    """The same tree analysed with the reference loop and with the set-based publisher."""
    _tree(tmp_path / "src")
    out = {}
    for builder in ("reference", "set"):
        config, database = _workspace(tmp_path, f"ws-{builder}")
        DriveScanner(database, config).scan(tmp_path / "src", incremental=False)
        if builder == "reference":
            monkeypatch.setenv(GROUP_BUILDER_ENV, "reference")
        else:
            monkeypatch.delenv(GROUP_BUILDER_ENV, raising=False)
        out[builder] = (config, database)
    yield out, monkeypatch
    for _config, database in out.values():
        database.close()


def _run(pair, builder, monkeypatch, **kwargs):
    config, database = pair[builder]
    if builder == "reference":
        monkeypatch.setenv(GROUP_BUILDER_ENV, "reference")
    else:
        monkeypatch.delenv(GROUP_BUILDER_ENV, raising=False)
    run_exact_duplicate_analysis(database, config, **kwargs)
    return database


def test_set_based_publication_equals_the_reference(both):
    pair, monkeypatch = both
    reference = _published(_run(pair, "reference", monkeypatch))
    publication = _published(_run(pair, "set", monkeypatch))
    assert publication == reference
    assert len(reference[0]) == 3  # alpha, bravo, empty
    # Keeper: shortest path, then lowercase path, then id (a.bin before a-hardlink.bin; B2.TXT < b.txt? no)
    assert "a.bin" in {group[-1] for group in reference[0]}


def test_a_second_unchanged_run_is_a_no_op_and_keeps_decisions_valid(both, tmp_path):
    pair, monkeypatch = both
    database = _run(pair, "set", monkeypatch)
    first = _published(database)
    session = database.connect().execute("INSERT INTO review_sessions(name,status) VALUES('s','OPEN')").lastrowid
    gids = [r["id"] for r in database.fetch_all("SELECT id FROM exact_duplicate_groups")]
    for gid in gids:
        database.connect().execute(
            "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current) "
            "VALUES(?,?,?,?,1)",
            (session, "DUPLICATE_GROUP", gid, "APPROVE_FOR_REVIEW"),
        )
    database.connect().commit()
    ids_before = sorted(gids)
    _run(pair, "set", monkeypatch)
    assert _published(database) == first
    assert sorted(r["id"] for r in database.fetch_all("SELECT id FROM exact_duplicate_groups")) == ids_before
    # Membership did not change, so nothing was invalidated (the reference marked every decision).
    assert database.fetch_one("SELECT COUNT(*) n FROM review_decisions WHERE stale=1")["n"] == 0


def test_a_changed_group_and_a_retired_group_go_stale_but_an_unchanged_one_does_not(both):
    pair, monkeypatch = both
    _config, database = pair["set"]
    _run(pair, "set", monkeypatch)
    session = database.connect().execute("INSERT INTO review_sessions(name,status) VALUES('s','OPEN')").lastrowid
    groups = {r["size_bytes"]: r["id"] for r in database.fetch_all("SELECT id,size_bytes FROM exact_duplicate_groups")}
    assert set(groups) == {5, 11, 0}  # alpha, bravo, the empty files
    for gid in groups.values():
        database.connect().execute(
            "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current) "
            "VALUES(?,?,?,?,1)",
            (session, "DUPLICATE_GROUP", gid, "APPROVE_FOR_REVIEW"),
        )
    # Alpha's keeper changes (a user override); one of the two empty files disappears.
    chosen = database.fetch_one(
        "SELECT entry_id FROM exact_duplicate_members m JOIN filesystem_entries e ON e.id=m.entry_id "
        "WHERE m.group_id=? AND e.relative_path='z-copy.bin'",
        (groups[5],),
    )["entry_id"]
    database.connect().execute(
        "INSERT INTO canonical_overrides(duplicate_group_id,canonical_entry_id) VALUES(?,?)", (groups[5], chosen)
    )
    database.connect().execute(
        "DELETE FROM filesystem_entries WHERE relative_path='e2'"
    )
    database.connect().commit()
    _run(pair, "set", monkeypatch)
    stale = {r["target_id"]: r["stale"] for r in database.fetch_all("SELECT target_id,stale FROM review_decisions")}
    assert stale[groups[5]] == 1  # keeper changed
    assert stale[groups[0]] == 1  # retired
    assert stale[groups[11]] == 0  # untouched
    assert database.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups WHERE size_bytes=0")["n"] == 0
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM relationships WHERE source_id=? AND relationship_type='EXACT_DUPLICATE_MEMBER'",
        (groups[0],),
    )["n"] == 0


def test_a_scoped_run_does_not_erase_other_groups_edges(both):
    pair, monkeypatch = both
    config, database = pair["set"]
    _run(pair, "set", monkeypatch)
    all_edges = database.fetch_one("SELECT COUNT(*) n FROM relationships WHERE relationship_type='EXACT_DUPLICATE_MEMBER'")["n"]
    run_id = database.fetch_one("SELECT MAX(id) n FROM scan_runs")["n"]
    scoped = AnalyserScope.for_run(run_id, extensions=frozenset({".txt"}))
    run_exact_duplicate_analysis(database, config, scope=scoped)
    # The .bin and extensionless groups are outside this scope: their edges must survive.
    assert database.fetch_one("SELECT COUNT(*) n FROM relationships WHERE relationship_type='EXACT_DUPLICATE_MEMBER'")["n"] > 0
    survivors = database.fetch_all(
        "SELECT g.size_bytes FROM exact_duplicate_groups g JOIN relationships r ON r.source_id=g.id "
        "WHERE r.relationship_type='EXACT_DUPLICATE_MEMBER' AND r.target_type='CONTENT_OBJECT'"
    )
    assert {r["size_bytes"] for r in survivors} >= {5, 0}
    assert all_edges >= 1


def test_a_user_override_wins_and_survives_republication(both):
    pair, monkeypatch = both
    _config, database = pair["set"]
    _run(pair, "set", monkeypatch)
    alpha = database.fetch_one("SELECT id FROM exact_duplicate_groups WHERE size_bytes=5")["id"]
    chosen = database.fetch_one(
        "SELECT e.id FROM exact_duplicate_members m JOIN filesystem_entries e ON e.id=m.entry_id "
        "WHERE m.group_id=? AND e.relative_path='deep/nested/a-long-copy.bin'",
        (alpha,),
    )["id"]
    database.connect().execute(
        "INSERT INTO canonical_overrides(duplicate_group_id,canonical_entry_id) VALUES(?,?)", (alpha, chosen)
    )
    database.connect().commit()
    _run(pair, "set", monkeypatch)
    row = database.fetch_one(
        "SELECT canonical_entry_id,canonical_selection_reason,id FROM exact_duplicate_groups WHERE size_bytes=5"
    )
    assert row["canonical_entry_id"] == chosen and row["id"] == alpha
    assert row["canonical_selection_reason"] == "user canonical override"


def test_a_stop_before_writing_leaves_the_previous_publication_untouched(both):
    pair, monkeypatch = both
    config, database = pair["set"]
    _run(pair, "set", monkeypatch)
    before = _published(database)
    job = create_job(database, "TEST")
    update_job(database, job, "RUNNING")
    request_pause(database, job)
    from housekeeper import jobs

    jobs._last_poll.clear()
    with pytest.raises(JobPaused):
        run_exact_duplicate_analysis(database, config, job_id=job)
    assert _published(database) == before


def test_temp_store_is_restored_and_no_scratch_tables_remain(both):
    pair, monkeypatch = both
    database = _run(pair, "set", monkeypatch)
    assert database.connect().execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
    assert not database.connect().execute("SELECT name FROM sqlite_temp_master WHERE name LIKE 'dup_%'").fetchall()
    assert exact._group_verified_reference is not None
