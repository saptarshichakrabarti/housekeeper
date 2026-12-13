"""End-to-end exact-duplicate pipeline benchmark on generated fixtures (PR 1 performance contract).

Runs scan -> identity (size funnel + full hashes) -> group publication -> report context + HTML on a
disposable fixture and workspace, timing each phase separately, and prints one JSON document.

Safety: the fixture is generated, never a user tree, and nothing is ever written to a source.
Directories this tool creates with ``tempfile.mkdtemp`` are removed at exit; a directory under a
user-supplied ``--scratch`` is created fresh, left in place, and never cleaned recursively.

Timed repetitions run with no SQLite trace callback, because tracing can change planner and backend
choices. One further *diagnostic* repetition records statement counts, commits and per-shape counters.
This tool times one fixture shape end to end; the *situational* measurements — time to first verified
group, dashboard p95, pause-to-durable-stop, workspace temp high-water, sampling vs a forced oracle,
two sources, a 1%-edit rescan, a directory rename, permission errors, a preserved-mtime rewrite and
opt-in metadata runs — live in ``benchmark_pipeline_scenarios.py`` (see ``measured_in_scenarios`` in
the output). Only HDD/NAS device trials and 100k/1M opt-in runs stay unmeasured here; they need real
hardware or a deliberate large fixture. Do not claim drive-level results from this tool on tmpfs or
warm caches.

    PYTHONPATH=src python benchmarks/benchmark_pipeline.py --shape paired --files 5000 --repeat 3
    PYTHONPATH=src python benchmarks/benchmark_pipeline.py --shape all --files 2000 --json out.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import resource
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

SHAPES = (
    "paired",  # every file has exactly one identical peer
    "unique-sizes",  # nothing shares a size: the size funnel should read zero bytes
    "same-size-unique",  # one size, all content distinct: every file is a candidate, no group
    "same-header",  # one size, identical first 4 KiB, distinct tails
    "giant-group",  # every file identical
    "empty",  # every file empty
    "hardlinks",  # groups of four names per inode
    "deep",  # paired content in 60-level folder chains
    "wide",  # paired content, one directory with every file
)


def _payload(rng: random.Random, size: int) -> bytes:
    return rng.randbytes(size) if size else b""


def generate_fixture(shape: str, root: Path, files: int, seed: int, file_bytes: int) -> int:
    """Create ``files`` regular files under ``root`` (must be new/empty). Returns files created."""
    rng = random.Random(seed)
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise SystemExit(f"fixture directory {root} is not empty; refusing to reuse it")

    def folder(i: int, depth: int = 0) -> Path:
        if shape == "wide":
            return root
        if shape == "deep":
            parts = [f"d{(i // 20) % 8}"] + [f"l{level}" for level in range(60)]
            return root.joinpath(*parts[:61])
        return root / f"dir{i // 200:05d}"

    made = 0
    if shape == "hardlinks":
        i = 0
        while made < files:
            target = folder(i)
            target.mkdir(parents=True, exist_ok=True)
            first = target / f"f{i:08d}.bin"
            first.write_bytes(_payload(rng, file_bytes + (i % 7)))
            made += 1
            for link in range(3):
                if made >= files:
                    break
                os.link(first, target / f"f{i:08d}-link{link}.bin")
                made += 1
            i += 1
        return made

    header = _payload(rng, 4096) if shape == "same-header" else b""
    pair_cache: dict[int, bytes] = {}
    for i in range(files):
        target = folder(i)
        target.mkdir(parents=True, exist_ok=True)
        if shape == "empty":
            body = b""
        elif shape == "giant-group":
            body = pair_cache.setdefault(0, _payload(rng, file_bytes))
        elif shape == "unique-sizes":
            body = _payload(rng, 1 + i)
        elif shape == "same-size-unique":
            body = _payload(rng, file_bytes)
        elif shape == "same-header":
            body = header + _payload(rng, max(file_bytes - 4096, 64))
        else:  # paired, deep, wide
            pair = i // 2
            body = pair_cache.get(pair) or _payload(random.Random(seed * 1_000_003 + pair), file_bytes + pair % 97)
            if i % 2 == 1:
                pair_cache.pop(pair, None)
            else:
                pair_cache[pair] = body
        (target / f"f{i:08d}.bin").write_bytes(body)
        made += 1
    return made


def canonical_stream(database) -> list[tuple]:
    """Sorted, ID-independent evidence rows: identity per path plus exact-group membership."""
    rows = [
        (
            "file",
            Path(r["source_root"]).name,
            r["relative_path"],
            int(r["size_bytes"] or 0),
            r["hash_algorithm"],
            r["full_hash"],
            r["hash_status"],
            r["link_status"],
        )
        for r in database.fetch_all(
            """SELECT e.source_root,e.relative_path,e.size_bytes,s.hash_algorithm,
                      co.full_hash,s.hash_status,l.link_status
               FROM filesystem_entries e
               LEFT JOIN file_signatures s ON s.entry_id=e.id
               LEFT JOIN entry_content_links l ON l.entry_id=e.id
               LEFT JOIN content_objects co ON co.id=l.content_object_id
               WHERE e.entry_type='file'"""
        )
    ]
    groups: dict[tuple, list[str]] = {}
    for r in database.fetch_all(
        """SELECT g.full_hash,g.size_bytes,e.relative_path,m.is_canonical
           FROM exact_duplicate_groups g JOIN exact_duplicate_members m ON m.group_id=g.id
           JOIN filesystem_entries e ON e.id=m.entry_id"""
    ):
        groups.setdefault((r["full_hash"], int(r["size_bytes"])), []).append(
            ("*" if r["is_canonical"] else "") + r["relative_path"]
        )
    rows.extend(("group", k[0], k[1], tuple(sorted(v))) for k, v in groups.items())
    return sorted(rows, key=repr)


def stream_digest(rows: list[tuple]) -> str:
    h = hashlib.sha256()
    for row in rows:
        h.update(repr(row).encode())
        h.update(b"\n")
    return h.hexdigest()


class _HighWater(threading.Thread):
    """Samples database and WAL file size every 25 ms; reports the maxima."""

    def __init__(self, db_path: Path) -> None:
        super().__init__(daemon=True)
        self.db_path, self.stop_event = db_path, threading.Event()
        self.db_bytes = self.wal_bytes = 0

    def run(self) -> None:
        wal = self.db_path.with_name(self.db_path.name + "-wal")
        while not self.stop_event.is_set():
            for path, attr in ((self.db_path, "db_bytes"), (wal, "wal_bytes")):
                try:
                    setattr(self, attr, max(getattr(self, attr), path.stat().st_size))
                except OSError:
                    pass
            self.stop_event.wait(0.025)

    def finish(self) -> None:
        self.stop_event.set()
        self.join()


def _rss() -> int:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(peak if sys.platform == "darwin" else peak * 1024)


def run_once(
    fixture: Path,
    workspace: Path,
    threads: int,
    diagnostic: bool,
    rescan: bool,
    dump: Path | None,
    sample: bool = False,
) -> dict[str, Any]:
    from housekeeper.analysers.exact_duplicates import _ensure_candidate_links, _group_verified
    from housekeeper.analysers.scope import AnalyserScope
    from housekeeper.config import load_config
    from housekeeper.core import counters
    from housekeeper.database import Database
    from housekeeper.reports.contexts import build_duplicates_context
    from housekeeper.reports.generator import render_template
    from housekeeper.scanner import DriveScanner

    config = load_config(workspace_override=workspace)
    if threads > 0:
        config.data["performance"]["overrides"] = {"full_hash_workers": threads}
    if sample:
        config.section("hashing")["sample_elimination"]["enabled"] = True
    database = Database(config.database_path)
    database.initialize()
    sampler = _HighWater(config.database_path)
    sampler.start()
    patterns = {
        "content_id_selects": "FROM content_objects WHERE hash_algorithm",
        "content_inserts": "INTO content_objects",
        "link_writes": "INTO entry_content_links",
        "signature_writes": "INTO file_signatures",
    }
    phases: dict[str, dict[str, Any]] = {}

    def phase(name: str, fn):
        before_rss = _rss()
        if diagnostic:
            with counters.recording(patterns) as counted:
                started = time.perf_counter()
                result = fn()
                seconds = time.perf_counter() - started
            info = {k: int(v) for k, v in counted.items() if not k.startswith("stage_ms")}
        else:
            started = time.perf_counter()
            result = fn()
            seconds = time.perf_counter() - started
            info = {}
        phases[name] = {
            "seconds": round(seconds, 4),
            "rss_growth_bytes": max(0, _rss() - before_rss),
            **({"diagnostic": info} if info else {}),
        }
        return result

    scanner = DriveScanner(database, config)
    scanned = phase("scan", lambda: scanner.scan(fixture, incremental=False))
    run_id = scanner.last_run_id
    assert run_id is not None
    scope = AnalyserScope.for_run(run_id)
    identity = phase("identity", lambda: _ensure_candidate_links(database, config, scope, allow_sampling=sample))
    phase("group_publication", lambda: _group_verified(database, scope, None))
    context = phase(
        "report_context", lambda: build_duplicates_context(database, config, scan_run_id=None)
    )
    html_target = workspace / "bench-report.html"
    phase("report_html", lambda: render_template("exact_duplicates.html.j2", dict(context, standalone=False), html_target))
    if rescan:
        rescan_scanner = DriveScanner(database, config)
        phase("unchanged_rescan", lambda: rescan_scanner.scan(fixture, incremental=True))
        phase(
            "unchanged_identity",
            lambda: _ensure_candidate_links(database, config, AnalyserScope.for_run(rescan_scanner.last_run_id)),
        )

    rows = canonical_stream(database)
    if dump:
        dump.write_text("\n".join(repr(r) for r in rows) + "\n", encoding="utf-8")
    sampler.finish()
    files = int(scanned["files"])
    committed = identity["hashed"] + identity["reused"]
    identity_seconds = phases["identity"]["seconds"] or 1e-9
    database.close()
    return {
        "phases": phases,
        "files": files,
        "identity": {
            **identity,
            "committed_files_per_second": round(committed / identity_seconds, 1),
        },
        "scan_files_per_second": round(files / (phases["scan"]["seconds"] or 1e-9), 1),
        "duplicate_groups": context["total_groups"],
        "redundant_bytes": context["total_redundant_bytes"],
        "db_high_water_bytes": sampler.db_bytes,
        "wal_high_water_bytes": sampler.wal_bytes,
        "peak_rss_bytes": _rss(),
        "parity_digest": stream_digest(rows),
        # Sample-eliminated files intentionally have no full digest, so compare exact groups alone
        # against a forced full-hash run when sampling is enabled.
        "groups_digest": stream_digest([r for r in rows if r[0] == "group"]),
        "parity_rows": len(rows),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--shape", default="paired", help=f"one of {', '.join(SHAPES)}, a comma list, or 'all'")
    parser.add_argument("--files", type=int, default=2000)
    parser.add_argument("--file-bytes", type=int, default=2048)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--threads", type=int, default=0, help="full_hash_workers override; 0 keeps the profile")
    parser.add_argument("--backend", choices=("auto", "python", "native"), default="auto")
    parser.add_argument("--identity-writer", choices=("default", "reference", "batch"), default="default")
    parser.add_argument("--group-builder", choices=("default", "reference", "set"), default="default")
    parser.add_argument("--sample-elimination", action="store_true", help="enable the experimental sample planner")
    parser.add_argument("--repeat", type=int, default=3, help="timed repetitions (median reported)")
    parser.add_argument("--no-diagnostic", action="store_true", help="skip the traced diagnostic repetition")
    parser.add_argument("--rescan", action="store_true", help="also time an unchanged incremental rescan")
    parser.add_argument("--scratch", type=Path, default=None, help="parent for fixtures/workspaces (default: temp dir)")
    parser.add_argument("--json", type=Path, default=None, help="write the result document here")
    parser.add_argument("--dump-canonical", type=Path, default=None, help="write the canonical evidence stream (last run)")
    parser.add_argument("--expect-digest", default=None, help="exit 1 unless the parity digest matches (single shape)")
    args = parser.parse_args()

    if args.backend == "python":
        os.environ["HOUSEKEEPER_CORE"] = "/nonexistent/housekeeper-core"
    if args.identity_writer != "default":
        os.environ["HOUSEKEEPER_IDENTITY_WRITER"] = args.identity_writer
    if args.group_builder == "reference":
        os.environ["HOUSEKEEPER_GROUP_BUILDER"] = "reference"
    from housekeeper.acceleration.capability_detection import detect_backend

    backend = type(detect_backend()).__name__
    if args.backend == "native" and backend == "PythonBackend":
        raise SystemExit("--backend native requested but no housekeeper-core executable was found")

    owns_scratch = args.scratch is None
    scratch_parent = Path(tempfile.mkdtemp(prefix="hk-bench-")) if owns_scratch else args.scratch.resolve()
    scratch_parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="run-", dir=scratch_parent))
    shapes = SHAPES if args.shape == "all" else tuple(s.strip() for s in args.shape.split(","))
    for shape in shapes:
        if shape not in SHAPES:
            raise SystemExit(f"unknown shape {shape!r}")

    document: dict[str, Any] = {
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
            "scratch": str(scratch),
            "scratch_fs_note": "tmpfs/warm cache results are not device results",
            "backend": backend,
            "identity_writer": args.identity_writer,
            "group_builder": args.group_builder,
        },
        "config": {k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()},
        "measured_in_scenarios": {
            "file": "benchmarks/benchmark_pipeline_scenarios.py",
            "measurements": [
                "time_to_first_verified_group",
                "dashboard_p95",
                "pause_to_durable_stop",
                "temp_high_water",
                "sample_vs_forced_oracle",
                "two_sources",
                "one_percent_edits",
                "directory_rename",
                "permission_errors",
                "preserved_mtime",
                "opt_in_metadata_runs",
            ],
        },
        # Genuinely unmeasured anywhere cheap: these need real hardware or a deliberate large corpus.
        "not_measured": [
            "hdd_nas_device_trials",
            "opt_in_runs_at_100k_1m_objects",
        ],
        "shapes": {},
    }
    failed = False
    try:
        for shape in shapes:
            fixture = scratch / f"fixture-{shape}"
            created = generate_fixture(shape, fixture, args.files, args.seed, args.file_bytes)
            fixture_bytes = sum(p.stat().st_size for p in fixture.rglob("*") if p.is_file())
            runs: list[dict[str, Any]] = []
            plan = [(i, False) for i in range(args.repeat)] + ([] if args.no_diagnostic else [(args.repeat, True)])
            for index, diagnostic in plan:
                workspace = scratch / f"ws-{shape}-{index}"
                workspace.mkdir()
                last = index == plan[-1][0]
                runs.append(
                    run_once(fixture, workspace, args.threads, diagnostic, args.rescan, args.dump_canonical if last else None, args.sample_elimination)
                    | {"diagnostic_run": diagnostic}
                )
            timed = [r for r in runs if not r["diagnostic_run"]]
            digests = {r["parity_digest"] for r in runs}
            summary: dict[str, Any] = {
                "files_created": created,
                "fixture_bytes": fixture_bytes,
                "parity_digest": runs[0]["parity_digest"],
                "groups_digest": runs[0]["groups_digest"],
                "parity_stable_across_runs": len(digests) == 1,
                "median_seconds": {
                    name: round(statistics.median(r["phases"][name]["seconds"] for r in timed), 4)
                    for name in timed[0]["phases"]
                }
                if timed
                else {},
                "median_identity_committed_files_per_second": round(
                    statistics.median(r["identity"]["committed_files_per_second"] for r in timed), 1
                )
                if timed
                else None,
                "identity_counts": runs[0]["identity"],
                "duplicate_groups": runs[0]["duplicate_groups"],
                "redundant_bytes": runs[0]["redundant_bytes"],
                "max_db_high_water_bytes": max(r["db_high_water_bytes"] for r in runs),
                "max_wal_high_water_bytes": max(r["wal_high_water_bytes"] for r in runs),
                "peak_rss_bytes": max(r["peak_rss_bytes"] for r in runs),
                "runs": runs,
            }
            if args.expect_digest and summary["parity_digest"] != args.expect_digest:
                failed = True
                summary["parity_mismatch"] = True
            document["shapes"][shape] = summary
            shutil.rmtree(fixture) if owns_scratch else None
    finally:
        if owns_scratch:
            shutil.rmtree(scratch_parent, ignore_errors=True)

    text = json.dumps(document, indent=2, default=str)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    brief = {
        shape: {
            "files": s["files_created"],
            "median_seconds": s["median_seconds"],
            "identity_files_per_s": s["median_identity_committed_files_per_second"],
            "groups": s["duplicate_groups"],
            "digest": s["parity_digest"][:16],
            "diag": next((r["phases"]["identity"].get("diagnostic") for r in s["runs"] if r["diagnostic_run"]), None),
        }
        for shape, s in document["shapes"].items()
    }
    print(json.dumps(brief, indent=2, default=str))
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
