"""Regression tests for the scan-walk reconcile plan and the durable whole-tree replay flag.

Two behaviours are pinned here:

* ``DirectoryWork`` records the fallback full-re-walk flag durably, so a crash *during* the
  fallback resumes as a replay (reconciling vanished children) rather than as a pristine
  incremental scan that would leave orphans behind.
* ``_reconcile`` removes vanished children and stale orphan subtrees set-based, keyed by primary
  key, without a per-row delete loop and without full table scans per staged path.
"""

from __future__ import annotations

from housekeeper.core.scan_work import DirectoryWork


def _make_run(database, run_id=1):
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(?,'/x','fp','INTERRUPTED')",
        (run_id,),
    )
    conn.commit()


def _add_entry(database, run_id, relative_path, entry_type, scan_status="OK"):
    name = relative_path.rsplit("/", 1)[-1]
    database.connect().execute(
        "INSERT INTO filesystem_entries"
        "(scan_run_id,source_root,absolute_path,relative_path,name,entry_type,scan_status) "
        "VALUES(?,?,?,?,?,?,?)",
        (run_id, "/x", "/x/" + relative_path, relative_path, name, entry_type, scan_status),
    )


def _add_work(database, run_id, relative_path, state="DONE"):
    database.connect().execute(
        "INSERT INTO scan_directory_work(scan_run_id,relative_path,state) VALUES(?,?,?)",
        (run_id, relative_path, state),
    )


def _paths(database, run_id=1):
    return {
        r["relative_path"]
        for r in database.fetch_all(
            "SELECT relative_path FROM filesystem_entries WHERE scan_run_id=?", (run_id,)
        )
    }


def _work_paths(database, run_id=1):
    return {
        r["relative_path"]
        for r in database.fetch_all(
            "SELECT relative_path FROM scan_directory_work WHERE scan_run_id=?", (run_id,)
        )
    }


# ----------------------------------------------------------------- durable replay flag


def test_fallback_replay_flag_is_persisted_and_survives_resume(database):
    """The whole-tree replay fallback is durable: a second resume still replays everything."""
    _make_run(database)
    work = DirectoryWork(database, 1)
    assert work.begin(True, None) == [("", False)]
    assert work._replay_all is True
    # The durable witness exists.
    assert database.fetch_one(
        "SELECT 1 FROM scan_reconcile_replay_all WHERE scan_run_id=?", (1,)
    )

    # A later resume (fresh object, as after a crash) reads it back and replays again, even though
    # work rows now exist and a rediscovered directory is a pristine PENDING row.
    _add_work(database, 1, "dir", state="PENDING")
    database.connect().commit()

    resumed = DirectoryWork(database, 1)
    resumed.begin(True, None)
    assert resumed._replay_all is True
    assert resumed.lease("dir") is True  # a pristine PENDING row is still a replay


def test_fresh_run_does_not_set_or_leave_a_replay_flag(database):
    """A pristine (non-resume) run clears any stale flag and never records the fallback."""
    _make_run(database)
    work = DirectoryWork(database, 1)
    # The staging tables are created lazily by begin()/_ensure_staging; make them exist before
    # seeding a stale row so the INSERT below has a table to target.
    conn = database.connect()
    work._ensure_staging(conn)
    # Seed a stale row to prove begin() clears it for a fresh walk.
    conn.execute("INSERT INTO scan_reconcile_replay_all(scan_run_id) VALUES(1)")
    conn.commit()
    work.begin(False)
    assert work._replay_all is False
    assert not database.fetch_one(
        "SELECT 1 FROM scan_reconcile_replay_all WHERE scan_run_id=?", (1,)
    )


def test_discard_clears_the_replay_flag(database):
    _make_run(database)
    work = DirectoryWork(database, 1)
    work.begin(True, None)
    conn = database.connect()
    work.discard(conn)
    conn.commit()
    assert not database.fetch_one(
        "SELECT 1 FROM scan_reconcile_replay_all WHERE scan_run_id=?", (1,)
    )


# ------------------------------------------------------------------- reconcile semantics


def test_reconcile_removes_vanished_child_and_its_subtree(database):
    _make_run(database)
    _add_entry(database, 1, "dir", "directory")
    _add_entry(database, 1, "dir/keep.txt", "file")
    _add_entry(database, 1, "dir/gone", "directory")
    _add_entry(database, 1, "dir/gone/inner.txt", "file")
    _add_work(database, 1, "dir/gone")
    database.connect().commit()

    work = DirectoryWork(database, 1)
    work.begin(True, None)
    work.record_seen("dir", "dir/keep.txt")  # gone is absent -> vanished
    conn = database.connect()
    work.apply(conn)  # flush seen rows
    work._reconcile(conn, "dir")
    conn.commit()

    assert _paths(database) == {"dir", "dir/keep.txt"}
    assert "dir/gone" not in _work_paths(database)


def test_reconcile_strips_orphan_subtree_of_directory_replaced_by_file(database):
    _make_run(database)
    _add_entry(database, 1, "dir", "directory")
    _add_entry(database, 1, "dir/sub", "file")  # was a directory, re-stated as a file
    _add_entry(database, 1, "dir/sub/old.txt", "file")  # stale orphan descendant
    _add_work(database, 1, ["dir/sub", "old.txt"][0])
    database.connect().commit()

    work = DirectoryWork(database, 1)
    work.begin(True, None)
    work.record_seen("dir", "dir/sub")
    conn = database.connect()
    work.apply(conn)
    work._reconcile(conn, "dir")
    conn.commit()

    paths = _paths(database)
    assert "dir/sub" in paths  # the child itself is kept
    assert "dir/sub/old.txt" not in paths  # the stale subtree is stripped
    assert "dir/sub" not in _work_paths(database)


def test_reconcile_preserves_subtree_of_unreadable_entry(database):
    """An entry that could not be re-stated this run keeps its subtree for the next resume."""
    _make_run(database)
    _add_entry(database, 1, "dir", "directory")
    _add_entry(database, 1, "dir/sub", "file", scan_status="ERROR")
    _add_entry(database, 1, "dir/sub/old.txt", "file")
    database.connect().commit()

    work = DirectoryWork(database, 1)
    work.begin(True, None)
    work.record_seen("dir", "dir/sub")
    conn = database.connect()
    work.apply(conn)
    work._reconcile(conn, "dir")
    conn.commit()

    assert "dir/sub/old.txt" in _paths(database)


def test_reconcile_delete_plan_uses_indexes_not_full_scans(database):
    """The entry delete seeks by primary key and resolves staged paths through an index."""
    _make_run(database)
    _add_entry(database, 1, "dir", "directory")
    _add_entry(database, 1, "dir/gone", "file")
    database.connect().commit()
    conn = database.connect()
    # Create the staging tables before inserting into scan_reconcile_gone.
    DirectoryWork(database, 1)._ensure_staging(conn)
    conn.execute(
        "INSERT INTO scan_reconcile_gone"
        "(scan_run_id,directory,path,low,high,include_self) "
        "VALUES(1,'dir','dir/gone','dir/gone/','dir/gone/\U0010ffff',1)"
    )

    def plan_detail(sql):
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        return " | ".join(str(row[-1]) for row in rows)

    # The point branch resolves each staged path through the UNIQUE(scan_run_id,relative_path)
    # index by equality; the range branch resolves the half-open subtree bounds through the same
    # index. Both are index SEARCHes — never a full table SCAN of filesystem_entries.
    point_sql = (
        "DELETE FROM filesystem_entries WHERE id IN ("
        "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
        "ON fe.scan_run_id=g.scan_run_id AND fe.relative_path=g.path "
        "WHERE g.scan_run_id=1 AND g.directory='dir' AND g.include_self=1)"
    )
    range_sql = (
        "DELETE FROM filesystem_entries WHERE id IN ("
        "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
        "ON fe.scan_run_id=g.scan_run_id "
        "AND fe.relative_path>=g.low AND fe.relative_path<g.high "
        "WHERE g.scan_run_id=1 AND g.directory='dir')"
    )
    combined_sql = (
        "DELETE FROM filesystem_entries WHERE id IN ("
        "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
        "ON fe.scan_run_id=g.scan_run_id AND fe.relative_path=g.path "
        "WHERE g.scan_run_id=1 AND g.directory='dir' AND g.include_self=1 "
        "UNION ALL "
        "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
        "ON fe.scan_run_id=g.scan_run_id "
        "AND fe.relative_path>=g.low AND fe.relative_path<g.high "
        "WHERE g.scan_run_id=1 AND g.directory='dir')"
    )

    for sql in (point_sql, range_sql, combined_sql):
        detail = plan_detail(sql)
        assert "SCAN filesystem_entries" not in detail
        assert "SEARCH filesystem_entries" in detail
