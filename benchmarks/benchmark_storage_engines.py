"""Compare read patterns on disposable Housekeeper data. Requires duckdb and LOAD sqlite.

PYTHONPATH=src python benchmarks/benchmark_storage_engines.py --entries 1000000
The optional --scratch directory holds temporary database files. No drive is scanned.
"""

import argparse
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

import duckdb
from generate_metadata_database import _insert_snapshot

from housekeeper.analysers.exact_duplicates import _member_query
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.database import Database

# Same normalized projections and predicates on both native engines, with no view machinery.
COLUMNS = {
    "filesystem_entries": "id,scan_run_id,entry_type,size_bytes,device_id,inode_or_file_id,absolute_path",
    "entry_content_links": "entry_id,content_object_id,link_status,hash_verified,size_verified",
}
QUERIES = {
    "repeated sizes": """SELECT count(*),sum(n),sum(n*size_bytes) FROM (
        SELECT size_bytes,count(*) n FROM filesystem_entries
        WHERE scan_run_id=1 AND entry_type='file' GROUP BY size_bytes HAVING count(*)>1
    ) grouped""",
    "duplicate totals": """SELECT count(*),sum(n),sum((n-1)*bytes_per_copy) FROM (
        SELECT l.content_object_id,count(*) n, min(e.size_bytes) bytes_per_copy
        FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
        WHERE e.scan_run_id=1 AND e.entry_type='file' AND l.link_status='VERIFIED'
        AND l.hash_verified=1 AND l.size_verified=1
        GROUP BY l.content_object_id HAVING count(*)>1
    ) grouped""",
    "top 500": """SELECT l.content_object_id, min(e.size_bytes)*(count(*)-1) redundant
        FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
        WHERE e.scan_run_id=1 AND e.entry_type='file' AND l.link_status='VERIFIED'
        AND l.hash_verified=1 AND l.size_verified=1
        GROUP BY l.content_object_id HAVING count(*)>1
        ORDER BY redundant DESC,l.content_object_id LIMIT 500""",
}


def seed(db, n):
    db.initialize()
    c = db.connect()
    source = c.execute("""INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path)
        VALUES('test','test','/synthetic') RETURNING id""").fetchone()[0]
    run = db.create_scan_run("/synthetic", "test", "benchmark")
    assert run == 1
    _insert_snapshot(db, run, source, n, 10000)
    c.execute("""INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes)
                 SELECT id,'sha256',printf('%064x',id),size_bytes
                 FROM filesystem_entries WHERE (id-1)%16384<8192""")
    c.execute("""INSERT INTO entry_content_links(entry_id,content_object_id,link_status,
                 size_verified,hash_verified)
                 SELECT id,CASE WHEN (id-1)%16384<8192 THEN id ELSE id-8192 END,'VERIFIED',1,1
                 FROM filesystem_entries""")
    c.execute("ANALYZE")
    c.commit()
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()


def measure(directory, n, repeats, threads):
    path = directory / "inventory.sqlite"
    seed(Database(path), n)
    db = Database(path)
    c = db.connect()
    sidecar = directory / "reports.duckdb"
    d = duckdb.connect(str(sidecar), config={"threads": threads, "memory_limit": "1GB"})
    try:
        d.execute("LOAD sqlite")
        escaped = str(path).replace("'", "''")
        d.execute(f"ATTACH '{escaped}' AS inventory (TYPE sqlite, READ_ONLY)")
        start = time.perf_counter()
        for table, cols in COLUMNS.items():
            d.execute(f"CREATE TABLE {table} AS SELECT {cols} FROM inventory.{table}")
        d.execute("CHECKPOINT")
        print(
            "projection seconds",
            round(time.perf_counter() - start, 3),
            "bytes",
            sidecar.stat().st_size,
        )

        def run(engine, sql, params=()):
            # SQLite accepts CROSS JOIN ... ON to pin join order. Use the
            # equivalent standard inner join when querying DuckDB tables.
            if engine == "native":
                sql = sql.replace("CROSS JOIN", "JOIN")
            if engine == "attached":
                for table in COLUMNS:
                    sql = sql.replace(table, "inventory." + table)
            conn = c if engine == "sqlite" else d
            return [tuple(row) for row in conn.execute(sql, params).fetchall()]

        engines = ["sqlite", "attached", "native"]
        for name, query in QUERIES.items():
            times = {key: [] for key in engines}
            reference = run("sqlite", query)
            print(name, "first row", reference[0])
            for i in range(repeats + 1):
                for engine in engines[i % 3 :] + engines[: i % 3]:
                    start = time.perf_counter()
                    rows = run(engine, query)
                    elapsed = (time.perf_counter() - start) * 1000
                    if rows != reference:
                        raise ValueError(f"{engine} result mismatch for {name}")
                    if i:
                        times[engine].append(elapsed)
            print(name, "median ms", {k: round(statistics.median(v), 3) for k, v in times.items()})
        # Common alternative for a fixed report. Pay for the grouped result and
        # covering index once per snapshot, then serve as many pages as needed.
        start = time.perf_counter()
        c.execute("""CREATE TABLE report_groups AS
            SELECT l.content_object_id, min(e.size_bytes)*(count(*)-1) redundant
            FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
            WHERE e.scan_run_id=1 AND e.entry_type='file' AND l.link_status='VERIFIED'
            AND l.hash_verified=1 AND l.size_verified=1
            GROUP BY l.content_object_id HAVING count(*)>1""")
        c.execute("CREATE INDEX ranking ON report_groups(redundant DESC,content_object_id)")
        c.commit()
        print("sqlite summary build seconds", round(time.perf_counter() - start, 3))
        query = """SELECT content_object_id,redundant FROM report_groups
                   ORDER BY redundant DESC,content_object_id LIMIT 500"""
        reference = run("sqlite", QUERIES["top 500"])
        reads = []
        for i in range(repeats + 1):
            start = time.perf_counter()
            rows = run("sqlite", query)
            if i:
                reads.append((time.perf_counter() - start) * 1000)
            if rows != reference:
                raise ValueError("sqlite summary mismatch")
        print("sqlite summary top 500 median ms", round(statistics.median(reads), 3))
        # Include equivalent lookup indexes on the native column store. No attached
        # point-query loop since its intended use here is bulk data transfer.
        start = time.perf_counter()
        d.execute("CREATE UNIQUE INDEX ids ON filesystem_entries(id)")
        d.execute("CREATE INDEX links ON entry_content_links(content_object_id)")
        d.execute("CHECKPOINT")
        print(
            "extra index seconds",
            round(time.perf_counter() - start, 3),
            "total bytes",
            sidecar.stat().st_size,
        )
        query, args = _member_query(AnalyserScope.for_run(1))
        times = {"sqlite": [], "native": []}
        for i in range(201):
            cid = (i * (n // 16384) // 201) * 16384 + i + 1
            results = []
            for engine in times:
                start = time.perf_counter()
                results.append(run(engine, query, (cid, *args)))
                if i:
                    times[engine].append((time.perf_counter() - start) * 1000)
            if results[0] != results[1] or len(results[0]) != 2:
                raise ValueError("lookup mismatch")
        print("lookup median ms", {k: round(statistics.median(v), 4) for k, v in times.items()})
    finally:
        d.close()
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=1000000)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--scratch", type=Path)
    args = parser.parse_args()
    if args.entries < 16384 or min(args.threads, args.repeats) < 1:
        parser.error("Use at least 16384 entries, one thread and one repeat")
    print(
        "SQLite",
        sqlite3.sqlite_version,
        "DuckDB",
        duckdb.__version__,
        "threads",
        args.threads,
        "entries",
        args.entries,
    )
    with tempfile.TemporaryDirectory(dir=args.scratch) as root:
        measure(Path(root).resolve(), args.entries, args.repeats, args.threads)
