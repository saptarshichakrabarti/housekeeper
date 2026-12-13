"""PR 7: change-proportional publication and rollup.

The fast path narrows the exact-duplicate publication and the directory rollup to a *dirty set* derived
from ``scan_entry_changes``. These tests prove three things that matter: it is gated and falls back
conservatively; when it does fire it skips measurable work and never leaves a stale id; and the state it
produces is byte-for-byte what a full pass would have produced.

Entry-id stability is the whole premise, and the legacy scanner reallocates ids per run, so the reuse
cases build a stable-id inventory directly (the shape the delta-live layer presents): one row per path
carried forward with its id, ``scan_entry_changes`` describing the diff against the previous snapshot.
"""

from __future__ import annotations

import hashlib
import json
import sys
import types

from housekeeper.analysers import incremental_analysis as inc
from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.directory_rollup import ROLLUP_MODE_ENV, rollup_run
from housekeeper.analysers.duplicate_publication import publish_groups
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.analysers.incremental_analysis import plan_incremental
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.scanner import DriveScanner

# --------------------------------------------------------------------------- stable-id inventory


def _workspace(tmp_path, name):
    config = load_config(workspace_override=tmp_path / name)
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _enable_delta(monkeypatch, config, generation: int | None = 7):
    """Turn the fast path on and make the live generation deterministic.

    Patches ``_live_generation`` directly so the gating logic is tested without depending on the
    (separately owned) ``housekeeper.delta.live`` module existing; the real import wiring has its own
    test below.
    """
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


def _run(database, mount="/drive", fp="drive-fp"):
    run = database.create_scan_run(mount, fp, "cfg")
    database.connect().execute(
        "UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP WHERE id=?", (run,)
    )
    return run


def _promote(database, source_id, run):
    database.connect().execute(
        "UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source_id)
    )
    database.connect().commit()


def _content(database, tag, size=None):
    size = len(tag) if size is None else size
    full_hash = hashlib.sha256(tag.encode()).hexdigest()
    conn = database.connect()
    conn.execute(
        "INSERT OR IGNORE INTO content_objects(hash_algorithm,full_hash,size_bytes) "
        "VALUES('sha256',?,?)",
        (full_hash, size),
    )
    return int(
        conn.execute(
            "SELECT id FROM content_objects WHERE full_hash=? AND size_bytes=?", (full_hash, size)
        ).fetchone()[0]
    )


def _file(database, run, source_id, rel, content_id, *, entry_id=None, mount="/drive", mtime=1000.0):
    conn = database.connect()
    size = int(
        conn.execute("SELECT size_bytes FROM content_objects WHERE id=?", (content_id,)).fetchone()[0]
    )
    inode = 500_000 + (entry_id if entry_id is not None else abs(hash(rel)) % 400_000)
    cols = (
        "scan_run_id,source_root_id,source_root,absolute_path,relative_path,name,suffix,"
        "entry_type,size_bytes,modified_at,device_id,inode_or_file_id,scan_status"
    )
    vals = [
        run, source_id, mount, f"{mount}/{rel}", rel, rel.rsplit("/", 1)[-1], "",
        "file", size, mtime, 1, inode, "OK",
    ]
    if entry_id is not None:
        eid = int(
            conn.execute(
                f"INSERT INTO filesystem_entries(id,{cols}) "
                f"VALUES({','.join('?' * (len(vals) + 1))}) RETURNING id",
                (entry_id, *vals),
            ).fetchone()[0]
        )
    else:
        eid = int(
            conn.execute(
                f"INSERT INTO filesystem_entries({cols}) "
                f"VALUES({','.join('?' * len(vals))}) RETURNING id",
                vals,
            ).fetchone()[0]
        )
    conn.execute(
        "INSERT INTO file_signatures(entry_id,full_hash,hash_algorithm,hash_status) "
        "SELECT ?,full_hash,'sha256','OK' FROM content_objects WHERE id=?",
        (eid, content_id),
    )
    conn.execute(
        "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,size_verified,hash_verified) "
        "VALUES(?,?,'VERIFIED',1,1)",
        (eid, content_id),
    )
    conn.commit()
    return eid


def _directory(database, run, source_id, rel, *, entry_id=None, mount="/drive", mtime=1000.0):
    conn = database.connect()
    cols = (
        "scan_run_id,source_root_id,source_root,absolute_path,relative_path,name,"
        "entry_type,size_bytes,modified_at,scan_status"
    )
    vals = [
        run, source_id, mount, (f"{mount}/{rel}" if rel else mount), rel,
        (rel.rsplit("/", 1)[-1] or "drive"), "directory", 0, mtime, "OK",
    ]
    if entry_id is not None:
        eid = int(
            conn.execute(
                f"INSERT INTO filesystem_entries(id,{cols}) "
                f"VALUES({','.join('?' * (len(vals) + 1))}) RETURNING id",
                (entry_id, *vals),
            ).fetchone()[0]
        )
    else:
        eid = int(
            conn.execute(
                f"INSERT INTO filesystem_entries({cols}) "
                f"VALUES({','.join('?' * len(vals))}) RETURNING id",
                vals,
            ).fetchone()[0]
        )
    conn.commit()
    return eid


def _change(database, run, entry_id, rel, status, *, prior=None, previous=None):
    evidence: dict = {}
    if prior is not None:
        evidence["prior_entry_id"] = prior
    if previous is not None:
        evidence["previous_entry_id"] = previous
    database.connect().execute(
        "INSERT INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status,evidence_json) "
        "VALUES(?,?,?,?,?)",
        (run, entry_id, rel, status, json.dumps(evidence)),
    )
    database.connect().commit()


def _published(database):
    """ID-independent view of everything the publication wrote (mirrors test_duplicate_publication)."""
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
        """SELECT r.source_type,r.target_type,r.confidence,r.evidence_json,g.full_hash,
                  COALESCE(e.relative_path,'') path
           FROM relationships r JOIN exact_duplicate_groups g ON g.id=r.source_id
           LEFT JOIN filesystem_entries e ON r.target_type='ENTRY' AND e.id=r.target_id
           WHERE r.relationship_type='EXACT_DUPLICATE_MEMBER'"""
    )
    return (
        sorted(tuple(r) for r in groups),
        sorted(tuple(r) for r in members),
        sorted(tuple(r) for r in edges),
    )


# --------------------------------------------------------------------------- gating / fallback


def test_plan_is_none_unless_every_gate_passes(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "gates")
    source = _source(database)
    run = _run(database)
    content = _content(database, "dup")
    a = _file(database, run, source, "a.bin", content, entry_id=1)
    b = _file(database, run, source, "b.bin", content, entry_id=2)
    _promote(database, source, run)
    _change(database, run, a, "a.bin", "UNCHANGED", prior=a)
    _change(database, run, b, "b.bin", "UNCHANGED", prior=b)

    # delta_enabled defaults off.
    assert plan_incremental(database, config, run) is None
    # On, but no live generation available.
    _enable_delta(monkeypatch, config, generation=None)
    assert plan_incremental(database, config, run) is None
    # On and live: now a plan exists.
    _enable_delta(monkeypatch, config, generation=4)
    assert plan_incremental(database, config, run) is not None
    # A run that is not the current inventory cannot be narrowed.
    assert plan_incremental(database, config, run + 999) is None
    database.close()


def test_reallocated_ids_force_a_full_pass(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "unstable")
    _enable_delta(monkeypatch, config, generation=3)
    source = _source(database)
    run = _run(database)
    content = _content(database, "dup")
    a = _file(database, run, source, "a.bin", content, entry_id=10)
    b = _file(database, run, source, "b.bin", content, entry_id=11)
    _promote(database, source, run)
    # An UNCHANGED row whose prior id differs from the current id: the legacy per-run reallocation. One
    # such row is enough to refuse the fast path, because a reused group member id could be stale.
    _change(database, run, a, "a.bin", "UNCHANGED", prior=a)
    _change(database, run, b, "b.bin", "UNCHANGED", prior=999)
    assert plan_incremental(database, config, run) is None
    database.close()


def test_live_generation_is_read_from_the_delta_live_module(tmp_path, monkeypatch):
    """The real ``from ..delta.live import live_generation`` path, exercised with an injected module."""
    config, database = _workspace(tmp_path, "live-import")
    config.data["incremental"]["delta_enabled"] = True
    source = _source(database)
    run = _run(database)
    a = _file(database, run, source, "a.bin", _content(database, "dup"), entry_id=1)
    b = _file(database, run, source, "b.bin", _content(database, "dup"), entry_id=2)
    _promote(database, source, run)
    _change(database, run, a, "a.bin", "UNCHANGED", prior=a)
    _change(database, run, b, "b.bin", "UNCHANGED", prior=b)

    calls: list[int] = []
    module = types.ModuleType("housekeeper.delta.live")

    def live_generation(db, cfg, run_id):
        calls.append(run_id)
        return 9

    module.live_generation = live_generation  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.delta.live", module)

    plan = plan_incremental(database, config, run)
    assert plan is not None and plan.generation == 9
    assert calls == [run]  # the module's function was actually consulted

    # A module that raises must be swallowed into a conservative fallback, never propagated.
    def boom(db, cfg, run_id):
        raise RuntimeError("delta store offline")

    module.live_generation = boom  # type: ignore[attr-defined]
    assert plan_incremental(database, config, run) is None
    database.close()


def test_first_scan_without_a_change_record_falls_back(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "first")
    _enable_delta(monkeypatch, config, generation=1)
    source = _source(database)
    run = _run(database)
    _file(database, run, source, "a.bin", _content(database, "x"), entry_id=1)
    _promote(database, source, run)
    # No scan_entry_changes at all (a first scan records none): nothing to diff against.
    assert plan_incremental(database, config, run) is None
    database.close()


# --------------------------------------------------------------------------- dirty content set


def _baseline_two_groups(database):
    """Inventory with duplicate groups A{a1,a2} and C{c1,c2}, plus a unique b1. Returns handles."""
    source = _source(database)
    run = _run(database)
    ca, cb, cc = _content(database, "AAAA"), _content(database, "BBBB"), _content(database, "CCCC")
    a1 = _file(database, run, source, "a1.bin", ca, entry_id=1)
    a2 = _file(database, run, source, "a2.bin", ca, entry_id=2)
    b1 = _file(database, run, source, "b1.bin", cb, entry_id=3)
    c1 = _file(database, run, source, "c1.bin", cc, entry_id=4)
    c2 = _file(database, run, source, "c2.bin", cc, entry_id=5)
    _promote(database, source, run)
    return {
        "source": source, "run": run, "ca": ca, "cb": cb, "cc": cc,
        "a1": a1, "a2": a2, "b1": b1, "c1": c1, "c2": c2,
    }


def test_dirty_set_is_only_the_touched_content(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "dirty")
    _enable_delta(monkeypatch, config)
    h = _baseline_two_groups(database)
    publish_groups(database, AnalyserScope.for_run(h["run"]), None)  # baseline, full

    # A third copy of A appears; everything else is unchanged with stable ids.
    a3 = _file(database, h["run"], h["source"], "a3.bin", h["ca"], entry_id=6)
    for eid, rel in [(1, "a1.bin"), (2, "a2.bin"), (3, "b1.bin"), (4, "c1.bin"), (5, "c2.bin")]:
        _change(database, h["run"], eid, rel, "UNCHANGED", prior=eid)
    _change(database, h["run"], a3, "a3.bin", "NEW")

    plan = plan_incremental(database, config, h["run"])
    assert plan is not None
    # Only content A is dirty — not B, not C.
    assert plan.content_ids == frozenset({h["ca"]})
    assert h["cc"] not in plan.content_ids and h["cb"] not in plan.content_ids
    database.close()


def test_incremental_publication_skips_work_and_matches_full(tmp_path, monkeypatch):
    # Reuse workspace: baseline, then a small change published incrementally.
    reuse_cfg, reuse_db = _workspace(tmp_path, "reuse")
    _enable_delta(monkeypatch, reuse_cfg)
    h = _baseline_two_groups(reuse_db)
    publish_groups(reuse_db, AnalyserScope.for_run(h["run"]), None)
    a3 = _file(reuse_db, h["run"], h["source"], "a3.bin", h["ca"], entry_id=6)
    for eid, rel in [(1, "a1.bin"), (2, "a2.bin"), (3, "b1.bin"), (4, "c1.bin"), (5, "c2.bin")]:
        _change(reuse_db, h["run"], eid, rel, "UNCHANGED", prior=eid)
    _change(reuse_db, h["run"], a3, "a3.bin", "NEW")
    plan = plan_incremental(reuse_db, reuse_cfg, h["run"])
    stats = publish_groups(
        reuse_db, AnalyserScope.for_run(h["run"]), None, affected_content_ids=plan.content_ids
    )
    # It looked at exactly one content object, not all three.
    assert stats["considered"] == 1
    assert stats["rewritten"] == 1  # only group A rewritten; C untouched

    # Forced-reference workspace: the identical final inventory, published in full.
    _full_cfg, full_db = _workspace(tmp_path, "full")
    hf = _baseline_two_groups(full_db)
    _file(full_db, hf["run"], hf["source"], "a3.bin", hf["ca"], entry_id=6)
    full_stats = publish_groups(full_db, AnalyserScope.for_run(hf["run"]), None)
    assert full_stats["considered"] == 3  # the full pass weighs every content object

    assert _published(reuse_db) == _published(full_db)
    reuse_db.close()
    full_db.close()


def test_a_vacated_copy_retires_its_group_incrementally(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "retire")
    _enable_delta(monkeypatch, config)
    source = _source(database)
    prev = _run(database)
    run = _run(database)
    cc = _content(database, "CCCC")
    # c1 is carried into the current run with its id; c2 lived only in the previous run (now gone).
    c1 = _file(database, run, source, "c1.bin", cc, entry_id=1)
    c2 = _file(database, prev, source, "c2.bin", cc, entry_id=2)
    # Publish the baseline while both are current, then move the pointer forward.
    _promote(database, source, prev)
    database.connect().execute(
        "UPDATE filesystem_entries SET scan_run_id=? WHERE id=?", (prev, c1)
    )
    database.connect().commit()
    publish_groups(database, AnalyserScope.for_run(prev), None)
    assert database.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups")["n"] == 1

    # Current run: c1 stays (stable id), c2 is MISSING.
    database.connect().execute(
        "UPDATE filesystem_entries SET scan_run_id=? WHERE id=?", (run, c1)
    )
    database.connect().commit()
    _promote(database, source, run)
    _change(database, run, c1, "c1.bin", "UNCHANGED", prior=c1)
    _change(database, run, c2, "c2.bin", "MISSING")

    plan = plan_incremental(database, config, run)
    assert cc in plan.content_ids  # the emptied group's content is dirty
    stats = publish_groups(database, AnalyserScope.for_run(run), None, affected_content_ids=plan.content_ids)
    assert stats["retired"] == 1
    assert database.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups")["n"] == 0
    database.close()


def test_a_no_op_rescan_publishes_nothing(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "noop")
    _enable_delta(monkeypatch, config)
    h = _baseline_two_groups(database)
    publish_groups(database, AnalyserScope.for_run(h["run"]), None)
    before = _published(database)
    # Everything unchanged, stable ids.
    for eid, rel in [(1, "a1.bin"), (2, "a2.bin"), (3, "b1.bin"), (4, "c1.bin"), (5, "c2.bin")]:
        _change(database, h["run"], eid, rel, "UNCHANGED", prior=eid)
    plan = plan_incremental(database, config, h["run"])
    assert plan.content_ids == frozenset()
    stats = publish_groups(
        database, AnalyserScope.for_run(h["run"]), None, affected_content_ids=plan.content_ids
    )
    assert stats["considered"] == 0 and stats["rewritten"] == 0 and stats["retired"] == 0
    assert _published(database) == before  # byte-for-byte unchanged
    database.close()


def test_run_exact_duplicate_analysis_uses_the_plan_end_to_end(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "e2e")
    _enable_delta(monkeypatch, config)
    h = _baseline_two_groups(database)
    run_exact_duplicate_analysis(database, config, scope=AnalyserScope.for_run(h["run"]))
    _file(database, h["run"], h["source"], "a3.bin", h["ca"], entry_id=6)
    for eid, rel in [(1, "a1.bin"), (2, "a2.bin"), (3, "b1.bin"), (4, "c1.bin"), (5, "c2.bin")]:
        _change(database, h["run"], eid, rel, "UNCHANGED", prior=eid)
    _change(database, h["run"], 6, "a3.bin", "NEW")
    run_exact_duplicate_analysis(database, config, scope=AnalyserScope.for_run(h["run"]))
    members = database.fetch_one(
        "SELECT g.member_count n FROM exact_duplicate_groups g JOIN content_objects co ON co.id=g.content_object_id "
        "WHERE co.id=?",
        (h["ca"],),
    )
    assert members["n"] == 3  # group A grew to three members through the incremental path
    database.close()


# --------------------------------------------------------------------------- directory dirty set


def test_dirty_directories_are_the_ancestor_spine(tmp_path, monkeypatch):
    config, database = _workspace(tmp_path, "dirs")
    _enable_delta(monkeypatch, config)
    source = _source(database)
    run = _run(database)
    root = _directory(database, run, source, "", entry_id=100)
    d_a = _directory(database, run, source, "a", entry_id=101)
    d_ab = _directory(database, run, source, "a/b", entry_id=102)
    d_other = _directory(database, run, source, "other", entry_id=103)
    f = _file(database, run, source, "a/b/new.txt", _content(database, "n"), entry_id=1)
    _promote(database, source, run)
    _change(database, run, f, "a/b/new.txt", "NEW")
    plan = plan_incremental(database, config, run)
    # Root, a and a/b are on the spine of the change; the sibling "other" is not.
    assert plan.directory_ids == frozenset({root, d_a, d_ab})
    assert d_other not in plan.directory_ids
    database.close()


def test_incremental_summaries_rebuild_only_dirty_directories(tmp_path, config, database):
    # A real two-directory tree; an untouched directory's summary must survive a dirty-only rebuild.
    root = tmp_path / "src"
    (root / "touched").mkdir(parents=True)
    (root / "quiet").mkdir()
    (root / "touched" / "x.txt").write_text("hello", encoding="utf-8")
    (root / "quiet" / "y.txt").write_text("world", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)  # full baseline

    quiet = database.fetch_one(
        "SELECT id FROM filesystem_entries WHERE relative_path='quiet' AND entry_type='directory'"
    )["id"]
    touched = database.fetch_one(
        "SELECT id FROM filesystem_entries WHERE relative_path='touched' AND entry_type='directory'"
    )["id"]
    # Vandalise the quiet summary; a dirty-only rebuild of 'touched' must not fix (or touch) it.
    database.connect().execute(
        "UPDATE directory_summaries SET recursive_file_count=999 WHERE entry_id=?", (quiet,)
    )
    database.connect().commit()
    build_directory_summaries(database, config, only_directory_ids={touched})
    assert database.fetch_one(
        "SELECT recursive_file_count n FROM directory_summaries WHERE entry_id=?", (quiet,)
    )["n"] == 999  # left exactly as it was
    assert database.fetch_one(
        "SELECT recursive_file_count n FROM directory_summaries WHERE entry_id=?", (touched,)
    )["n"] == 1  # rebuilt


def test_empty_dirty_set_leaves_all_summaries(tmp_path, config, database):
    root = tmp_path / "src"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f.txt").write_text("data", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    build_directory_summaries(database, config)
    before = database.fetch_one("SELECT COUNT(*) n FROM directory_summaries")["n"]
    build_directory_summaries(database, config, only_directory_ids=set())
    assert database.fetch_one("SELECT COUNT(*) n FROM directory_summaries")["n"] == before


def test_directory_overlap_runs_with_the_delta_flag_on(tmp_path, config, database, monkeypatch):
    # The real scanner reallocates ids, so the overlap stage falls back to a full summary rebuild even
    # with the flag on — this exercises that the plan lookup wired into the stage does not break it.
    root = tmp_path / "src"
    (root / "one").mkdir(parents=True)
    (root / "two").mkdir()
    (root / "one" / "shared.txt").write_text("shared body", encoding="utf-8")
    (root / "two" / "shared.txt").write_text("shared body", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    config.data["incremental"]["delta_enabled"] = True
    monkeypatch.setattr(inc, "_live_generation", lambda db, cfg, run_id: 1)
    run_directory_overlap_analysis(database, config)  # must not raise
    assert database.fetch_one("SELECT COUNT(*) n FROM directory_summaries")["n"] > 0


# --------------------------------------------------------------------------- rollup spill parity


def _summaries(database):
    fields = (
        "recursive_file_count", "recursive_directory_count", "recursive_size_bytes",
        "unique_full_hash_count", "duplicate_file_count", "extension_distribution_json",
        "earliest_modified_at", "latest_modified_at", "content_signature",
    )
    return {
        r["relative_path"]: tuple(r[k] for k in fields)
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id"
        )
    }


def test_spill_rollup_is_byte_identical_to_memory(tmp_path, config, database, monkeypatch):
    import random

    root = tmp_path / "src"
    root.mkdir()
    rng = random.Random(11)
    names = ["a", "a b", "a-b", "deep", "z"]
    for _ in range(50):
        parts = [rng.choice(names) for _ in range(rng.randint(1, 4))]
        folder = root.joinpath(*parts)
        folder.mkdir(parents=True, exist_ok=True)
        suffix = rng.choice([".txt", ".bin", "", ".md"])
        (folder / f"f{rng.randint(0, 9)}{suffix}").write_text(
            f"content {rng.randint(0, 20)}", encoding="utf-8"
        )
    (root / "top.txt").write_text("content 3", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    # Some unhashed files, so distinct counts and coverage diverge — the interesting case.
    database.connect().execute("UPDATE file_signatures SET full_hash=NULL WHERE entry_id%5=0")
    database.connect().commit()

    monkeypatch.setenv(ROLLUP_MODE_ENV, "memory")
    build_directory_summaries(database, config)
    in_memory = _summaries(database)

    monkeypatch.setenv(ROLLUP_MODE_ENV, "spill")
    build_directory_summaries(database, config)
    spilled = _summaries(database)

    assert spilled == in_memory
    assert in_memory  # the tree was non-trivial


def test_spill_direct_call_matches_memory_on_simple_tree(tmp_path, config, database, monkeypatch):
    root = tmp_path / "src"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "c").mkdir()
    (root / "a" / "b" / "x.txt").write_text("same", encoding="utf-8")
    (root / "a" / "c" / "y.txt").write_text("same", encoding="utf-8")
    (root / "a" / "b" / "z.bin").write_text("other", encoding="utf-8")
    DriveScanner(database, config).scan(root, incremental=False)
    run_exact_duplicate_analysis(database, config)
    run = database.fetch_one("SELECT MAX(id) m FROM scan_runs")["m"]
    directories = [
        (r["id"], r["relative_path"])
        for r in database.fetch_all(
            "SELECT id,relative_path FROM filesystem_entries WHERE scan_run_id=? AND entry_type='directory'",
            (run,),
        )
    ]
    monkeypatch.delenv(ROLLUP_MODE_ENV, raising=False)
    memory_rows = sorted(rollup_run(database, directories, run))
    monkeypatch.setenv(ROLLUP_MODE_ENV, "spill")
    spill_rows = sorted(rollup_run(database, directories, run))
    assert spill_rows == memory_rows


# ----------------------------------------------------------------- end-to-end conservative fallback


def test_real_scanner_two_scans_stay_correct_under_delta_flag(tmp_path, monkeypatch):
    """The real scanner reallocates ids, so even with the flag on the fast path must not fire —
    and the published groups must equal a plain re-run (no stale ids, no dropped peers)."""
    config, database = _workspace(tmp_path, "real")
    _enable_delta(monkeypatch, config, generation=2)
    root = tmp_path / "drive"
    (root / "dup").mkdir(parents=True)
    (root / "dup" / "one.bin").write_bytes(b"identical-bytes")
    (root / "dup" / "two.bin").write_bytes(b"identical-bytes")
    (root / "solo.txt").write_text("unique", encoding="utf-8")
    scanner = DriveScanner(database, config)
    scanner.scan(root, incremental=True)
    run_exact_duplicate_analysis(database, config, scope=AnalyserScope.current(database))
    # Add a third identical copy and rescan.
    (root / "dup" / "three.bin").write_bytes(b"identical-bytes")
    scanner.scan(root, incremental=True)
    run = scanner.last_run_id
    # The fast path must have refused (ids were reallocated this run).
    assert plan_incremental(database, config, run) is None
    run_exact_duplicate_analysis(database, config, scope=AnalyserScope.for_run(run))
    group = database.fetch_one(
        "SELECT g.member_count n FROM exact_duplicate_groups g "
        "JOIN exact_duplicate_members m ON m.group_id=g.id "
        "JOIN filesystem_entries e ON e.id=m.entry_id WHERE e.scan_run_id=? GROUP BY g.id",
        (run,),
    )
    assert group["n"] == 3  # all three current copies, with current (not stale) ids
    # Every published member is a current-inventory entry — no stale ids survived.
    stale = database.fetch_one(
        "SELECT COUNT(*) n FROM exact_duplicate_members m JOIN filesystem_entries e ON e.id=m.entry_id "
        "WHERE e.scan_run_id<>?",
        (run,),
    )
    assert stale["n"] == 0
    database.close()
