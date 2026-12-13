"""PR 2: set-based identity writes must leave exactly the evidence the per-path writer left."""

from __future__ import annotations

import os
import threading

import pytest

import housekeeper.core.identity as identity_module
from housekeeper.config import load_config
from housekeeper.core import counters
from housekeeper.core.identity import ensure_content_identity
from housekeeper.core.identity_writer import IdentityBatch
from housekeeper.core.worker_pool import bounded_map
from housekeeper.database import Database
from housekeeper.jobs import JobPaused, create_job, request_pause, update_job
from housekeeper.scanner import DriveScanner


def _unlinked(database):
    return database.reader().fetch_all(
        """SELECT e.id,e.scan_run_id,e.absolute_path,e.size_bytes,e.device_id,e.inode_or_file_id,e.nlink
           FROM filesystem_entries e LEFT JOIN entry_content_links l ON l.entry_id=e.id
           WHERE e.entry_type='file' AND l.entry_id IS NULL
           ORDER BY e.device_id,e.inode_or_file_id,e.id"""
    )


def _evidence(database):
    return [
        tuple(r)
        for r in database.fetch_all(
            """SELECT e.relative_path,c.hash_algorithm,c.full_hash,c.size_bytes,l.link_status,
                      l.size_verified,l.hash_verified,l.entry_stat_fingerprint,
                      s.quick_hash,s.full_hash,s.hash_algorithm,s.hash_status,s.hash_error
               FROM filesystem_entries e
               LEFT JOIN entry_content_links l ON l.entry_id=e.id
               LEFT JOIN content_objects c ON c.id=l.content_object_id
               LEFT JOIN file_signatures s ON s.entry_id=e.id
               WHERE e.entry_type='file' ORDER BY e.relative_path"""
        )
    ]


def _workspace(tmp_path, name, algorithm=None):
    config = load_config(workspace_override=tmp_path / name)
    if algorithm:
        config.section("hashing")["algorithm"] = algorithm
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _tree(root, names_to_bodies, links=()):
    root.mkdir(parents=True)
    for name, body in names_to_bodies.items():
        (root / name).write_bytes(body)
    for target, link in links:
        os.link(root / target, root / link)


BODIES = {f"f{i:03d}.bin": f"body {i // 2}".encode() * (1 + i % 5) for i in range(60)}  # pairs
BODIES["empty-a"], BODIES["empty-b"] = b"", b""


@pytest.mark.parametrize("algorithm", ["blake3", "sha256"])
def test_batch_leaves_the_same_evidence_as_the_reference_writer(tmp_path, algorithm):
    results = {}
    for writer in ("reference", "batch"):
        config, database = _workspace(tmp_path, f"ws-{writer}", algorithm)
        _tree(tmp_path / f"src-{writer}", BODIES, links=[("f000.bin", "link-of-f000"), ("f000.bin", "link2")])
        scanner = DriveScanner(database, config)
        scanner.scan(tmp_path / f"src-{writer}", incremental=False)
        counts = ensure_content_identity(
            database, config, _unlinked(database), writer=writer, record_errors=True, workers=3
        )
        results[writer] = (counts, _evidence(database))
        database.close()
    # The source roots differ only in the directory name, which is not part of relative_path.
    assert results["reference"][0] == results["batch"][0]
    assert results["reference"][1] == results["batch"][1]
    assert any(row[1] == algorithm for row in results["batch"][1] if row[1])


def test_zero_per_path_content_id_selects(config, database, tmp_path):
    _tree(tmp_path / "src", BODIES)
    DriveScanner(database, config).scan(tmp_path / "src", incremental=False)
    with counters.recording({"content_id_selects": "FROM content_objects WHERE hash_algorithm"}) as c:
        ensure_content_identity(database, config, _unlinked(database), writer="batch")
    assert c["content_id_selects"] == 0
    # Statements are per batch (a handful), not per path (4 x 62).
    assert c["sql_statements"] < 62


def _staged_batch(database):
    batch = IdentityBatch(database, "blake3")
    conn = database.connect()
    run = database.create_scan_run("/s", "fp", "t")
    ids = []
    for i in range(4):
        ids.append(
            conn.execute(
                "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,"
                "suffix,entry_type,size_bytes,scan_status) VALUES(?,?,?,?,?,?,?,?,?) RETURNING id",
                (run, "/s", f"/s/{i}", str(i), str(i), "", "file", 3, "OK"),
            ).fetchone()[0]
        )
    conn.commit()
    return batch, ids, run


def test_failure_between_links_and_signatures_rolls_back_and_replays(database):
    batch, ids, run = _staged_batch(database)
    for n, entry_id in enumerate(ids):
        batch.add_success(entry_id, run, 3, f"{n // 2:064x}", "q")  # two content objects, two paths each
    batch.fault_hook = lambda step: (_ for _ in ()).throw(RuntimeError("boom")) if step == "links" else None
    with pytest.raises(RuntimeError, match="boom"):
        batch.flush()
    # Nothing leaked: no content objects, links or signatures, and the rows are still pending.
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 0
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"] == 0
    assert database.fetch_one("SELECT COUNT(*) n FROM file_signatures")["n"] == 0
    assert len(batch) == 4
    batch.fault_hook = None
    assert batch.flush() == 4
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 2
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"] == 4
    assert database.fetch_one("SELECT COUNT(*) n FROM file_signatures")["n"] == 4
    assert batch.flush() == 0  # nothing left to replay


def test_a_relinked_alias_moves_to_its_new_content_and_keeps_one_row(database):
    batch, ids, run = _staged_batch(database)
    batch.add_success(ids[0], run, 3, "a" * 64, "q1")
    batch.flush()
    first = database.fetch_one("SELECT content_object_id c FROM entry_content_links WHERE entry_id=?", (ids[0],))["c"]
    batch.add_success(ids[0], run, 3, "b" * 64, "q2")
    batch.flush()
    rows = database.fetch_all("SELECT content_object_id c FROM entry_content_links WHERE entry_id=?", (ids[0],))
    assert len(rows) == 1 and rows[0]["c"] != first
    # The old content object survives: it is a referenced parent and is never replaced or deleted.
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 2


def test_errors_never_create_verified_links_and_a_duplicate_entry_keeps_the_last_result(database):
    batch, ids, run = _staged_batch(database)
    batch.add_error(ids[0], None, "permission denied")
    batch.add_success(ids[1], run, 3, "c" * 64, "q")
    batch.add_success(ids[1], run, 3, "d" * 64, "q")  # same entry staged twice: last wins
    batch.flush()
    assert database.fetch_one("SELECT hash_status,hash_error FROM file_signatures WHERE entry_id=?", (ids[0],))[
        "hash_error"
    ] == "permission denied"
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links WHERE entry_id=?", (ids[0],))["n"] == 0
    assert database.fetch_one(
        "SELECT c.full_hash h FROM entry_content_links l JOIN content_objects c ON c.id=l.content_object_id "
        "WHERE l.entry_id=?",
        (ids[1],),
    )["h"] == "d" * 64


def test_budget_flushes_on_rows_bytes_and_time(database):
    now = [0.0]
    batch = IdentityBatch(database, "blake3", max_rows=3, max_bytes=10_000, max_seconds=1.0, clock=lambda: now[0])
    assert not batch.due()
    batch.add_error(1, None, None)
    batch.add_error(2, None, None)
    assert not batch.due()
    batch.add_error(3, None, None)
    assert batch.due()  # rows
    small = IdentityBatch(database, "blake3", max_rows=10**6, max_bytes=250, max_seconds=60, clock=lambda: now[0])
    small.add_error(1, None, "x" * 200)
    assert small.due()  # bytes, error text counted
    slow = IdentityBatch(database, "blake3", max_rows=10**6, max_bytes=10**9, max_seconds=0.25, clock=lambda: now[0])
    slow.add_error(1, None, None)
    now[0] = 0.3
    assert slow.due()  # time


def test_rows_per_statement_stays_below_the_variable_limit(database):
    batch, ids, run = _staged_batch(database)
    for entry_id in ids:
        batch.add_success(entry_id, run, 3, f"{entry_id:064x}", "q")
    batch.flush()
    import sqlite3

    limit = database.connect().getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    assert 9 * batch.rows_per_statement <= limit


def test_hardlink_run_longer_than_the_cap_rereads_once_per_cap_and_stays_correct(
    config, database, tmp_path, monkeypatch
):
    monkeypatch.setattr(identity_module, "FOLLOWER_RUN_CAP", 3)
    _tree(tmp_path / "src", {"orig": b"shared body" * 10}, links=[("orig", f"l{i}") for i in range(8)])
    DriveScanner(database, config).scan(tmp_path / "src", incremental=False)
    result = ensure_content_identity(database, config, _unlinked(database), writer="batch")
    assert result["hashed"] + result["reused"] == 9
    assert result["hashed"] == 3  # 9 names, one representative per 1 + cap names
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 1
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"] == 9


def test_pause_publishes_the_pending_batch_before_stopping(config, database, tmp_path):
    _tree(tmp_path / "src", {f"p{i}.bin": f"unique {i}".encode() for i in range(40)})
    DriveScanner(database, config).scan(tmp_path / "src", incremental=False)
    job_id = create_job(database, "TEST")
    update_job(database, job_id, "RUNNING")
    seen = {"n": 0}
    original = identity_module.check_cancelled

    def pause_after_ten(db, job):
        seen["n"] += 1
        if seen["n"] == 11:
            request_pause(db, job)
            from housekeeper import jobs

            jobs._last_poll.clear()
        return original(db, job)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(identity_module, "check_cancelled", pause_after_ten)
    try:
        with pytest.raises(JobPaused):
            ensure_content_identity(database, config, _unlinked(database), job_id, writer="batch", workers=1)
    finally:
        monkey.undo()
    linked = database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"]
    signed = database.fetch_one("SELECT COUNT(*) n FROM file_signatures")["n"]
    assert 0 < linked < 40 and linked == signed  # verified work is durable, a restart resumes the rest
    resumed = ensure_content_identity(database, config, _unlinked(database), writer="batch")
    assert resumed["hashed"] == 40 - linked


def test_bounded_map_yields_everything_and_propagates_errors():
    assert sorted(bounded_map(lambda x: x * 2, range(100), workers=4, queue_size=7)) == [x * 2 for x in range(100)]
    with pytest.raises(ZeroDivisionError):
        list(bounded_map(lambda x: 1 // x, range(5), workers=2, queue_size=3))


def test_bounded_map_closing_early_does_not_run_unstarted_work():
    started = []
    release = threading.Event()

    def work(x):
        started.append(x)
        release.wait(1)
        return x

    stream = bounded_map(work, range(500), workers=1, queue_size=100)
    release.set()
    next(stream)
    stream.close()
    assert len(started) < 500
