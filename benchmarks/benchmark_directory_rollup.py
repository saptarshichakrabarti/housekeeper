"""Compare the rollup against the per-directory reference on a synthetic inventory.

Builds a disposable database (no filesystem is touched) with ``--files`` files spread over a
directory tree of the given fan-out and depth, hashes drawn from a pool so duplicates exist, then
times both builders and checks that every field the dashboard and overlap analysis read is equal.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
import tempfile
import time
from pathlib import Path

from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    build_directory_summaries_reference,
)
from housekeeper.config import load_config
from housekeeper.database import Database

FIELDS = (
    "recursive_file_count,recursive_size_bytes,unique_full_hash_count,duplicate_file_count,"
    "extension_distribution_json,earliest_modified_at,latest_modified_at"
)


def populate(database: Database, files: int, fanout: int, depth: int, seed: int) -> None:
    rng = random.Random(seed)
    connection = database.connect()
    connection.execute(
        "INSERT INTO source_roots(id,display_name,source_fingerprint,last_mount_path) "
        "VALUES(1,'bench','bench','/bench')"
    )
    connection.execute("INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/bench','bench','COMPLETE')")
    connection.execute("UPDATE source_roots SET latest_complete_scan_run_id=1 WHERE id=1")
    dirs = [""]
    frontier = [""]
    for _ in range(depth):
        frontier = [f"{p}/d{i}" if p else f"d{i}" for p in frontier for i in range(fanout)]
        dirs.extend(frontier)
        if len(dirs) > files // 2:
            break
    ids = itertools.count(1)
    rows = [
        (next(ids), "/bench/" + d, d, d.rsplit("/", 1)[-1], "directory", 0, None) for d in dirs[1:]
    ]
    rows.insert(0, (next(ids), "/bench", "", "bench", "directory", 0, None))
    pool = max(files // 3, 1)
    entries = []
    sigs = []
    for n in range(files):
        folder = rng.choice(dirs)
        rel = f"{folder}/f{n}.{rng.choice(['txt', 'bin', 'md'])}" if folder else f"f{n}.txt"
        entry_id = next(ids)
        entries.append(
            (entry_id, "/bench/" + rel, rel, rel.rsplit("/", 1)[-1], "file", rng.randint(0, 9999), 1.0e9 + n)
        )
        if rng.random() < 0.9:
            sigs.append((entry_id, f"h{rng.randrange(pool)}"))
    sql = (
        "INSERT INTO filesystem_entries(id,scan_run_id,source_root_id,source_root,absolute_path,"
        "relative_path,name,entry_type,size_bytes,modified_at,suffix) "
        "VALUES(?,1,1,'/bench',?,?,?,?,?,?,?)"
    )
    connection.executemany(sql, [(*r, None) for r in rows])
    connection.executemany(sql, [(*r, "." + r[2].rsplit(".", 1)[-1]) for r in entries])
    connection.executemany(
        "INSERT INTO file_signatures(entry_id,full_hash,hash_algorithm,hash_status) VALUES(?,?,'sha256','OK')",
        sigs,
    )
    connection.commit()


def snapshot(database: Database) -> dict:
    return {
        r["relative_path"]: tuple(r[k] for k in FIELDS.split(","))
        for r in database.fetch_all(
            "SELECT e.relative_path,d.* FROM directory_summaries d "
            "JOIN filesystem_entries e ON e.id=d.entry_id"
        )
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=50_000)
    parser.add_argument("--fanout", type=int, default=6)
    parser.add_argument("--depth", type=int, default=6)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--skip-reference", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="hk-rollup-") as scratch:
        database = Database(Path(scratch) / "bench.db")
        database.initialize()
        populate(database, args.files, args.fanout, args.depth, args.seed)
        directories = database.fetch_one(
            "SELECT count(*) n FROM filesystem_entries WHERE entry_type='directory'"
        )["n"]
        config = load_config(workspace_override=Path(scratch) / 'ws')
        result: dict = {"files": args.files, "directories": directories}
        started = time.perf_counter()
        build_directory_summaries(database, config)
        result["rollup_seconds"] = round(time.perf_counter() - started, 3)
        fast = snapshot(database)
        if len(fast) != directories:
            raise SystemExit(f"rollup wrote {len(fast)} of {directories} directories")
        if not args.skip_reference:
            started = time.perf_counter()
            build_directory_summaries_reference(database, config)
            result["reference_seconds"] = round(time.perf_counter() - started, 3)
            result["fields_equal"] = snapshot(database) == fast
        print(json.dumps(result) if args.json else result)
        return 0 if result.get("fields_equal", True) else 1


if __name__ == "__main__":
    sys.exit(main())
