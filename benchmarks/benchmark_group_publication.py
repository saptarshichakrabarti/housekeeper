"""Group publication only: the reference per-group loop vs the set-based publisher, no file reads.

Builds a disposable SQLite inventory of N verified, linked files under ``--scratch`` (default: a temp
dir removed at exit), copies it per run, and times ``_group_verified`` for each builder. Checks that
both builders publish identical groups, keepers, members and relationship edges.

    PYTHONPATH=src python benchmarks/benchmark_group_publication.py --entries 1000000 --shape pairs
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

from housekeeper.analysers.exact_duplicates import GROUP_BUILDER_ENV, _group_verified
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.core import counters
from housekeeper.database import Database

SHAPES = ("pairs", "giant", "triples", "unique-plus-pairs")


def content_of(shape: str, i: int, n: int) -> int | None:
    if shape == "pairs":
        return i // 2
    if shape == "giant":
        return 0
    if shape == "triples":
        return i // 3
    return i // 2 if i % 4 < 2 else None  # unique-plus-pairs: half the files have no peer


def build(path: Path, entries: int, shape: str) -> int:
    db = Database(path)
    db.initialize()
    conn = db.connect()
    source_id = conn.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES('synthetic','synthetic-v1','/synthetic') RETURNING id"
    ).fetchone()[0]
    run = db.create_scan_run("/synthetic", "synthetic-v1", "bench")
    contents = sorted({content_of(shape, i, entries) for i in range(entries)} - {None}) or [0]
    conn.executemany(
        "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) VALUES(?,?,?,?)",
        (
            (c + 1, "blake3", hashlib.sha256(str(c).encode()).hexdigest(), 1000 + c % 4096)
            for c in contents
        ),
    )
    for start in range(0, entries, 50_000):
        end = min(entries, start + 50_000)
        conn.executemany(
            "INSERT INTO filesystem_entries(id,scan_run_id,source_root_id,source_root,absolute_path,relative_path,"
            "name,suffix,entry_type,size_bytes,device_id,inode_or_file_id,modified_at,scan_status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                (i + 1, run, source_id, "/synthetic", f"/synthetic/{i // 1000:05d}/f{i:09d}",
                 f"{i // 1000:05d}/f{i:09d}", f"f{i:09d}", ".dat", "file", 1000, 64, 10_000 + i, 1.7e9 + i, "OK")
                for i in range(start, end)
            ),
        )
        conn.executemany(
            "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,size_verified,hash_verified) "
            "VALUES(?,?,'VERIFIED',1,1)",
            ((i + 1, content_of(shape, i, entries) + 1) for i in range(start, end) if content_of(shape, i, entries) is not None),
        )
    conn.execute("UPDATE scan_runs SET status='COMPLETE' WHERE id=?", (run,))
    conn.execute("UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source_id))
    conn.commit()
    conn.execute("ANALYZE")
    conn.commit()
    db.close()
    return run


def digest(db: Database) -> str:
    h = hashlib.sha256()
    for r in db.fetch_all(
        """SELECT g.full_hash,g.member_count,g.canonical_selection_reason,ce.relative_path,
                  (SELECT group_concat(e.relative_path||':'||m.is_canonical) FROM
                     (SELECT * FROM exact_duplicate_members WHERE group_id=g.id ORDER BY entry_id) m
                     JOIN filesystem_entries e ON e.id=m.entry_id) members
           FROM exact_duplicate_groups g JOIN filesystem_entries ce ON ce.id=g.canonical_entry_id
           ORDER BY g.id"""
    ):
        h.update(repr(tuple(r)).encode())
    edges = db.fetch_one(
        "SELECT COUNT(*) n,SUM(length(evidence_json)) s,MIN(evidence_json) lo,MAX(evidence_json) hi "
        "FROM relationships WHERE relationship_type='EXACT_DUPLICATE_MEMBER'"
    )
    h.update(repr(tuple(edges)).encode())
    return h.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--entries", type=int, default=100_000)
    parser.add_argument("--shape", default="pairs", choices=SHAPES)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scratch", type=Path, default=None)
    args = parser.parse_args()
    parent = Path(tempfile.mkdtemp(prefix="hk-grp-")) if args.scratch is None else args.scratch
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    out: dict = {"entries": args.entries, "shape": args.shape, "builders": {}}
    try:
        template = work / "template.db"
        run = build(template, args.entries, args.shape)
        digests = {}
        for name in ("reference", "set"):
            if name == "reference":
                os.environ[GROUP_BUILDER_ENV] = "reference"
            else:
                os.environ.pop(GROUP_BUILDER_ENV, None)
            times, wal = [], 0
            for i in range(args.repeat + 1):
                target = work / f"{name}-{i}.db"
                shutil.copy(template, target)
                db = Database(target)
                db.initialize()
                scope = AnalyserScope.for_run(run)
                if i == args.repeat:
                    with counters.recording() as c:
                        _group_verified(db, scope, None)
                    out["builders"].setdefault(name, {})["diagnostic"] = {
                        k: int(v) for k, v in c.items() if k in ("sql_statements", "commits")
                    }
                else:
                    t = time.perf_counter()
                    _group_verified(db, scope, None)
                    times.append(time.perf_counter() - t)
                    wal = max(wal, db.wal_bytes())
                digests[name] = digest(db)
                groups = db.fetch_one("SELECT COUNT(*) n FROM exact_duplicate_groups")["n"]
                db.close()
                target.unlink()
                for suffix in ("-wal", "-shm"):
                    Path(str(target) + suffix).unlink(missing_ok=True)
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
            out["builders"].setdefault(name, {}).update(
                median_seconds=round(statistics.median(times), 3), wal_bytes=wal, groups=groups,
                peak_rss_bytes_process_so_far=peak,
            )
        out["identical"] = digests["reference"] == digests["set"]
        ref, new = out["builders"]["reference"], out["builders"]["set"]
        out["speedup"] = round(ref["median_seconds"] / new["median_seconds"], 2)
        print(json.dumps(out, indent=2))
        if not out["identical"]:
            raise SystemExit(1)
    finally:
        if args.scratch is None:
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    main()
