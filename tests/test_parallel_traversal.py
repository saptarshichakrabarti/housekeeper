"""Opt-in parallel traversal: same inventory as the serial walk, just with the I/O overlapped.

Directory reads run on a small pool; every mutation stays on one thread. The tests hold the two
walks to the same result set (entry ids may differ, the inventory may not), the same per-entry stat
count, and clean cancellation — the hazards a concurrent walk introduces.
"""

from __future__ import annotations

from housekeeper.core import counters
from housekeeper.database import Database
from housekeeper.scanner import DriveScanner


def _tree(root, dirs: int, files_per_dir: int, depth: int = 1):
    root.mkdir(parents=True, exist_ok=True)
    for d in range(dirs):
        sub = root / f"dir_{d:03d}"
        sub.mkdir()
        for f in range(files_per_dir):
            (sub / f"f_{f:03d}.txt").write_text(f"{d}-{f}")
        if depth > 1:
            _tree(sub / "nested", dirs=2, files_per_dir=3, depth=depth - 1)
    return root


def _inventory(db):
    return {
        (row["relative_path"], row["entry_type"], row["size_bytes"])
        for row in db.fetch_all("SELECT relative_path,entry_type,size_bytes FROM filesystem_entries")
    }


def _scan_with_workers(root, workspace, workers):
    from housekeeper.config import load_config

    config = load_config(workspace_override=workspace)
    # Force the profile so traversal_workers is deterministic regardless of measured throughput.
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": workers}
    db = Database(config.database_path)
    db.initialize()
    try:
        DriveScanner(db, config).scan(root, incremental=False)
        return _inventory(db)
    finally:
        db.close()


def test_parallel_and_serial_produce_the_same_inventory(tmp_path):
    root = _tree(tmp_path / "src", dirs=10, files_per_dir=8, depth=2)
    serial = _scan_with_workers(root, tmp_path / "ws1", workers=1)
    parallel = _scan_with_workers(root, tmp_path / "ws4", workers=4)
    assert serial == parallel
    assert len(serial) > 0


def test_parallel_walk_stats_each_entry_once(tmp_path):
    """The 4-stats-per-entry regression must not sneak back in via the parallel path."""
    from housekeeper.config import load_config

    root = _tree(tmp_path / "src", dirs=6, files_per_dir=5)
    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    db = Database(config.database_path)
    db.initialize()
    try:
        with counters.recording() as counts:
            result = DriveScanner(db, config).scan(root, incremental=False)
    finally:
        db.close()
    non_dir_entries = result["files"] + result["symlinks"]
    # One stat per non-directory entry plus one per directory; never four.
    assert counts["stat_calls"] == result["files"] + result["symlinks"] + result["dirs"]
    assert non_dir_entries > 0


def test_parallel_scan_cancels_without_deadlock(tmp_path, monkeypatch):
    from housekeeper.config import load_config
    from housekeeper.jobs import JobCancelled

    root = _tree(tmp_path / "src", dirs=20, files_per_dir=10)
    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 10
    db = Database(config.database_path)
    db.initialize()

    # Cancel partway through by raising from check_cancelled after a few polls.
    import housekeeper.scanner as scanner_module

    real_check = scanner_module.check_cancelled
    polls = {"n": 0}

    def cancel_after_a_bit(database, job_id):
        polls["n"] += 1
        if polls["n"] > 3:
            raise JobCancelled("cancelled")
        return real_check(database, job_id)

    monkeypatch.setattr(scanner_module, "check_cancelled", cancel_after_a_bit)
    try:
        try:
            DriveScanner(db, config).scan(root, incremental=False)
        except JobCancelled:
            pass
        run = db.fetch_one("SELECT status FROM scan_runs ORDER BY id DESC LIMIT 1")
        assert run["status"] == "INTERRUPTED"  # settled cleanly, no hang
    finally:
        db.close()


def test_parallel_resume_of_a_directory_spanning_many_flushes(tmp_path, monkeypatch):
    """Regression: a directory larger than one batch must survive an interruption mid-directory.

    The parallel frontier is dynamic (pending + inflight + unflushed + staging), and a flush clears
    `unflushed`. Before the fix there was no `staging`, so a directory whose listing spanned two or
    more flushes was dropped from the persisted frontier after its first flush; an interruption
    partway through it lost its un-flushed tail — yet the resumed run was marked COMPLETE. The bug
    only bites when *other* directories keep the frontier non-empty (an empty frontier stores NULL
    and forces a safe full re-walk), so this makes the siblings slow to return: the big directory is
    staged, and interrupted mid-flush, while the siblings are still in flight and on the queue.
    """
    import time

    from housekeeper.config import load_config
    from housekeeper.jobs import JobPaused

    root = tmp_path / "src"
    (root / "big").mkdir(parents=True)
    for i in range(60):
        (root / "big" / f"f{i:03d}.txt").write_text(f"payload {i}\n")
    for s in range(10):
        (root / f"sib{s}").mkdir()
        (root / f"sib{s}" / "only.txt").write_text(f"sibling {s}\n")

    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 8
    db = Database(config.database_path)
    db.initialize()

    # Siblings return slowly, so `big` (instant) is staged first — its flushes fire while the
    # siblings are still in flight and queued, keeping the frontier non-empty but bug-triggering.
    real_scan = DriveScanner._scan_directory_for_worker

    def slow_siblings(self, dir_tuple, r, en, ep):
        if dir_tuple[1].startswith("sib"):
            time.sleep(0.3)
        return real_scan(self, dir_tuple, r, en, ep)

    monkeypatch.setattr(DriveScanner, "_scan_directory_for_worker", slow_siblings)

    real_flush = DriveScanner._flush
    flushes = {"n": 0}

    def interrupting_flush(self, batch, run_id, counts, processed, job_id, current, frontier=None):
        real_flush(self, batch, run_id, counts, processed, job_id, current, frontier)
        flushes["n"] += 1
        if flushes["n"] == 3:  # root's flush, then two of big's — well inside the big directory
            raise JobPaused("interrupt mid-directory")

    monkeypatch.setattr(DriveScanner, "_flush", interrupting_flush)
    try:
        DriveScanner(db, config).scan(root, incremental=False)
    except JobPaused:
        pass
    partial = db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name LIKE 'f%'")["n"]
    assert partial < 60, "the interruption should have landed before the big directory finished"

    monkeypatch.setattr(DriveScanner, "_scan_directory_for_worker", real_scan)
    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    DriveScanner(db, config).scan(root, resume=True, incremental=False)
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name LIKE 'f%'")["n"] == 60
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name='only.txt'")["n"] == 10
    assert db.fetch_one("SELECT status FROM scan_runs ORDER BY id DESC LIMIT 1")["status"] == "COMPLETE"
    db.close()


def test_parallel_resume_matches_a_clean_scan(tmp_path, monkeypatch):
    from housekeeper.config import load_config
    from housekeeper.jobs import JobPaused

    root = _tree(tmp_path / "src", dirs=10, files_per_dir=6)
    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 12
    db = Database(config.database_path)
    db.initialize()

    real = DriveScanner._read_directory
    seen = {"n": 0}

    def interrupt(directory, sort_limit):
        seen["n"] += 1
        if seen["n"] > 4:
            raise JobPaused("stop")
        return real(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(interrupt))
    try:
        DriveScanner(db, config).scan(root, incremental=False)
    except JobPaused:
        pass
    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(real))
    DriveScanner(db, config).scan(root, resume=True, incremental=False)
    resumed = _inventory(db)
    db.close()

    clean = _scan_with_workers(root, tmp_path / "ws_clean", workers=4)
    assert resumed == clean


def _chunk_config(tmp_path, workers=4, batch=7):
    from housekeeper.config import load_config

    config = load_config(workspace_override=tmp_path / "ws")
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": workers}
    config.section("scanner")["batch_size"] = batch
    return config


def test_chunked_walk_matches_serial_with_tiny_chunks(tmp_path, monkeypatch):
    """A one-entry chunk bound exercises every chunk boundary; the inventory must not change."""
    import housekeeper.scanner as scanner_module

    root = _tree(tmp_path / "src", dirs=8, files_per_dir=9, depth=2)
    serial = _scan_with_workers(root, tmp_path / "ws1", workers=1)
    monkeypatch.setattr(scanner_module, "SCAN_CHUNK_ENTRIES", 1)
    assert _scan_with_workers(root, tmp_path / "ws4", workers=4) == serial


def test_giant_flat_directory_is_staged_in_bounded_chunks(tmp_path, monkeypatch):
    """No chunk larger than the bound reaches the coordinator, and the first rows commit mid-read."""
    import housekeeper.scanner as scanner_module

    root = tmp_path / "src"
    (root / "flat").mkdir(parents=True)
    for i in range(300):
        (root / "flat" / f"f{i:04d}.txt").write_text("x")
    monkeypatch.setattr(scanner_module, "SCAN_CHUNK_ENTRIES", 16)
    sizes: list[int] = []
    real = DriveScanner._scan_directory_for_worker

    def recording(self, *args):
        for item in real(self, *args):
            if item[0] == "chunk":
                sizes.append(len(item[1]))
            yield item

    monkeypatch.setattr(DriveScanner, "_scan_directory_for_worker", recording)
    inventory = _scan_with_workers(root, tmp_path / "ws", workers=3)
    assert sum(1 for p, t, _ in inventory if t == "file") == 300
    assert max(sizes) <= 16
    assert sum(1 for n in sizes if n == 16) >= 300 // 16


def test_chunked_walk_resumes_from_the_middle_of_a_directory(tmp_path, monkeypatch):
    import housekeeper.scanner as scanner_module
    from housekeeper.jobs import JobPaused

    root = tmp_path / "src"
    (root / "big").mkdir(parents=True)
    for i in range(80):
        (root / "big" / f"f{i:03d}.txt").write_text(f"payload {i}")
    for s in range(4):
        (root / f"sib{s}").mkdir()
        (root / f"sib{s}" / "only.txt").write_text(f"sibling {s}")
    monkeypatch.setattr(scanner_module, "SCAN_CHUNK_ENTRIES", 5)
    config = _chunk_config(tmp_path)
    db = Database(config.database_path)
    db.initialize()
    real_flush = DriveScanner._flush
    flushes = {"n": 0}

    def interrupting(self, batch, run_id, counts, processed, job_id, current, frontier=None):
        real_flush(self, batch, run_id, counts, processed, job_id, current, frontier)
        flushes["n"] += 1
        if flushes["n"] == 4:
            raise JobPaused("interrupt")

    monkeypatch.setattr(DriveScanner, "_flush", interrupting)
    try:
        DriveScanner(db, config).scan(root, incremental=False)
    except JobPaused:
        pass
    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    DriveScanner(db, config).scan(root, resume=True, incremental=False)
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name LIKE 'f%'")["n"] == 80
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name='only.txt'")["n"] == 4
    assert db.fetch_one("SELECT status FROM scan_runs ORDER BY id DESC LIMIT 1")["status"] == "COMPLETE"
    db.close()


def test_pause_with_blocked_readers_does_not_hang(tmp_path, monkeypatch):
    """Readers parked on a full hand-off queue must be released when the coordinator stops."""
    import threading

    import housekeeper.scanner as scanner_module
    from housekeeper.jobs import JobPaused

    root = _tree(tmp_path / "src", dirs=6, files_per_dir=60)
    monkeypatch.setattr(scanner_module, "SCAN_CHUNK_ENTRIES", 2)
    config = _chunk_config(tmp_path, workers=4, batch=3)
    db = Database(config.database_path)
    db.initialize()
    real_flush = DriveScanner._flush
    seen = {"n": 0}

    def interrupting(self, *args, **kwargs):
        real_flush(self, *args, **kwargs)
        seen["n"] += 1
        if seen["n"] == 2:
            raise JobPaused("stop")

    monkeypatch.setattr(DriveScanner, "_flush", interrupting)
    outcome: list[BaseException] = []

    def run():
        try:
            DriveScanner(db, config).scan(root, incremental=False)
        except BaseException as exc:  # noqa: BLE001
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(20)
    assert not thread.is_alive(), "scan hung with readers blocked on the hand-off queue"
    assert outcome and isinstance(outcome[0], JobPaused)
    db.close()


def test_truncated_directory_pauses_and_is_not_marked_staged(tmp_path, monkeypatch):
    """A reader that stops at the error limit must park the scan, never leave a half-read directory
    looking complete, even when healthy directories interleave and reset the shared error count."""
    import housekeeper.scanner as scanner_module
    from housekeeper.jobs import JobPaused

    root = tmp_path / "src"
    (root / "bad").mkdir(parents=True)
    for i in range(30):
        (root / "bad" / f"f{i:03d}.txt").write_text("x")
    for s in range(6):
        (root / f"ok{s}").mkdir()
        for i in range(10):
            (root / f"ok{s}" / f"g{i}.txt").write_text("y")
    monkeypatch.setattr(scanner_module, "SCAN_CHUNK_ENTRIES", 2)
    config = _chunk_config(tmp_path, workers=4, batch=100)
    config.section("scanner")["pause_after_consecutive_errors"] = 5
    db = Database(config.database_path)
    db.initialize()
    real_inspect = DriveScanner.inspect_entry

    def failing(self, path, scan_root, *args, **kwargs):
        record = real_inspect(self, path, scan_root, *args, **kwargs)
        if record.entry_type == "file" and path.parent.name == "bad":
            object.__setattr__(record, "read_error", "offline")
        return record

    monkeypatch.setattr(DriveScanner, "inspect_entry", failing)
    try:
        DriveScanner(db, config).scan(root, incremental=False)
        raise AssertionError("scan should have paused")
    except JobPaused:
        pass
    monkeypatch.setattr(DriveScanner, "inspect_entry", real_inspect)
    DriveScanner(db, config).scan(root, resume=True, incremental=False)
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name LIKE 'f%'")["n"] == 30
    assert db.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE name LIKE 'g%'")["n"] == 60
    db.close()


def test_unreadable_directory_that_trips_the_breaker_stays_in_the_frontier(tmp_path, monkeypatch):
    from housekeeper.jobs import JobPaused

    root = tmp_path / "src"
    (root / "locked").mkdir(parents=True)
    (root / "locked" / "inside.txt").write_text("x")
    (root / "locked" / "deeper").mkdir()
    (root / "locked" / "deeper" / "more.txt").write_text("y")
    (root / "other").mkdir()
    (root / "other" / "o.txt").write_text("z")
    config = _chunk_config(tmp_path, workers=2, batch=100)
    config.section("scanner")["pause_after_consecutive_errors"] = 1
    db = Database(config.database_path)
    db.initialize()
    real = DriveScanner._read_directory

    def flaky(directory, sort_limit):
        if directory.name == "locked":
            raise OSError("transient")
        return real(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(flaky))
    try:
        DriveScanner(db, config).scan(root, incremental=False)
        raise AssertionError("scan should have paused")
    except JobPaused:
        pass
    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(real))
    DriveScanner(db, config).scan(root, resume=True, incremental=False)
    names = {r["name"] for r in db.fetch_all("SELECT name FROM filesystem_entries")}
    assert {"inside.txt", "more.txt", "o.txt"} <= names
    db.close()


def test_reader_reports_truncation_at_the_error_limit(tmp_path, monkeypatch):
    root = tmp_path / "src"
    root.mkdir()
    for i in range(20):
        (root / f"f{i:03d}.txt").write_text("x")
    config = _chunk_config(tmp_path)
    config.section("scanner")["pause_after_consecutive_errors"] = 5
    db = Database(config.database_path)
    db.initialize()
    real_inspect = DriveScanner.inspect_entry

    def failing(self, path, scan_root, *args, **kwargs):
        record = real_inspect(self, path, scan_root, *args, **kwargs)
        object.__setattr__(record, "read_error", "offline")
        return record

    monkeypatch.setattr(DriveScanner, "inspect_entry", failing)
    items = list(
        DriveScanner(db, config)._scan_directory_for_worker(
            (root, "", False), root, frozenset(), frozenset()
        )
    )
    kind, _overflow, error, truncated = items[-1]
    assert (kind, error, truncated) == ("end", None, True)
    assert sum(len(i[1]) for i in items[:-1]) == 5
    db.close()
