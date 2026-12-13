"""Writer-only comparison: per-path reference identity writes vs the set-based ``IdentityBatch``.

No files are read or hashed: synthetic digests isolate the SQL cost PR 2 targets. A disposable
SQLite database is created under ``--scratch`` (default: a temp dir removed at exit); the benchmark
checks that both writers leave identical evidence, then prints a JSON comparison.

    PYTHONPATH=src python benchmarks/benchmark_identity_writer.py --entries 200000 --repeat 3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import statistics
import tempfile
import time
from pathlib import Path

from housekeeper.core import counters
from housekeeper.core.identity_writer import IdentityBatch
from housekeeper.database import Database

ALGORITHM = "blake3"


def build(path: Path, entries: int) -> list[int]:
    db = Database(path)
    db.initialize()
    conn = db.connect()
    source_id = conn.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES('synthetic','synthetic-v1','/synthetic') RETURNING id"
    ).fetchone()[0]
    run = db.create_scan_run("/synthetic", "synthetic-v1", "bench")
    conn.executemany(
        "INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,relative_path,"
        "name,suffix,entry_type,size_bytes,device_id,inode_or_file_id,modified_at,scan_status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            (run, source_id, "/synthetic", f"/synthetic/{i // 1000:05d}/f{i:09d}", f"{i // 1000:05d}/f{i:09d}",
             f"f{i:09d}", ".dat", "file", 1000 + i % 500, 64, 1_000 + i, 1.7e9 + i, "OK")
            for i in range(entries)
        ),
    )
    conn.commit()
    ids = [int(r[0]) for r in conn.execute("SELECT id FROM filesystem_entries ORDER BY id")]
    db.close()
    return ids


def digest(i: int) -> tuple[str, int]:
    """Every pair of entries shares content: entry i -> content i // 2."""
    return hashlib.sha256(str(i // 2).encode()).hexdigest(), 1000 + (i // 2) % 500


def write_reference(db: Database, ids: list[int]) -> None:
    conn = db.connect()
    for n, entry_id in enumerate(ids):
        full, size = digest(n)
        content = db.get_or_create_content_object(ALGORITHM, full, size, 1)
        db.link_entry_content(entry_id, content, "")
        conn.execute(
            "INSERT OR REPLACE INTO file_signatures(entry_id,quick_hash,full_hash,hash_algorithm,"
            "hash_status,hash_error,full_hash_computed_at) VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)",
            (entry_id, full[:16], full, ALGORITHM, "OK", None),
        )
        if (n + 1) % 500 == 0:
            conn.commit()
    conn.commit()


def write_batch(db: Database, ids: list[int]) -> None:
    batch = IdentityBatch(db, ALGORITHM)
    for n, entry_id in enumerate(ids):
        full, size = digest(n)
        batch.add_success(entry_id, 1, size, full, full[:16])
        if batch.due():
            batch.flush()
    batch.flush()


def evidence(db: Database) -> str:
    rows = db.fetch_all(
        """SELECT e.relative_path,c.full_hash,c.size_bytes,c.hash_algorithm,l.link_status,l.size_verified,
                  l.hash_verified,l.entry_stat_fingerprint,s.quick_hash,s.full_hash sfull,s.hash_status
           FROM filesystem_entries e JOIN entry_content_links l ON l.entry_id=e.id
           JOIN content_objects c ON c.id=l.content_object_id JOIN file_signatures s ON s.entry_id=e.id
           ORDER BY e.relative_path"""
    )
    h = hashlib.sha256()
    for r in rows:
        h.update(repr(tuple(r)).encode())
    return f"{len(rows)}:{h.hexdigest()}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--entries", type=int, default=50_000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scratch", type=Path, default=None)
    args = parser.parse_args()
    parent = Path(tempfile.mkdtemp(prefix="hk-idw-")) if args.scratch is None else args.scratch
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    try:
        template = work / "template.db"
        ids = build(template, args.entries)
        out: dict = {"entries": args.entries, "writers": {}}
        digests = {}
        for name, fn in (("reference", write_reference), ("batch", write_batch)):
            times, wal = [], 0
            for i in range(args.repeat + 1):  # last run is the traced diagnostic
                target = work / f"{name}-{i}.db"
                shutil.copy(template, target)
                db = Database(target)
                db.initialize()
                diagnostic = i == args.repeat
                if diagnostic:
                    with counters.recording({"content_id_selects": "FROM content_objects WHERE hash_algorithm"}) as c:
                        fn(db, ids)
                    out["writers"].setdefault(name, {})["diagnostic"] = {
                        k: int(v) for k, v in c.items() if k in ("sql_statements", "commits", "content_id_selects")
                    }
                else:
                    t = time.perf_counter()
                    fn(db, ids)
                    times.append(time.perf_counter() - t)
                    wal = max(wal, db.wal_bytes())
                digests[name] = evidence(db)
                db.close()
            out["writers"][name].update(
                median_seconds=round(statistics.median(times), 4),
                rows_per_second=round(args.entries / statistics.median(times)),
                wal_bytes=wal,
            )
        out["evidence_identical"] = digests["reference"] == digests["batch"]
        ref, bat = out["writers"]["reference"], out["writers"]["batch"]
        out["speedup"] = round(ref["median_seconds"] / bat["median_seconds"], 2)
        print(json.dumps(out, indent=2))
        if not out["evidence_identical"]:
            raise SystemExit(1)
    finally:
        if args.scratch is None:
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    main()
