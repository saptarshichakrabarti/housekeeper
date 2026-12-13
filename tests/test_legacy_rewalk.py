"""Legacy full re-walk fallback: resuming a run with no work rows and no usable frontier.

An older build persisted its resume point only as ``scan_runs.frontier_json`` and wrote no
per-directory work rows. When such a run is resumed after an upgrade — or when the frontier is
missing, was dropped as over-large (NULL), or is corrupt — the resume cannot continue
incrementally and falls back to a full re-walk from the root.

That fallback is *not* a pristine scan: the interrupted run's entries are still committed, so the
re-walk must replay and reconcile the whole tree, or descendants that disappeared since the
interruption (a deleted file, a directory replaced by a file, a vanished subtree's stale entry and
work rows) would survive forever as orphans. These tests pin that behaviour, for both the serial
and the parallel walk, and confirm the legacy frontier parser rejects malformed or escaping shapes.
"""

from __future__ import annotations

import json

import pytest

from housekeeper.core.scan_work import DirectoryWork
from housekeeper.jobs import JobPaused
from housekeeper.scanner import DriveScanner


def _tree(root, dirs=4, files=5):
    root.mkdir(parents=True)
    for d in range(dirs):
        sub = root / f"dir_{d:03d}"
        sub.mkdir()
        for f in range(files):
            (sub / f"f_{f:03d}.txt").write_text(f"{d}-{f}")
    return root


def _make_legacy_interrupted(database, frontier_json):
    """Rewrite the most recent run into the shape an older build left on disk.

    A completed run has a full, committed inventory and no work rows; demoting it to INTERRUPTED
    with its work rows removed and ``frontier_json`` set to *frontier_json* is exactly the state a
    pre-work-rows build left behind — the one the full re-walk fallback must recover from.
    """
    run_id = database.fetch_one("SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1")["id"]
    conn = database.connect()
    conn.execute("DELETE FROM scan_directory_work WHERE scan_run_id=?", (run_id,))
    conn.execute(
        "UPDATE scan_runs SET status='INTERRUPTED',completed_at=NULL,frontier_json=? WHERE id=?",
        (frontier_json, run_id),
    )
    conn.execute("UPDATE source_roots SET latest_complete_scan_run_id=NULL")
    conn.commit()
    return run_id


def _files(database):
    return {
        r["relative_path"]
        for r in database.fetch_all(
            "SELECT relative_path FROM filesystem_entries WHERE entry_type='file'"
        )
    }


def _all_paths(database):
    return {
        r["relative_path"]
        for r in database.fetch_all("SELECT relative_path FROM filesystem_entries")
    }


@pytest.mark.parametrize("frontier_json", [None, "not json", "[1,2,3]", '[["a"]]', "{}"])
def test_missing_or_corrupt_frontier_replays_whole_tree(
    config, database, tmp_path, frontier_json
):
    """No work rows + a missing/corrupt frontier re-walks from the root *and* reconciles."""
    root = _tree(tmp_path / "src", dirs=4, files=5)
    config.section("scanner")["batch_size"] = 7
    DriveScanner(database, config).scan(root, incremental=False)
    run_id = _make_legacy_interrupted(database, frontier_json)

    # Vanish a file inside a directory that the completed scan committed in full.
    (root / "dir_001" / "f_002.txt").unlink()
    # Add a new file so the re-walk also discovers fresh entries.
    (root / "dir_000" / "f_new.txt").write_text("new")

    counts = DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert database.fetch_one("SELECT status FROM scan_runs WHERE id=?", (run_id,))["status"] == "COMPLETE"
    files = _files(database)
    assert "dir_001/f_002.txt" not in files, "a vanished file must be reconciled away"
    assert "dir_000/f_new.txt" in files, "a new file must be discovered by the re-walk"
    # The inventory equals the tree on disk exactly — no orphans, no missing entries.
    assert files == {
        str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()
    }
    assert counts["files"] == len(files)


def test_directory_replaced_by_file_strips_the_orphan_subtree(config, database, tmp_path):
    """A directory that becomes a file keeps its own (refreshed) row; its old subtree is removed."""
    root = _tree(tmp_path / "src", dirs=3, files=4)
    config.section("scanner")["batch_size"] = 5
    DriveScanner(database, config).scan(root, incremental=False)
    _make_legacy_interrupted(database, None)

    # dir_001 was a directory with four files; replace the whole thing with a plain file of that name.
    import shutil

    shutil.rmtree(root / "dir_001")
    (root / "dir_001").write_text("now a file")

    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    paths = _all_paths(database)
    # No descendant of the old directory survives as an orphan.
    assert not any(p.startswith("dir_001/") for p in paths), "stale subtree entries must be gone"
    # dir_001 itself is present and is now a file.
    row = database.fetch_one(
        "SELECT entry_type FROM filesystem_entries WHERE relative_path='dir_001'"
    )
    assert row is not None and row["entry_type"] == "file"
    # No stale work rows for the vanished subtree linger.
    assert not database.fetch_all(
        "SELECT 1 FROM scan_directory_work WHERE relative_path LIKE 'dir_001/%'"
    )
    assert database.fetch_one("SELECT status FROM scan_runs ORDER BY id DESC LIMIT 1")["status"] == "COMPLETE"


def test_parallel_full_rewalk_reconciles(config, database, tmp_path):
    """The parallel walk reconciles the same way the serial walk does on the legacy fallback."""
    root = _tree(tmp_path / "src", dirs=6, files=5)
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 7
    DriveScanner(database, config).scan(root, incremental=False)
    _make_legacy_interrupted(database, None)

    (root / "dir_002" / "f_001.txt").unlink()
    (root / "dir_004" / "f_003.txt").unlink()

    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    files = _files(database)
    assert "dir_002/f_001.txt" not in files
    assert "dir_004/f_003.txt" not in files
    assert files == {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    assert database.fetch_one("SELECT status FROM scan_runs ORDER BY id DESC LIMIT 1")["status"] == "COMPLETE"


def test_repeated_interruptions_of_the_fallback_reconcile_and_do_not_grow_staging(
    config, database, tmp_path, monkeypatch
):
    """Interrupting the fallback re-walk itself, repeatedly, still reconciles and bounds staging."""
    root = _tree(tmp_path / "src", dirs=6, files=5)
    config.section("scanner")["batch_size"] = 4
    DriveScanner(database, config).scan(root, incremental=False)
    run_id = _make_legacy_interrupted(database, None)

    (root / "dir_003" / "f_002.txt").unlink()

    # Interrupt the fallback re-walk twice before letting it finish, so the replay itself is resumed.
    real = DriveScanner._read_directory
    for limit in (2, 4):
        seen = {"n": 0}

        def reader(directory, sort_limit, _limit=limit, _seen=seen):
            _seen["n"] += 1
            if _seen["n"] > _limit:
                raise JobPaused("interrupt the fallback")
            return real(directory, sort_limit)

        monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(reader))
        with pytest.raises(JobPaused):
            DriveScanner(database, config).scan(root, resume=True, incremental=False)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(real))
    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    files = _files(database)
    assert "dir_003/f_002.txt" not in files
    assert files == {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
    # Staging tables are scratch and must be empty once the run is finalised.
    for table in ("scan_reconcile_seen", "scan_reconcile_gone"):
        left = database.fetch_one(
            f"SELECT COUNT(*) n FROM {table} WHERE scan_run_id=?", (run_id,)
        )["n"]
        assert left == 0, f"{table} must be cleared on completion"
    assert database.fetch_one("SELECT status FROM scan_runs WHERE id=?", (run_id,))["status"] == "COMPLETE"


def test_begin_sets_replay_all_on_fallback(database):
    """``begin`` with no work rows and no legacy frontier flags a whole-tree replay."""
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/x','fp','INTERRUPTED')"
    )
    conn.commit()
    work = DirectoryWork(database, 1)
    assert work.begin(True, None) == [("", False)]
    assert work._replay_all is True
    # Every lease is now a replay, root and any rediscovered descendant alike.
    assert work.lease("") is True
    assert work.lease("dir_000") is True


def test_resume_stack_rejects_malformed_and_escaping_frontiers(config, database, tmp_path):
    """The persisted JSON frontier is untrusted: bad shapes and path escapes fall back safely."""
    root = tmp_path / "src"
    root.mkdir()
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,?,'fp','INTERRUPTED')",
        (str(root),),
    )
    conn.commit()
    scanner = DriveScanner(database, config)

    def resume_stack(frontier):
        conn.execute("UPDATE scan_runs SET frontier_json=? WHERE id=1", (frontier,))
        conn.commit()
        return scanner._resume_stack(root, 1)

    # Malformed shapes: not JSON, not a list, wrong-arity pairs, non-string paths.
    for bad in ["not json", "{}", "[]", "[1,2]", '[["a"]]', '[["a",false,1]]', "[[1,false]]"]:
        assert resume_stack(bad) is None, bad
    # Path escapes: absolute paths and parent traversal must never reconstruct a dir outside root.
    for escape in [[["/etc", False]], [["../evil", False]], [["a/../../x", False]]]:
        assert resume_stack(json.dumps(escape)) is None, escape
    # A well-formed, in-root frontier is accepted and reconstructs absolute directories.
    stack = resume_stack(json.dumps([["", False], ["sub", True]]))
    assert stack is not None
    assert [(rel, hidden) for _p, rel, hidden in stack] == [("", False), ("sub", True)]
    assert stack[0][0] == root
    assert stack[1][0] == root / "sub"
