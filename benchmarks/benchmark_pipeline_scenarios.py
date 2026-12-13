"""PR 1 measurement scenarios the single-shape pipeline benchmark deliberately left out.

``benchmark_pipeline.py`` times one fixture shape through scan -> identity -> group publication ->
report. The measurements here are the *situational* ones its ``not_measured`` note used to only
promise: latency to the first verified group, dashboard read-path percentiles, the latency and
durability of a pause, the workspace's on-disk high-water mark, sampling checked against a forced
full-hash oracle, two independent sources, a 1%-edit incremental rescan, a directory rename, a
permission-denied subtree, a preserved-mtime in-place rewrite, and an opt-in content-analysis
(metadata) pass. Each is a function returning a plain JSON-able dict; the CLI runs a selection and
prints one document.

Safety and scope, identical in spirit to ``benchmark_pipeline.py``:

* Every fixture is generated, never a user tree, and nothing is ever written to a source.
* A directory this tool creates with ``tempfile.mkdtemp`` is removed at exit; a ``--scratch`` the
  caller supplies is created fresh, left in place, and never cleaned recursively.
* Defaults are small and run on local temp. tmpfs/warm-cache numbers are not device numbers, and
  single-machine timings are not a cross-machine gate — treat the timing fields as observations,
  not thresholds. The deterministic fields (counts, statuses, parity) are what a test should pin.

Not covered here, and still honestly unmeasured: HDD/NAS device trials and 100k/1M-object opt-in
runs need real hardware and a deliberate large fixture, so they are out of scope for a cheap default
and are generated explicitly elsewhere, never faked.

    PYTHONPATH=src python benchmarks/benchmark_pipeline_scenarios.py --scenario all
    PYTHONPATH=src python benchmarks/benchmark_pipeline_scenarios.py --scenario dashboard_p95 --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Import the sibling pipeline benchmark for its fixture generator and samplers regardless of how
# this module itself was imported (as a script its directory is on sys.path[0]; under a test loader
# it may not be). Keeping one fixture generator means both benchmarks measure the same corpus.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import benchmark_pipeline as bp

from housekeeper.analysers.exact_duplicates import (
    _ensure_candidate_links,
    _group_verified,
    find_duplicates,
    run_exact_duplicate_analysis,
)
from housekeeper.analysers.registry import run_content_analysis
from housekeeper.analysers.scope import AnalyserScope, current_inventory_runs
from housekeeper.config import AppConfig, load_config
from housekeeper.database import Database
from housekeeper.jobs import JobPaused, create_job, request_pause
from housekeeper.reports.contexts import (
    build_duplicates_context,
    build_inventory_context,
    build_summary_context,
)
from housekeeper.scanner import DriveScanner

# --------------------------------------------------------------------------- helpers


def _prepare(workdir: Path, name: str) -> tuple[AppConfig, Database]:
    """A fresh workspace and initialised database under ``workdir/name``.

    Traversal is pinned to one worker so entry ids — and therefore every count a test checks — are
    reproducible, exactly as the correctness contracts in ``tests/test_pr_contracts.py`` do.
    """
    config = load_config(workspace_override=workdir / name)
    config.section("performance")["overrides"] = {"traversal_workers": 1}
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    """p50/p95/p99/max over a list of millisecond latencies (linear interpolation)."""
    ordered = sorted(samples_ms)
    if not ordered:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "n": 0}

    def at(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        value = ordered[low] + (ordered[high] - ordered[low]) * (position - low)
        return round(value, 4)

    return {
        "p50": at(0.5),
        "p95": at(0.95),
        "p99": at(0.99),
        "max": round(ordered[-1], 4),
        "n": len(ordered),
    }


def _group_signature(database: Database) -> list[tuple[str, int, tuple[str, ...]]]:
    """ID-independent exact-group evidence from verified content links, sorted.

    Derived from links rather than published ``exact_duplicate_groups`` so it is identical whether a
    run published groups (``run_exact_duplicate_analysis``) or only verified links
    (``find_duplicates``). A file a sampling pass proved unique has no link and so cannot appear,
    which is exactly why the signature of a sampled run must equal the forced-hash oracle's.
    """
    rows = database.fetch_all(
        """SELECT co.full_hash AS h, co.size_bytes AS s, e.relative_path AS p
           FROM entry_content_links l
           JOIN content_objects co ON co.id=l.content_object_id
           JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1
             AND e.entry_type='file'
             AND l.content_object_id IN (
               SELECT content_object_id FROM entry_content_links
               WHERE link_status='VERIFIED' AND hash_verified=1 AND size_verified=1
               GROUP BY content_object_id HAVING COUNT(*)>1)"""
    )
    groups: dict[tuple[str, int], list[str]] = {}
    for row in rows:
        groups.setdefault((row["h"], int(row["s"])), []).append(row["p"])
    return sorted((h, s, tuple(sorted(paths))) for (h, s), paths in groups.items())


class _FirstGroupWatcher(threading.Thread):
    """Polls a read-only connection for the first published exact-duplicate group.

    Records the elapsed time (relative to ``t0``) at which ``exact_duplicate_groups`` first becomes
    non-empty. A WAL reader sees the publisher's rows only once its single transaction commits, so
    this measures user-visible latency to the first group, not an internal partial state.
    """

    def __init__(self, db_path: Path, t0: float, interval: float = 0.002) -> None:
        super().__init__(daemon=True)
        self._uri = f"file:{Path(db_path).resolve()}?mode=ro"
        self._t0 = t0
        self._interval = interval
        self._stop_event = threading.Event()
        self.first: float | None = None

    def _sample(self, conn: sqlite3.Connection) -> bool:
        # An indexed existence probe, not an aggregate COUNT(*): the reader only needs to know that at
        # least one *verified* group has been published. A group row exists in
        # ``exact_duplicate_groups`` only once ``_group_verified`` has confirmed its members, so the
        # first such row marks the earliest moment a reader could see a verified group.
        try:
            row = conn.execute("SELECT 1 FROM exact_duplicate_groups LIMIT 1").fetchone()
        except sqlite3.Error:
            return False
        if row is not None and self.first is None:
            self.first = time.perf_counter() - self._t0
            return True
        return False

    def run(self) -> None:
        try:
            conn = sqlite3.connect(self._uri, uri=True, check_same_thread=False)
        except sqlite3.Error:
            return
        try:
            while not self._stop_event.is_set():
                if self._sample(conn):
                    return
                self._stop_event.wait(self._interval)
            self._sample(conn)  # one last read after the publisher has committed
        finally:
            conn.close()

    def finish(self) -> float | None:
        self._stop_event.set()
        self.join()
        return self.first


class _WorkspaceHighWater(threading.Thread):
    """Samples the total bytes of every file under a directory tree; reports the maxima.

    This is the workspace footprint during a run — the inventory database, its WAL, the content
    store, thumbnails and reports — not merely the database. It does not see SQLite scratch files
    that land in ``$TMPDIR`` rather than the workspace, so it is a lower bound on true temp usage;
    the figure it does report is a real, reproducible on-disk high-water mark.
    """

    def __init__(self, root: Path, interval: float = 0.025) -> None:
        super().__init__(daemon=True)
        self._root = Path(root)
        self._interval = interval
        self._stop_event = threading.Event()
        self.total_bytes = 0
        self.largest_file_bytes = 0

    def _sample(self) -> None:
        total = 0
        largest = 0
        for path in self._root.rglob("*"):
            try:
                if path.is_file():
                    size = path.stat().st_size
                    total += size
                    largest = max(largest, size)
            except OSError:
                continue
        self.total_bytes = max(self.total_bytes, total)
        self.largest_file_bytes = max(self.largest_file_bytes, largest)

    def run(self) -> None:
        while not self._stop_event.is_set():
            self._sample()
            self._stop_event.wait(self._interval)

    def finish(self) -> None:
        self._stop_event.set()
        self.join()
        self._sample()  # final settled footprint


def _write_distinct_same_size(path: Path, token: int, size: int) -> None:
    """A file of exactly ``size`` bytes whose content is distinct per ``token``.

    Same size keeps every file in one size cohort (so each is a genuine hashing candidate), while
    distinct bytes mean no accidental grouping — the shape the edit/rescan measurements rely on.
    """
    body = bytearray(size)
    marker = str(token).encode()
    body[: len(marker)] = marker
    body[-1] = token % 251
    path.write_bytes(bytes(body))


# --------------------------------------------------------------------------- scenarios


def time_to_first_verified_group(workdir: Path, *, files: int = 200, file_bytes: int = 1024, seed: int = 1) -> dict[str, Any]:
    """Latency from pipeline start to the first exact-duplicate group becoming queryable."""
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    created = bp.generate_fixture("paired", fixture, files, seed, file_bytes)
    scanner = DriveScanner(database, config)
    started = time.perf_counter()
    scanner.scan(fixture, incremental=False)
    run_id = scanner.last_run_id
    assert run_id is not None
    scope = AnalyserScope.for_run(run_id)
    scan_done = time.perf_counter() - started
    _ensure_candidate_links(database, config, scope)
    identity_done = time.perf_counter() - started
    watcher = _FirstGroupWatcher(config.database_path, started)
    watcher.start()
    _group_verified(database, scope, None)
    publication_done = time.perf_counter() - started
    observed = watcher.finish()
    groups = database.fetch_one("SELECT COUNT(*) AS n FROM exact_duplicate_groups")["n"]
    # The latency only means something if a verified group was actually published: a run that found
    # no duplicates has nothing to time. The paired fixture guarantees one group per pair, so an
    # empty result means the publication path regressed, not that the corpus was legitimately unique.
    assert int(groups) > 0, "no verified exact-duplicate group was published"
    database.close()
    return {
        "files": created,
        "duplicate_groups": int(groups),
        # The watcher's observation when available, else the publisher's commit time — the earliest
        # a reader could possibly have seen a group. Never a placeholder.
        "time_to_first_verified_group_seconds": round(observed if observed is not None else publication_done, 4),
        "measured_by_reader": observed is not None,
        "phase_elapsed_seconds": {
            "scan": round(scan_done, 4),
            "identity": round(identity_done, 4),
            "group_publication": round(publication_done, 4),
        },
    }


def dashboard_p95(workdir: Path, *, files: int = 400, file_bytes: int = 1024, seed: int = 1, iterations: int = 200) -> dict[str, Any]:
    """Read-path percentiles for the queries behind the dashboard's main pages.

    The data plane only: the context builders the dashboard renders, plus a keyset entry page. No
    HTTP server or template rendering, so this stays free of the GUI and measures query latency.
    """
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    created = bp.generate_fixture("paired", fixture, files, seed, file_bytes)
    scanner = DriveScanner(database, config)
    scanner.scan(fixture, incremental=False)
    run_exact_duplicate_analysis(database, config)

    page_sql = (
        "SELECT e.id,e.relative_path,e.size_bytes FROM filesystem_entries e "
        "WHERE e.entry_type='file' AND e.id>? ORDER BY e.id LIMIT ?"
    )

    def overview() -> None:
        build_summary_context(database, config)

    def inventory() -> None:
        build_inventory_context(database, config)

    def duplicates() -> None:
        build_duplicates_context(database, config, members=True)

    def entries_page() -> None:
        with database.read_connection() as conn:
            conn.execute(page_sql, (0, 100)).fetchall()

    queries: dict[str, Callable[[], None]] = {
        "overview": overview,
        "inventory": inventory,
        "duplicates": duplicates,
        "entries_keyset_page": entries_page,
    }
    results: dict[str, Any] = {}
    for name, fn in queries.items():
        fn()  # warm: the ranking builder writes on its first call; percentiles time the read path
        samples = []
        for _ in range(iterations):
            start = time.perf_counter()
            fn()
            samples.append((time.perf_counter() - start) * 1000)
        results[name] = _percentiles(samples)
    database.close()
    return {"files": created, "iterations": iterations, "milliseconds": results}


def pause_to_durable_stop(workdir: Path, *, files: int = 400, file_bytes: int = 512, seed: int = 1) -> dict[str, Any]:
    """A pause during a rescan settles durably and leaves the current inventory untouched.

    A full scan establishes the current inventory. A pause is then requested before an incremental
    rescan, which honours it at its first cooperative checkpoint. The measurement pins durability:
    the rescan run is INTERRUPTED and resumable, its job is PAUSED, and the earlier COMPLETE run is
    still the current inventory — a pause never half-commits a new snapshot. The latency is the
    settle time for an already-pending request and is reported, not asserted.
    """
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    created = bp.generate_fixture("paired", fixture, files, seed, file_bytes)
    DriveScanner(database, config).scan(fixture, incremental=False)
    baseline_runs = current_inventory_runs(database)
    baseline_entries = database.fetch_one(
        "SELECT COUNT(*) AS n FROM current_entries WHERE entry_type='file'"
    )["n"]

    # Arm the pause on a fresh job via the durable control channel, then run the rescan under it.
    # scan() flips the row to RUNNING, but the pending-control file still says PAUSING, so the first
    # checkpoint pauses — no thread or sleep, so the measurement is deterministic.
    job_id = create_job(database, "SCAN", {"source_root": str(fixture)})
    request_pause(database, job_id)
    requested_at = time.perf_counter()
    paused = False
    try:
        DriveScanner(database, config).scan(fixture, incremental=True, job_id=job_id)
    except JobPaused:
        paused = True
    latency = time.perf_counter() - requested_at

    rescan_run = database.fetch_one("SELECT id,status FROM scan_runs ORDER BY id DESC LIMIT 1")
    job_status = database.fetch_one("SELECT status FROM jobs WHERE id=?", (job_id,))["status"]
    after_runs = current_inventory_runs(database)
    after_entries = database.fetch_one(
        "SELECT COUNT(*) AS n FROM current_entries WHERE entry_type='file'"
    )["n"]
    rescan_resumable = database.fetch_one(
        "SELECT COUNT(*) AS n FROM scan_directory_work WHERE scan_run_id=? AND state IN ('PENDING','LEASED','FAILED')",
        (int(rescan_run["id"]),),
    )["n"]
    database.close()
    durable_consistent = (
        paused
        and job_status == "PAUSED"
        and rescan_run["status"] == "INTERRUPTED"
        and after_runs == baseline_runs
        and after_entries == baseline_entries
        and int(rescan_run["id"]) not in baseline_runs
    )
    return {
        "files": created,
        "paused": paused,
        "pause_to_durable_stop_seconds": round(latency, 4),
        "rescan_run_status": rescan_run["status"],
        "job_status": job_status,
        "current_inventory_unchanged": after_runs == baseline_runs and after_entries == baseline_entries,
        "rescan_resumable": bool(rescan_resumable),
        "durable_consistent": bool(durable_consistent),
    }


def temp_high_water(workdir: Path, *, files: int = 400, file_bytes: int = 2048, seed: int = 1) -> dict[str, Any]:
    """Peak on-disk footprint of the workspace while a full exact-duplicate run executes."""
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    created = bp.generate_fixture("same-size-unique", fixture, files, seed, file_bytes)
    database.close()  # let find_duplicates own its own connection and WAL lifecycle

    tree = _WorkspaceHighWater(config.workspace)
    wal = bp._HighWater(config.database_path)
    tree.start()
    wal.start()
    worker = Database(config.database_path)
    worker.initialize()
    summary = find_duplicates(worker, config, fixture, report=True)
    worker.close()
    tree.finish()
    wal.finish()
    return {
        "files": created,
        "duplicate_groups": summary["duplicate_groups"],
        "workspace_high_water_bytes": tree.total_bytes,
        "largest_workspace_file_bytes": tree.largest_file_bytes,
        "db_high_water_bytes": wal.db_bytes,
        "wal_high_water_bytes": wal.wal_bytes,
        "note": "SQLite scratch outside the workspace ($TMPDIR) is not counted; this is a lower bound on temp usage.",
    }


def _sampling_fixture(root: Path, *, size: int = 1200) -> int:
    """Files that sampling can mostly resolve from a prefix, plus one true duplicate pair.

    Five distinct-prefix files are provably unique from their first bytes; a tail-only pair and a
    middle-only pair share a prefix and so must be hashed in full; one duplicate pair forms the
    single group. Every file is the same size, so they share one cohort.
    """
    root.mkdir(parents=True, exist_ok=True)

    def body(first: int, tail: int = 0, middle: int = 0) -> bytes:
        data = bytearray(bytes([first]) * size)
        data[size // 2] = middle
        data[-1] = tail
        return bytes(data)

    files = {
        **{f"unique{i}.bin": body(10 + i) for i in range(5)},
        "tail-a.bin": body(50, tail=1),
        "tail-b.bin": body(50, tail=2),
        "mid-a.bin": body(60, middle=1),
        "mid-b.bin": body(60, middle=2),
        "dup-a.bin": body(70),
        "dup-b.bin": body(70),
    }
    for name, data in files.items():
        (root / name).write_bytes(data)
    return len(files)


def sample_vs_forced_oracle(workdir: Path, *, size: int = 1200) -> dict[str, Any]:
    """Sampling must equal a forced full-hash oracle on groups and redundant bytes, reading less."""
    fixture = workdir / "fixture"
    created = _sampling_fixture(fixture, size=size)

    oracle_config, oracle_db = _prepare(workdir, "oracle")
    oracle = find_duplicates(oracle_db, oracle_config, fixture, report=False)
    oracle_groups = _group_signature(oracle_db)

    sampled_config, sampled_db = _prepare(workdir, "sampled")
    sampled_config.section("hashing")["sample_elimination"].update(
        enabled=True, minimum_file_bytes=256, prefix_bytes=64
    )
    sampled = find_duplicates(sampled_db, sampled_config, fixture, report=False)
    sampled_groups = _group_signature(sampled_db)

    stats = sampled["sampling"] or {}
    oracle_db.close()
    sampled_db.close()
    return {
        "files": created,
        "groups_identical": sampled_groups == oracle_groups,
        "duplicate_groups": {"sampled": sampled["duplicate_groups"], "oracle": oracle["duplicate_groups"]},
        "redundant_bytes_identical": sampled["redundant_bytes"] == oracle["redundant_bytes"],
        "bytes_hashed": {"sampled": sampled["bytes_hashed"], "oracle": oracle["bytes_hashed"]},
        "bytes_saved": oracle["bytes_hashed"] - sampled["bytes_hashed"],
        "files_eliminated": stats.get("files_eliminated", 0),
        "sampled_bytes": stats.get("sampled_bytes", 0),
    }


def two_sources(workdir: Path, *, file_bytes: int = 800) -> dict[str, Any]:
    """Two independent source roots: cross-source duplicates group, within-source ones too."""
    config, database = _prepare(workdir, "ws")
    source_a = workdir / "drive-a"
    source_b = workdir / "drive-b"
    source_a.mkdir()
    source_b.mkdir()
    shared = bytes([1]) * file_bytes
    within = bytes([2]) * file_bytes
    (source_a / "shared.bin").write_bytes(shared)
    (source_a / "within-1.bin").write_bytes(within)
    (source_a / "within-2.bin").write_bytes(within)
    (source_a / "only-a.bin").write_bytes(bytes([3]) * file_bytes)
    (source_b / "shared.bin").write_bytes(shared)
    (source_b / "only-b.bin").write_bytes(bytes([4]) * file_bytes)

    DriveScanner(database, config).scan(source_a, incremental=False)
    DriveScanner(database, config).scan(source_b, incremental=False)
    run_exact_duplicate_analysis(database, config)

    source_count = database.fetch_one("SELECT COUNT(*) AS n FROM source_roots")["n"]
    group_rows = database.fetch_all(
        """SELECT g.id, COUNT(DISTINCT e.source_root_id) AS sources, COUNT(*) AS members
           FROM exact_duplicate_groups g
           JOIN exact_duplicate_members m ON m.group_id=g.id
           JOIN filesystem_entries e ON e.id=m.entry_id
           GROUP BY g.id"""
    )
    cross = sum(1 for row in group_rows if int(row["sources"]) > 1)
    within_only = sum(1 for row in group_rows if int(row["sources"]) == 1)
    database.close()
    return {
        "sources": int(source_count),
        "total_groups": len(group_rows),
        "cross_source_groups": cross,
        "within_source_groups": within_only,
    }


def one_percent_edits(workdir: Path, *, files: int = 300, file_bytes: int = 1024, seed: int = 7) -> dict[str, Any]:
    """An incremental rescan after editing 1% of files rehashes only the files that changed."""
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    fixture.mkdir()
    for i in range(files):
        _write_distinct_same_size(fixture / f"f{i:05d}.bin", i, file_bytes)

    scanner = DriveScanner(database, config)
    scanner.scan(fixture, incremental=False)
    first_identity = _ensure_candidate_links(database, config, AnalyserScope.for_run(scanner.last_run_id))

    # Edit 1% of the files in place, keeping the same size so they stay in the shared size cohort.
    edited = max(1, files // 100)
    for i in range(edited):
        _write_distinct_same_size(fixture / f"f{i:05d}.bin", 1_000_000 + i, file_bytes)

    rescanner = DriveScanner(database, config)
    rescan_started = time.perf_counter()
    rescanner.scan(fixture, incremental=True)
    rescan_run = rescanner.last_run_id
    assert rescan_run is not None
    changes = {
        row["change_status"]: int(row["n"])
        for row in database.fetch_all(
            "SELECT change_status,COUNT(*) AS n FROM scan_entry_changes WHERE scan_run_id=? GROUP BY change_status",
            (rescan_run,),
        )
    }
    second_identity = _ensure_candidate_links(database, config, AnalyserScope.for_run(rescan_run))
    rescan_identity_seconds = time.perf_counter() - rescan_started
    database.close()
    return {
        "files": files,
        "files_edited": edited,
        "first_scan_hashed": first_identity["hashed"],
        "rescan_changes": changes,
        "rescan_files_rehashed": second_identity["hashed"],
        "rescan_bytes_hashed": second_identity["bytes"],
        "only_changed_rehashed": second_identity["hashed"] == edited,
        "rescan_identity_seconds": round(rescan_identity_seconds, 4),
    }


def directory_rename(workdir: Path, *, files: int = 60, file_bytes: int = 1024, seed: int = 3) -> dict[str, Any]:
    """Renaming a directory is detected as a move, and its files keep their verified identity."""
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    original = fixture / "alpha"
    original.mkdir(parents=True)
    for i in range(files):
        _write_distinct_same_size(original / f"f{i:05d}.bin", i, file_bytes)

    scanner = DriveScanner(database, config)
    scanner.scan(fixture, incremental=False)
    _ensure_candidate_links(database, config, AnalyserScope.for_run(scanner.last_run_id))

    (fixture / "alpha").rename(fixture / "beta")

    rescanner = DriveScanner(database, config)
    rescanner.scan(fixture, incremental=True)
    rescan_run = rescanner.last_run_id
    assert rescan_run is not None
    changes = {
        row["change_status"]: int(row["n"])
        for row in database.fetch_all(
            "SELECT change_status,COUNT(*) AS n FROM scan_entry_changes WHERE scan_run_id=? GROUP BY change_status",
            (rescan_run,),
        )
    }
    moved_under_beta = database.fetch_one(
        """SELECT COUNT(*) AS n FROM scan_entry_changes ch
           JOIN filesystem_entries e ON e.id=ch.entry_id
           WHERE ch.scan_run_id=? AND ch.change_status='MOVED_OR_RENAMED_CANDIDATE'
             AND e.relative_path LIKE 'beta/%'""",
        (rescan_run,),
    )["n"]
    database.close()
    return {
        "files": files,
        "rescan_changes": changes,
        "move_candidates_under_new_name": int(moved_under_beta),
        "all_moves_detected": int(moved_under_beta) == files,
    }


def permission_errors(workdir: Path, *, readable_files: int = 20, file_bytes: int = 512, seed: int = 5) -> dict[str, Any]:
    """An unreadable subtree is recorded as an error, and the rest of the scan still completes."""
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    fixture.mkdir()
    for i in range(readable_files):
        _write_distinct_same_size(fixture / f"ok{i:05d}.bin", i, file_bytes)
    locked = fixture / "locked"
    locked.mkdir()
    _write_distinct_same_size(locked / "secret.bin", 999, file_bytes)

    enforced = False
    os.chmod(locked, 0o000)
    try:
        # Running as root (or on a filesystem ignoring mode bits) the directory stays readable, so
        # the measurement states whether the restriction was actually enforced rather than asserting.
        enforced = not os.access(locked, os.R_OK)
        scanner = DriveScanner(database, config)
        counts = scanner.scan(fixture, incremental=False)
        run_id = scanner.last_run_id
        assert run_id is not None
        run_status = database.fetch_one("SELECT status FROM scan_runs WHERE id=?", (run_id,))["status"]
        failed_work = database.fetch_one(
            "SELECT COUNT(*) AS n FROM scan_directory_work WHERE scan_run_id=? AND state='FAILED'",
            (run_id,),
        )["n"]
        inventoried = database.fetch_one(
            "SELECT COUNT(*) AS n FROM current_entries WHERE entry_type='file'"
        )["n"]
    finally:
        os.chmod(locked, stat.S_IRWXU)  # restore so the tree can be cleaned
        database.close()
    return {
        "readable_files": readable_files,
        "permission_enforced": enforced,
        "scan_errors": int(counts["errors"]),
        "failed_directories": int(failed_work),
        "run_status": run_status,
        "readable_files_inventoried": int(inventoried),
        "completed_despite_errors": run_status == "COMPLETE",
    }


def preserved_mtime(workdir: Path, *, file_bytes: int = 1024) -> dict[str, Any]:
    """A same-size, mtime-preserving in-place rewrite is still detected as a content change.

    This is the conservative-safety case: an editor (or an attacker) copies the old modification
    time back after changing the bytes. The scanner must not reuse the stale hash, because ctime,
    not mtime, moved — and the new scan must reflect the new content.
    """
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    fixture.mkdir()
    # A peer of the same size so the edited file stays a hashing candidate on the rescan.
    _write_distinct_same_size(fixture / "peer.bin", 1, file_bytes)
    target = fixture / "target.bin"
    _write_distinct_same_size(target, 100, file_bytes)

    scanner = DriveScanner(database, config)
    scanner.scan(fixture, incremental=False)
    _ensure_candidate_links(database, config, AnalyserScope.for_run(scanner.last_run_id))
    original_hash = database.fetch_one(
        """SELECT co.full_hash AS h FROM content_objects co
           JOIN entry_content_links l ON l.content_object_id=co.id
           JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE e.relative_path='target.bin'"""
    )["h"]
    original_stat = target.stat()

    # Rewrite the content, then restore the modification time exactly.
    _write_distinct_same_size(target, 200, file_bytes)
    os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    rescanner = DriveScanner(database, config)
    rescanner.scan(fixture, incremental=True)
    rescan_run = rescanner.last_run_id
    assert rescan_run is not None
    change_status = database.fetch_one(
        "SELECT change_status FROM scan_entry_changes WHERE scan_run_id=? AND relative_path='target.bin'",
        (rescan_run,),
    )
    _ensure_candidate_links(database, config, AnalyserScope.for_run(rescan_run))
    new_hash = database.fetch_one(
        """SELECT co.full_hash AS h FROM content_objects co
           JOIN entry_content_links l ON l.content_object_id=co.id
           JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE e.relative_path='target.bin' AND e.scan_run_id=?""",
        (rescan_run,),
    )
    database.close()
    status = change_status["change_status"] if change_status else None
    rehashed = bool(new_hash) and new_hash["h"] != original_hash
    return {
        "mtime_restored": True,
        "change_status": status,
        "change_detected": status == "CONTENT_POSSIBLY_CHANGED",
        "stale_hash_rejected": rehashed,
    }


def opt_in_metadata_runs(workdir: Path, *, files: int = 60) -> dict[str, Any]:
    """The opt-in content-analysis (metadata) pass, and that a second run reuses its artifacts.

    Uses plain-text documents so the measurement needs no optional parser dependency. This stage is
    not part of the cheap duplicate pipeline — it is the deliberate deep pass a user asks for.
    """
    config, database = _prepare(workdir, "ws")
    fixture = workdir / "fixture"
    fixture.mkdir()
    # Half the documents duplicate the other half's content, so identity and artifact reuse are both
    # exercised: one artifact per distinct content object, not one per file.
    for i in range(files):
        (fixture / f"doc{i:05d}.txt").write_text(f"housekeeper metadata scenario document {i % (files // 2)}\n" * 20)

    DriveScanner(database, config).scan(fixture, incremental=False)
    first_started = time.perf_counter()
    first = run_content_analysis(database, config, "documents")
    first_seconds = time.perf_counter() - first_started
    second_started = time.perf_counter()
    second = run_content_analysis(database, config, "documents")
    second_seconds = time.perf_counter() - second_started
    artifacts = database.fetch_one(
        "SELECT COUNT(*) AS n FROM analysis_artifacts WHERE analyser_name='documents' AND status='COMPLETED'"
    )["n"]
    database.close()
    return {
        "files": files,
        "first_run": {"completed": first["completed"], "errors": first["errors"], "seconds": round(first_seconds, 4)},
        "second_run": {"completed": second["completed"], "skipped": second["skipped"], "seconds": round(second_seconds, 4)},
        "artifacts_completed": int(artifacts),
        "artifacts_reused_on_rerun": second["skipped"] >= second["completed"] and second["completed"] == 0,
    }


SCENARIOS: dict[str, Callable[..., dict[str, Any]]] = {
    "time_to_first_verified_group": time_to_first_verified_group,
    "dashboard_p95": dashboard_p95,
    "pause_to_durable_stop": pause_to_durable_stop,
    "temp_high_water": temp_high_water,
    "sample_vs_forced_oracle": sample_vs_forced_oracle,
    "two_sources": two_sources,
    "one_percent_edits": one_percent_edits,
    "directory_rename": directory_rename,
    "permission_errors": permission_errors,
    "preserved_mtime": preserved_mtime,
    "opt_in_metadata_runs": opt_in_metadata_runs,
}

#: Still honestly unmeasured here: these need real hardware or a deliberately large corpus.
NOT_MEASURED = (
    "hdd_nas_device_trials",
    "opt_in_runs_at_100k_1m_objects",
)


def _run_scenario(name: str, scratch: Path) -> dict[str, Any]:
    """Run one scenario in its own fresh subdirectory of ``scratch``."""
    workdir = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=scratch))
    return SCENARIOS[name](workdir)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument(
        "--scenario",
        default="all",
        help="scenario name, a comma list, or 'all' (" + ", ".join(SCENARIOS) + ")",
    )
    parser.add_argument("--scratch", type=Path, default=None, help="parent for fixtures/workspaces (default: temp dir)")
    parser.add_argument("--json", type=Path, default=None, help="write the full result document here")
    args = parser.parse_args()

    names = list(SCENARIOS) if args.scenario == "all" else [s.strip() for s in args.scenario.split(",")]
    for name in names:
        if name not in SCENARIOS:
            raise SystemExit(f"unknown scenario {name!r}; choose from {', '.join(SCENARIOS)}")

    owns_scratch = args.scratch is None
    scratch = Path(tempfile.mkdtemp(prefix="hk-scenarios-")) if owns_scratch else args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=True)

    document: dict[str, Any] = {
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
            "scratch": str(scratch),
            "scratch_fs_note": "tmpfs/warm cache results are not device results",
        },
        "not_measured": list(NOT_MEASURED),
        "scenarios": {},
    }
    try:
        for name in names:
            document["scenarios"][name] = _run_scenario(name, scratch)
    finally:
        if owns_scratch:
            shutil.rmtree(scratch, ignore_errors=True)

    text = json.dumps(document, indent=2, default=str)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
