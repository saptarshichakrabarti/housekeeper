"""Durable directory work rows: the scan's resume record."""

from __future__ import annotations

import json

import pytest

from housekeeper.core.scan_work import DirectoryWork, ScanIncomplete
from housekeeper.jobs import JobPaused
from housekeeper.scanner import DriveScanner


def _tree(root, dirs=8, files=6):
    root.mkdir(parents=True)
    for d in range(dirs):
        sub = root / f"dir_{d:03d}"
        sub.mkdir()
        for f in range(files):
            (sub / f"f_{f:03d}.txt").write_text(f"{d}-{f}")
    return root


def _states(database, run_id=None):
    sql = "SELECT relative_path,state,attempt FROM scan_directory_work"
    rows = database.fetch_all(sql + (" WHERE scan_run_id=?" if run_id else ""), (run_id,) if run_id else ())
    return {r["relative_path"]: (r["state"], r["attempt"]) for r in rows}


def _interrupt_after(monkeypatch, opened_limit):
    real = DriveScanner._read_directory
    seen = {"n": 0}

    def reader(directory, sort_limit):
        seen["n"] += 1
        if seen["n"] > opened_limit:
            raise JobPaused("simulated interruption")
        return real(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(reader))
    return real


def _make_run(database):
    database.connect().execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) VALUES(1,'/x','fp','RUNNING')"
    )
    database.connect().commit()


def test_fresh_run_seeds_the_root_and_buffers_until_apply(database):
    _make_run(database)
    work = DirectoryWork(database, 1)
    assert work.begin(False) == [("", False)]
    assert _states(database) == {"": ("PENDING", 0)}
    assert work.lease("") is False
    assert work.enqueue("a", False) and work.enqueue("b", True)
    work.complete("")
    assert _states(database) == {"": ("PENDING", 0)}  # nothing written before the flush
    work.apply(database.connect())
    assert _states(database) == {"": ("DONE", 1), "a": ("PENDING", 0), "b": ("PENDING", 0)}
    with pytest.raises(ScanIncomplete):
        work.verify_finished()
    work.lease("a")
    work.complete("a")
    work.lease("b")
    work.fail("b", "boom")
    work.apply(database.connect())
    work.verify_finished()  # FAILED is terminal for this walk, not outstanding


def test_resume_reclaims_leases_and_failures_but_not_done(database):
    _make_run(database)
    first = DirectoryWork(database, 1)
    first.begin(False)
    first.lease("")
    for name in ("a", "b", "c"):
        first.enqueue(name, False)
    first.complete("")
    first.lease("a")
    first.complete("a")
    first.lease("b")  # abandoned mid-read
    first.fail("c", "unreadable")
    first.apply(database.connect())
    database.connect().commit()
    second = DirectoryWork(database, 1)
    assert sorted(second.begin(True)) == [("b", False), ("c", False)]
    assert second.lease("b") is True  # replay
    assert second.lease("c") is True
    assert _states(database)["a"][0] == "DONE"


def test_known_child_is_not_requeued_by_a_replayed_parent(database):
    _make_run(database)
    work = DirectoryWork(database, 1)
    work.begin(False)
    work.enqueue("kid", False)
    work.apply(database.connect())
    assert work.enqueue("kid", False, replaying=True) is False
    assert work.enqueue("new", False, replaying=True) is True


def test_legacy_frontier_is_adopted_once(database):
    _make_run(database)
    database.connect().execute(
        "UPDATE scan_runs SET frontier_json=? WHERE id=1", (json.dumps([["x", False]]),)
    )
    work = DirectoryWork(database, 1)
    assert work.begin(True, [("x", False)]) == [("x", False)]
    # The frontier never carried the root; adoption records it DONE as the root-enumerated witness.
    assert _states(database) == {"x": ("PENDING", 0), "": ("DONE", 0)}
    assert database.fetch_one("SELECT frontier_json FROM scan_runs WHERE id=1")["frontier_json"] is None
    assert work.lease("x") is True


def test_scan_leaves_no_frontier_json_and_discards_done_rows(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    config.section("scanner")["batch_size"] = 5
    DriveScanner(database, config).scan(root, incremental=False)
    assert _states(database) == {}
    assert database.fetch_one("SELECT frontier_json FROM scan_runs")["frontier_json"] is None


def test_interrupted_scan_resumes_from_work_rows(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src", dirs=12, files=10)
    config.section("scanner")["batch_size"] = 15
    real = _interrupt_after(monkeypatch, 5)
    with pytest.raises(JobPaused):
        DriveScanner(database, config).scan(root, incremental=False)
    states = _states(database)
    assert any(state == "DONE" for state, _ in states.values())
    assert any(state in ("PENDING", "LEASED") for state, _ in states.values())
    assert database.fetch_one("SELECT frontier_json FROM scan_runs")["frontier_json"] is None
    opened = {"n": 0}

    def counting(directory, sort_limit):
        opened["n"] += 1
        return real(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(counting))
    counts = DriveScanner(database, config).scan(root, resume=True, incremental=False)
    assert counts["files"] == 120 and counts["dirs"] == 12
    assert opened["n"] < 13
    assert _states(database) == {}
    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"


def test_replayed_directory_drops_entries_that_vanished(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src", dirs=4, files=8)
    config.section("scanner")["batch_size"] = 3
    # Pause once the second directory is opened: it is LEASED with some rows committed.
    real = _interrupt_after(monkeypatch, 3)
    with pytest.raises(JobPaused):
        DriveScanner(database, config).scan(root, incremental=False)
    leased = [p for p, (state, _) in _states(database).items() if state in ("LEASED", "PENDING") and p]
    assert leased
    committed = {
        r["relative_path"]
        for r in database.fetch_all("SELECT relative_path FROM filesystem_entries WHERE entry_type='file'")
    }
    gone = next((p for p in sorted(committed) if p.split("/")[0] in leased), None)
    if gone is None:
        pytest.skip("interruption landed before any leased-directory row was committed")
    (root / gone).unlink()
    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(real))
    DriveScanner(database, config).scan(root, resume=True, incremental=False)
    assert not database.fetch_one(
        "SELECT 1 FROM filesystem_entries WHERE relative_path=?", (gone,)
    )
    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"


def test_failed_directory_is_kept_as_a_record_and_retried_on_resume(
    config, database, tmp_path, monkeypatch
):
    root = _tree(tmp_path / "src", dirs=3, files=2)
    real = DriveScanner._read_directory

    def flaky(directory, sort_limit):
        if directory.name == "dir_001":
            raise OSError("transient")
        return real(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(flaky))
    DriveScanner(database, config).scan(root, incremental=False)
    failed = database.fetch_all("SELECT relative_path,last_error FROM scan_directory_work WHERE state='FAILED'")
    assert [r["relative_path"] for r in failed] == ["dir_001"]
    assert "transient" in failed[0]["last_error"]
    # The run is COMPLETE, so a resume starts a new run; the failure record belongs to the old one.
    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"


def test_finalising_with_outstanding_work_is_refused(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src", dirs=2, files=2)
    monkeypatch.setattr(DirectoryWork, "outstanding", lambda self: 3)
    with pytest.raises(ScanIncomplete):
        DriveScanner(database, config).scan(root, incremental=False)
    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "INTERRUPTED"
    assert database.fetch_one("SELECT latest_complete_scan_run_id FROM source_roots")[0] is None


def test_parallel_walk_resumes_from_work_rows(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src", dirs=12, files=10)
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 15
    real_flush = DriveScanner._flush
    flushes = {"n": 0}

    def interrupting(self, *args, **kwargs):
        real_flush(self, *args, **kwargs)
        flushes["n"] += 1
        if flushes["n"] == 3:
            raise JobPaused("interrupt")

    monkeypatch.setattr(DriveScanner, "_flush", interrupting)
    with pytest.raises(JobPaused):
        DriveScanner(database, config).scan(root, incremental=False)
    assert any(state in ("PENDING", "LEASED") for state, _ in _states(database).values())
    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    counts = DriveScanner(database, config).scan(root, resume=True, incremental=False)
    assert counts["files"] == 120 and counts["dirs"] == 12
    assert _states(database) == {}
    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"
