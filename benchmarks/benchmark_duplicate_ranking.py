"""Fixed top-500 duplicates page: live aggregate vs build-once stored ranking vs ranking hit.

Builds a disposable inventory (no file reads), publishes groups with the set-based publisher, then
times (a) the live aggregate the report used to run on every request, (b) the one-time ranking build,
(c) a fixed page served from the ranking index. Reports answers equal across all three.

    PYTHONPATH=src python benchmarks/benchmark_duplicate_ranking.py --entries 1000000
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import statistics
import tempfile
import time
from pathlib import Path

from housekeeper.analysers.exact_duplicates import _group_verified
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.database import Database
from housekeeper.reports import duplicate_ranking as ranking

_spec = importlib.util.spec_from_file_location("grp", Path(__file__).with_name("benchmark_group_publication.py"))
assert _spec and _spec.loader
grp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(grp)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--entries", type=int, default=200_000)
    parser.add_argument("--shape", default="pairs", choices=grp.SHAPES)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--scratch", type=Path, default=None)
    args = parser.parse_args()
    parent = Path(tempfile.mkdtemp(prefix="hk-rank-")) if args.scratch is None else args.scratch
    parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    try:
        path = work / "inv.db"
        run = grp.build(path, args.entries, args.shape)
        db = Database(path)
        db.initialize()
        _group_verified(db, AnalyserScope.for_run(run), None)
        live_sql = f"""SELECT id,full_hash,size_bytes,member_count,physical,size_bytes*(physical-1) redundant_bytes,
                              COUNT(*) OVER () total_groups,SUM(size_bytes*(physical-1)) OVER () total_bytes
                       FROM ({ranking._AGGREGATE}) ORDER BY redundant_bytes DESC,full_hash,id LIMIT 500"""
        live_times, live = [], None
        for _ in range(args.repeat):
            t = time.perf_counter()
            live = [dict(r) for r in db.fetch_all(live_sql)]
            live_times.append(time.perf_counter() - t)
        t = time.perf_counter()
        state = ranking.build_ranking(db)
        build_seconds = time.perf_counter() - t
        page_times, rows = [], None
        for _ in range(args.repeat):
            t = time.perf_counter()
            rows = ranking.page(db, ranking.current_state(db), 500)
            page_times.append(time.perf_counter() - t)
        assert live is not None and rows is not None
        same = [(r["id"], r["redundant_bytes"]) for r in live] == [(r["id"], r["redundant_bytes"]) for r in rows]
        same = same and state["total_groups"] == live[0]["total_groups"] and state["total_redundant_bytes"] == live[0]["total_bytes"]
        print(json.dumps({
            "entries": args.entries, "groups": state["total_groups"], "answers_equal": same,
            "live_aggregate_ms": round(statistics.median(live_times) * 1000, 2),
            "ranking_build_seconds": round(build_seconds, 3),
            "ranking_page_ms": round(statistics.median(page_times) * 1000, 3),
            "ranking_bytes_estimate": int(db.fetch_one("SELECT COUNT(*)*120 n FROM duplicate_ranking")["n"]),
        }, indent=2))
        db.close()
        if not same:
            raise SystemExit(1)
    finally:
        if args.scratch is None:
            shutil.rmtree(parent, ignore_errors=True)


if __name__ == "__main__":
    main()
