"""Reproduce the large-drive inventory query comparison.

Run with PYTHONPATH=src python benchmarks/benchmark_inventory_queries.py --entries 1000000.
Only a disposable SQLite database is written. No files are scanned or hashed. The baseline
SQL mirrors the single-run queries at 547fecc, so it remains a baseline after refactoring.
"""

import argparse
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from generate_metadata_database import _insert_snapshot

from housekeeper.analysers.exact_duplicates import _member_query
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.core.identity import stream_identity_candidates
from housekeeper.database import Database

PAGE_SIZE = 5000
FIELDS = "e.id,e.scan_run_id,e.absolute_path,e.suffix,e.size_bytes,e.device_id,e.inode_or_file_id,e.nlink"
KEY = "COALESCE(e.device_id,-1),COALESCE(e.inode_or_file_id,-1),e.id"
BASE_PAGE = f"""SELECT {FIELDS}
    FROM filesystem_entries e LEFT JOIN entry_content_links l ON l.entry_id=e.id
    WHERE e.entry_type='file' AND l.entry_id IS NULL AND e.id IN ({{scope}})
    AND ({KEY}) > (?,?,?) ORDER BY {KEY} LIMIT ?"""
QUEUED_PAGE = f"""SELECT {FIELDS}
    FROM work w JOIN filesystem_entries e ON e.id=w.entry
    WHERE (w.device,w.inode,w.entry) > (?,?,?)
    ORDER BY w.device,w.inode,w.entry LIMIT ?"""
MEMBERS = """SELECT e.id,e.absolute_path
    FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
    WHERE l.content_object_id=? AND l.link_status='VERIFIED' AND e.entry_type='file'
    AND {predicate} ORDER BY length(e.absolute_path),lower(e.absolute_path),e.id"""


def compare(conn, task, baseline, alternative, cases):
    timings = {"baseline": [], "alternative": []}
    for i, (first, second) in enumerate(cases):
        outputs = {}
        variants = [("baseline", baseline, first), ("alternative", alternative, second)]
        if i % 2:
            variants.reverse()
        for label, sql, args in variants:
            if i == 0:
                plan = conn.execute("EXPLAIN QUERY PLAN " + sql, args)
                print(task, label, [r[3] for r in plan])
            start = time.perf_counter()
            outputs[label] = conn.execute(sql, args).fetchall()
            timings[label].append((time.perf_counter() - start) * 1000)
        if not outputs["baseline"] or outputs["baseline"] != outputs["alternative"]:
            raise ValueError(f"{task} case {i} returned missing or different rows")
    for label, values in timings.items():
        print(
            task,
            label,
            "ms",
            [round(v, 3) for v in values],
            "median",
            round(statistics.median(values), 3),
        )


def benchmark(db, n):
    db.initialize()
    c = db.connect()
    source = c.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES('test','test','/synthetic') RETURNING id"
    ).fetchone()[0]
    run = db.create_scan_run("/synthetic", "test", "benchmark")
    _insert_snapshot(db, run, source, n, 10000)
    c.execute("UPDATE source_roots SET latest_complete_scan_run_id=?", (run,))
    c.execute("UPDATE scan_runs SET status='COMPLETE'")
    db.refresh_current_inventory_views()
    c.execute("ANALYZE")
    c.commit()
    scope, params = AnalyserScope.for_run(run).entry_id_sql()

    # Exercise the production reader end to end, including planning the queue.
    start = time.perf_counter()
    candidates = stream_identity_candidates(
        db,
        "SELECT id,device_id,inode_or_file_id FROM filesystem_entries WHERE scan_run_id=?",
        (run,),
    )
    count = 0
    for count, row in enumerate(candidates, 1):
        assert row["id"] == count, "missing or repeated synthetic identity"
        if count == 1:
            print("production first page seconds", round(time.perf_counter() - start, 3))
    assert count == n
    print("production stream seconds", round(time.perf_counter() - start, 3))

    # Build once. This ordinary table lives on disk and is visible to the independent reader.
    start = time.perf_counter()
    c.execute("""CREATE TABLE work(device INTEGER, inode INTEGER, entry INTEGER,
                 PRIMARY KEY(device,inode,entry)) WITHOUT ROWID""")
    c.execute(
        f"""INSERT INTO work SELECT {KEY} FROM filesystem_entries e
                  LEFT JOIN entry_content_links l ON l.entry_id=e.id
                  WHERE e.entry_type='file' AND l.entry_id IS NULL AND e.scan_run_id=?""",
        (run,),
    )
    c.execute("ANALYZE work")
    c.commit()
    print("work build seconds", round(time.perf_counter() - start, 3))
    try:
        print(
            "work bytes",
            c.execute("SELECT SUM(pgsize) FROM dbstat WHERE name='work'").fetchone()[0],
        )
    except sqlite3.OperationalError:
        print("dbstat unavailable")
    pages = []
    for pct in (10, 30, 50, 70, 90):
        offset = n * pct // 100
        boundary = (64, 99999 + offset, offset, PAGE_SIZE)
        pages.append(((*params, *boundary), boundary))
    with db.read_connection() as reader:
        compare(reader, "page", BASE_PAGE.format(scope=scope), QUEUED_PAGE, pages)
    c.execute("DROP TABLE work")

    # The generator repeats file sizes every 8192 entries. Pair adjacent blocks of that size.
    c.execute("""INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes)
                 SELECT id,'sha256',printf('%064x',id),size_bytes
                 FROM filesystem_entries WHERE (id-1)%16384<8192""")
    c.execute("""INSERT INTO entry_content_links(entry_id,content_object_id,link_status,
                 size_verified,hash_verified)
                 SELECT id,CASE WHEN (id-1)%16384<8192 THEN id ELSE id-8192 END,'VERIFIED',1,1
                 FROM filesystem_entries""")
    c.execute("ANALYZE")
    c.commit()
    ids = [1 + (n // 16384 - 1) * i // 4 * 16384 + i for i in range(5)]
    direct, direct_params = _member_query(AnalyserScope.for_run(run))
    compare(
        c,
        "members",
        MEMBERS.format(predicate=f"e.id IN ({scope})"),
        direct,
        [((cid, *params), (cid, *direct_params)) for cid in ids],
    )
    elapsed = []
    for i in range(1000):
        cid = (i * (n // 16384) // 1000) * 16384 + i + 1
        start = time.perf_counter()
        assert len(c.execute(direct, (cid, *direct_params)).fetchall()) == 2
        elapsed.append((time.perf_counter() - start) * 1000)
    print("production members median ms over 1000 pairs", round(statistics.median(elapsed), 3))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entries", type=int, default=100_000)
    args = parser.parse_args()
    if args.entries < 50_000:
        parser.error("use at least 50000 entries to fit the last page")
    print("SQLite", sqlite3.sqlite_version)
    with tempfile.TemporaryDirectory() as directory:
        database = Database(Path(directory) / "inventory.sqlite")
        try:
            benchmark(database, args.entries)
        finally:
            database.close()
