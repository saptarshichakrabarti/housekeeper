# Benchmarks

Benchmarks are intentionally local and synthetic. `benchmark_scan.py` measures traversal of a generated fixture; database and graph measurements should use copied databases, never mounted external drives. `generate_metadata_database.py --entries 1000000` produces a million-entry metadata corpus without generating a million real files, then `benchmark_database.py`, `benchmark_dashboard_queries.py`, and `benchmark_graph_projection.py` exercise bounded queries.

Record Python version, platform, storage profile, entry count, database/WAL sizes, commit, and command line with each run. CI smoke tests should assert query shape (keyset pagination and bounded graph limits); performance gates should compare against an explicitly recorded baseline on the same runner and fail only on an agreed relative regression, not a fixed wall-clock value. Local tmpfs or warm-cache timings are observations, not drive-level speedups.

## Pipeline, scenario, and subsystem harnesses

All harnesses below generate disposable fixtures and workspaces (never touching a user tree). When `--scratch` is supplied, they create a fresh subdirectory under it and never recursively delete the user-supplied directory.

- **Single-shape pipeline** (`benchmark_pipeline.py`): runs scan, identity, group publication, report context, and HTML generation over generated shapes (`paired`, `unique-sizes`, `same-size-unique`, `same-header`, `giant-group`, `empty`, `hardlinks`, `deep`, `wide`) with untraced timed repeats plus an optional diagnostic repeat:

  ```bash
  PYTHONPATH=src python benchmarks/benchmark_pipeline.py --shape paired --files 5000 --repeat 3
  PYTHONPATH=src python benchmarks/benchmark_pipeline.py --shape all --files 2000 --json out.json
  ```

- **Situational scenarios** (`benchmark_pipeline_scenarios.py`): exercises time to first verified group, dashboard read-path percentiles (`dashboard_p95`), pause-to-durable-stop latency, workspace high-water mark, sampling vs. a forced full-hash oracle, two sources, 1%-edit rescan, directory rename, permission errors, preserved-mtime rewrite, and opt-in metadata runs:

  ```bash
  PYTHONPATH=src python benchmarks/benchmark_pipeline_scenarios.py --scenario all
  PYTHONPATH=src python benchmarks/benchmark_pipeline_scenarios.py --scenario dashboard_p95 --json out.json
  ```

- **Delta walk scale** (`benchmark_delta_walk.py`): stages synthetic inventories into `filesystem_entries` and folds 10 generations through `delta_scan` (baseline, unchanged rescans, churn, removals, renames, unreadable subtree, recovery, interrupted promotion):

  ```bash
  PYTHONPATH=src python benchmarks/benchmark_delta_walk.py --entries 10000 100000 --scratch /path/to/scratch
  ```

- **Focused subsystem harnesses**: `benchmark_identity_writer.py`, `benchmark_group_publication.py`, `benchmark_duplicate_ranking.py`, and `benchmark_directory_rollup.py` compare optimised paths against their retained reference implementations on synthetic corpora.

**Still unmeasured (deferred / Priority 5):** real HDD/NAS device trials (including rotational sampling and native walk hot-unplug trials) and 100k/1M opt-in pipeline runs require dedicated hardware or large scratch volumes and are not faked in default synthetic runs.

## Recorded baseline and regression comparison

`baseline.json` is a committed, machine-readable baseline produced by `src/housekeeper/benchmarking.py` over three deterministic profiles (`small`/`medium`/`large`). It separates two kinds of measurement so the guard is meaningful across machines:

- **Counts** (files, directories, content objects, exact-duplicate groups) are deterministic and platform-independent. Any drift is treated as a *correctness* regression and always fails a comparison.
- **Timings** are stamped with the recording machine's environment fingerprint (Python version, implementation, system, machine). They are compared only when the current runner matches that fingerprint; on a different runner the timing check is reported as *skipped*, never failed.

Commands:

- `housekeeper benchmark baseline [--baseline PATH]` — run the suite and write/refresh the baseline artifact (defaults to `benchmarks/baseline.json`). Regenerate this whenever the deterministic corpus or the recorded metrics intentionally change.
- `housekeeper benchmark compare [--baseline PATH] [--tolerance F]` — run the suite and diff it against the baseline. Exits non-zero on any count drift, or on a same-runner timing regression beyond `--tolerance` (default `0.5`, i.e. 50% slower). Prints the full diff as JSON.

The suite always runs against a throwaway temporary workspace, so it never touches a real inventory database. `tests/test_benchmark_baseline.py` asserts the counts are reproducible and that the committed baseline still matches a fresh run.
