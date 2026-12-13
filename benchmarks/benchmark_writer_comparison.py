"""PR 2 micro-benchmark: how IdentityBatch stages its rows — multi-row INSERT vs executemany.

Opt-in and standalone (the test suite never imports it). It isolates the staging step that fills the
writer's private TEMP ``identity_done`` table, using the real :class:`IdentityBatch` and the real
schema (``_STAGING_DDL``): both the chunked multi-row INSERT the writer ships with and an executemany
over the same DDL are timed and checked to stage byte-identical rows. Then the full set-based flush is
run both ways and the committed evidence is compared digest-for-digest, so a faster strategy is only
ever reported alongside proof it writes exactly the same thing.

No files are read or hashed: synthetic digests isolate the SQL cost. A disposable SQLite database is
created under ``--scratch`` (default: a temp dir removed at exit).

    PYTHONPATH=src python benchmarks/benchmark_writer_comparison.py --entries 200000 --repeat 3
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from housekeeper.core import counters
from housekeeper.core.identity_writer import _STAGING_COLUMNS, _STAGING_DDL, IdentityBatch
from housekeeper.database import Database

# Reuse the writer benchmark's inventory builder, synthetic digest, and evidence digest so both
# benchmarks measure the same schema and the same rows.
_spec = importlib.util.spec_from_file_location("idw", Path(__file__).with_name("benchmark_identity_writer.py"))
assert _spec and _spec.loader
idw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(idw)

ALGORITHM = idw.ALGORITHM
_MARKS = "(" + ",".join("?" * _STAGING_COLUMNS) + ")"


def _fill(db: Database, ids: list[int]) -> IdentityBatch:
    """An IdentityBatch holding one staged success row per entry — nothing flushed yet."""
    batch = IdentityBatch(db, ALGORITHM)
    for n, entry_id in enumerate(ids):
        full, size = idw.digest(n)
        batch.add_success(entry_id, 1, size, full, full[:16])
    return batch


def _stage_executemany(batch: IdentityBatch, conn: sqlite3.Connection) -> None:
    """The alternative staging strategy: one executemany over the writer's own DDL."""
    conn.execute(_STAGING_DDL)
    conn.execute("DELETE FROM temp.identity_done")
    conn.executemany("INSERT OR REPLACE INTO temp.identity_done VALUES " + _MARKS, batch._rows)


def _staged_digest(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT * FROM temp.identity_done ORDER BY entry_id").fetchall()
    h = hashlib.sha256()
    for row in rows:
        h.update(repr(tuple(row)).encode())
    return f"{len(rows)}:{h.hexdigest()}"


class _ExecutemanyBatch(IdentityBatch):
    """A full writer whose only change is the staging strategy, for the end-to-end evidence check."""

    def _stage(self, conn: sqlite3.Connection) -> None:
        self.rows_per_statement = max(1, min(500, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // _STAGING_COLUMNS))
        _stage_executemany(self, conn)


def _write_all(db: Database, ids: list[int], writer_cls: type[IdentityBatch]) -> None:
    batch = writer_cls(db, ALGORITHM)
    for n, entry_id in enumerate(ids):
        full, size = idw.digest(n)
        batch.add_success(entry_id, 1, size, full, full[:16])
        if batch.due():
            batch.flush()
    batch.flush()


def time_staging(db: Database, ids: list[int], repeat: int) -> dict:
    """Stage the same rows ``repeat`` times each way on one scratch connection; confirm identical rows."""
    batch = _fill(db, ids)
    conn = db.connect()
    digests: dict[str, str] = {}
    out: dict = {}
    for name, stage in (
        ("multirow", batch._stage),
        ("executemany", lambda c: _stage_executemany(batch, c)),
    ):
        times = []
        for _ in range(repeat):
            start = time.perf_counter()
            stage(conn)
            times.append(time.perf_counter() - start)
        conn.commit()
        digests[name] = _staged_digest(conn)
        out[name] = {
            "median_ms": round(statistics.median(times) * 1000, 2),
            "rows_per_second": round(len(ids) / statistics.median(times)),
        }
    conn.execute("DELETE FROM temp.identity_done")
    conn.commit()
    out["staged_identical"] = digests["multirow"] == digests["executemany"]
    return out


def end_to_end(template: Path, work: Path, ids: list[int], repeat: int) -> dict:
    """Run the full set-based flush both ways on fresh copies; the last pass is a counter diagnostic."""
    evidence: dict[str, str] = {}
    out: dict = {"multirow": {}, "executemany": {}}
    for name, writer_cls in (("multirow", IdentityBatch), ("executemany", _ExecutemanyBatch)):
        times = []
        for i in range(repeat + 1):
            target = work / f"{name}-{i}.db"
            shutil.copy(template, target)
            db = Database(target)
            db.initialize()
            if i == repeat:
                with counters.recording() as c:
                    _write_all(db, ids, writer_cls)
                out[name]["diagnostic"] = {k: int(v) for k, v in c.items() if k in ("sql_statements", "commits")}
            else:
                start = time.perf_counter()
                _write_all(db, ids, writer_cls)
                times.append(time.perf_counter() - start)
            evidence[name] = idw.evidence(db)
            db.close()
        out[name]["median_seconds"] = round(statistics.median(times), 4)
        out[name]["rows_per_second"] = round(len(ids) / statistics.median(times))
    out["evidence_identical"] = evidence["multirow"] == evidence["executemany"]
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--entries", type=int, default=100_000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scratch", type=Path, default=None)
    args = parser.parse_args()
    repeat = max(1, args.repeat)
    parent = Path(tempfile.mkdtemp(prefix="hk-wc-")) if args.scratch is None else args.scratch
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    try:
        template = work / "template.db"
        ids = idw.build(template, args.entries)
        staging_db = Database(work / "staging.db")
        staging_db.initialize()
        out = {
            "entries": args.entries,
            "staging": time_staging(staging_db, ids, repeat),
            "end_to_end": end_to_end(template, work, ids, repeat),
        }
        staging_db.close()
        print(json.dumps(out, indent=2))
        if not (out["staging"]["staged_identical"] and out["end_to_end"]["evidence_identical"]):
            raise SystemExit(1)
    finally:
        if args.scratch is None:
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    main()
