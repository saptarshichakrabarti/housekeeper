"""Measure the set-based delta walk against the per-file baseline the audits recorded.

Inventories are synthesised straight into ``filesystem_entries`` (no real files are created) so 100k
and 1M entry runs are cheap to stage. Each of ten generations is one completed scan run folded by
``delta_scan``; the harness records, per generation, the SQL statements and ``SELECT``s the fold
issued (via ``set_trace_callback``), wall time, peak RSS, and the delta database and WAL sizes.

Scenarios across the ten generations: baseline, two unchanged rescans (the headline metric — the
per-file baseline the audits measured was 30,018 ``SELECT``s on an unchanged 10,000-file rescan), 1%
churn, 1% removals, 1% renames, an incomplete inventory (a populated directory left unreadable),
subtree recovery, interrupted promotion then recovery, and a final unchanged rescan.

Run with the package importable, e.g. ``PYTHONPATH=src python benchmarks/benchmark_delta_walk.py
--entries 10000 100000``.
"""

from __future__ import annotations

import argparse
import os
import resource
import sys
import tempfile
import time
from pathlib import Path

from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, delta_scan

BASE = 1_700_000_000_000_000_000
PER_DIR = 1000


def make_paths(n: int) -> list[str]:
    """``n`` file paths spread over a two-level tree, with their ancestor directories, sorted."""
    dirs: set[str] = set()
    files: list[str] = []
    for i in range(n):
        d = f"d{i // PER_DIR:05d}"
        dirs.add(d)
        files.append(f"{d}/f{i:08d}")
    return sorted(dirs) + sorted(files)


def stage_run(db: Database, paths, versions, *, failed_dir: str | None = None) -> int:
    """Insert one COMPLETE scan run whose entries are ``path -> version``; return its run id."""
    conn = db.connect()
    run = db.create_scan_run("/synthetic", "fp-bench", "bench")

    def rows():
        for p in paths:
            is_dir = "/" not in p
            mtime_ns, ino = versions[p]
            yield (
                run, "/synthetic", f"/synthetic/{p}", p, p.rsplit("/", 1)[-1],
                "directory" if is_dir else "file",
                0 if is_dir else 10, 1, ino, mtime_ns, mtime_ns,
                mtime_ns // 1_000_000_000, mtime_ns // 1_000_000_000,
            )

    conn.executemany(
        "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,"
        "entry_type,size_bytes,device_id,inode_or_file_id,nlink,modified_at_ns,metadata_changed_at_ns,"
        "modified_at,metadata_changed_at,scan_status) "
        "VALUES(?,?,?,?,?,?,?,?,?,1,?,?,?,?,'OK')",
        rows(),
    )
    conn.execute(
        "INSERT INTO scan_directory_work(scan_run_id,relative_path,state) VALUES(?,'','DONE')", (run,)
    )
    if failed_dir is not None:
        conn.execute(
            "INSERT INTO scan_directory_work(scan_run_id,relative_path,state) VALUES(?,?,'FAILED')",
            (run, failed_dir),
        )
    conn.execute("UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP WHERE id=?", (run,))
    conn.commit()
    return run


def counting_fold(store, db, run, *, promote=True, fault=None):
    stats = {"stmts": 0, "selects": 0}

    def trace(sql: str):
        stats["stmts"] += 1
        if sql.lstrip()[:6].upper() == "SELECT":
            stats["selects"] += 1

    store.conn.set_trace_callback(trace)
    store.fault_hook = fault
    t0 = time.perf_counter()
    try:
        result = delta_scan(store, db, run, fingerprint="fp-bench", root_path="/synthetic", promote=promote)
    finally:
        store.conn.set_trace_callback(None)
        store.fault_hook = None
    stats["seconds"] = time.perf_counter() - t0
    stats["result"] = result
    return stats


def sizes(store_path: Path):
    db = store_path.stat().st_size if store_path.exists() else 0
    wal = store_path.with_name(store_path.name + "-wal")
    return db, (wal.stat().st_size if wal.exists() else 0)


def run_matrix(n: int, workdir: Path) -> None:
    workdir.mkdir(parents=True, exist_ok=False)
    cfg = load_config(workspace_override=workdir / "ws")
    db = Database(cfg.database_path)
    db.initialize()
    store = DeltaStore(workdir / "delta.db")

    paths = make_paths(n)
    versions = {p: (BASE + i, i + 1) for i, p in enumerate(paths)}
    one_percent = max(1, n // 100)

    print(f"\n=== {n:,} entries ({len(paths):,} nodes incl. dirs) ===")
    print(
        f"{'gen':>3} {'scenario':<22} {'stmts':>8} {'selects':>8} {'added':>7} {'chg':>6} {'rm':>6} "
        f"{'sec':>7} {'rssMiB':>7} {'dbMB':>7} {'walMB':>7}"
    )

    def report(gen, name, st):
        r = st["result"]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
        dbmb, walmb = (s / 1e6 for s in sizes(workdir / "delta.db"))
        print(
            f"{gen:>3} {name:<22} {st['stmts']:>8,} {st['selects']:>8,} {r.added:>7,} {r.changed:>6,} "
            f"{r.removed:>6,} {st['seconds']:>7.2f} {rss:>7.0f} {dbmb:>7.1f} {walmb:>7.1f}",
            flush=True,
        )

    # gen 1: baseline
    report(1, "baseline", counting_fold(store, db, stage_run(db, paths, versions)))

    # gen 2: unchanged rescan — the headline metric
    st = counting_fold(store, db, stage_run(db, paths, versions))
    report(2, "unchanged", st)
    prev_digest = store.digest(st["result"].source_id)

    # gen 3: unchanged again, confirm identical output
    st = counting_fold(store, db, stage_run(db, paths, versions))
    report(3, "unchanged (parity)", st)
    assert store.digest(st["result"].source_id) == prev_digest, "unchanged rescan changed the inventory"

    files = [p for p in paths if "/" in p]

    # gen 4: 1% churn (content change => new mtime/ctime)
    for p in files[:one_percent]:
        mt, ino = versions[p]
        versions[p] = (mt + 7, ino)
    report(4, "1% churn", counting_fold(store, db, stage_run(db, paths, versions)))

    # gen 5: removals (drop 1%) — build the dropped set once, not per candidate
    dropped = set(files[:one_percent])
    kept = [p for p in paths if p not in dropped]
    report(5, "1% removals", counting_fold(store, db, stage_run(db, kept, versions)))

    # gen 6: renames (move 1% to new names) — delta sees remove + add
    moved = set(kept[-one_percent:])
    renamed = [p for p in kept if p not in moved]
    for p in moved:
        mt, ino = versions[p]
        np = p + ".ren"
        versions[np] = (mt, ino)
        renamed.append(np)
    renamed = sorted(renamed)
    report(6, "1% renames", counting_fold(store, db, stage_run(db, renamed, versions)))

    # gen 7: incomplete inventory — leave a *populated* directory unreadable, so suppression is
    # actually exercised. Pick a middle directory that still has files present after the churn.
    present_dirs = sorted({p.split("/", 1)[0] for p in renamed if "/" in p})
    failed = present_dirs[len(present_dirs) // 2]
    assert any(p.startswith(failed + "/") for p in renamed), "benchmark chose an empty unreadable dir"
    present = [p for p in renamed if not (p == failed or p.startswith(failed + "/"))]
    st = counting_fold(store, db, stage_run(db, present, versions, failed_dir=failed))
    report(7, "incomplete (unreadable)", st)
    assert st["result"].removed == 0, "files under an unreadable dir were wrongly removed"
    assert failed in st["result"].unreadable

    # gen 8: recover — the dir is readable again, full inventory
    report(8, "recover subtree", counting_fold(store, db, stage_run(db, renamed, versions)))

    # gen 9: interrupted promotion then recovery — churn files that are actually present
    present_files = [p for p in renamed if "/" in p]
    for p in present_files[:one_percent]:
        mt, ino = versions[p]
        versions[p] = (mt + 11, ino)
    run = stage_run(db, renamed, versions)

    sid = st["result"].source_id
    before = store.current_generation(sid), store.revision(sid)
    fault = RuntimeError("interrupted promotion")

    def boom(point):
        if point == "before_promote_commit":
            raise fault

    try:
        counting_fold(store, db, run, fault=boom)
    except RuntimeError as exc:
        if exc is not fault:
            raise
    else:
        raise AssertionError("promotion fault did not fire")
    assert (store.current_generation(sid), store.revision(sid)) == before
    report(9, "interrupted promote", counting_fold(store, db, run))

    # gen 10: unchanged after all churn — proportional writes return to zero
    report(10, "unchanged (final)", counting_fold(store, db, stage_run(db, renamed, versions)))

    store.close()
    db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, nargs="+", default=[10_000], help="inventory sizes to run")
    parser.add_argument("--scratch", type=Path, default=None, help="where to stage the databases")
    args = parser.parse_args()
    if any(n < 2 for n in args.entries):
        parser.error("each inventory needs at least two files for the removal and rename scenarios")
    if len(set(args.entries)) != len(args.entries):
        parser.error("specify each inventory size once")
    if args.scratch:
        args.scratch.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix="delta-bench-", dir=args.scratch))
    print(f"scratch: {base}", flush=True)
    for n in args.entries:
        run_matrix(n, base / f"n{n}")


if __name__ == "__main__":
    os.umask(0o077)
    main()
