# housekeeper

`housekeeper` creates a factual, resumable SQLite inventory of a messy backup drive and produces conservative review recommendations. It never permanently deletes files. The only mutating operation is moving individually approved manifest rows into an external review folder; every move is hashed, recorded, and restorable.

Scanning is read-only, does not follow symbolic links by default, never executes content, and treats errors and unsupported formats conservatively. Exact duplicates require verified cryptographic hashes — BLAKE3 for new workspaces, SHA-256 for ones already inventoried with it — and retain a deterministic canonical copy. Similarity is never proof of disposability. Movement requires an explicit edited manifest, revalidates size and hash immediately beforehand, refuses collisions and nested source/review roots, verifies the destination, then removes the source only after a verified copy. There is no delete or purge command.

Primarily vibe-coded. Improvements are welcome.

## Find exact copies on one large drive

Keep the workspace on a separate local SSD with room for the inventory and temporary SQLite files.

```bash
housekeeper --workspace /local-ssd/hk find-duplicates /mnt/drive
housekeeper --workspace /local-ssd/hk find-duplicates /mnt/drive --verify --json --no-reports
housekeeper --workspace /local-ssd/hk find-duplicates /mnt/drive --progressive
housekeeper --workspace /local-ssd/hk find-duplicates /mnt/drive --sample-elimination
```

This updates the drive's inventory and hashes files whose size occurs more than once on that
drive. It skips document, image and similarity analysis. The first command prints a summary
and the path to a standalone HTML report. Add `--json` for scripts, `--no-reports` for totals
only, `--progressive` to stream provisional verified-duplicate JSONL events (`provisional_started`,
`first_verified_group`, `size_cohort_verified`, `provisional_complete`) on `stderr` while hashing
(informational only; never writes durable groups or authorizes moves/decisions; leaves `stdout`
unchanged), or `--sample-elimination` (experimental, ignored with `--verify`) to skip full reads
for large same-size files whose small samples are all distinct. Exit code 2 signals partial
results from scan or hash errors.

* Repeat scans reuse hashes when the file identity, size, modification time and change time match.
  Older inventories without nanosecond timestamps need one refresh. Some filesystems expose coarse
  timestamps or report creation time in place of change time. Use `--verify` to reread all size
  candidates even when the metadata matches. Hard-linked paths can still share one read.
* The totals cover the whole scan. HTML shows up to 500 groups and 100 paths per group.
  The redundant byte estimate counts a shared inode once. Sparse allocation, compression,
  shared blocks and other links can all affect the actual space recovered.
* This search writes no review decisions or canonical choices. For a review manifest, run
  `quickstart` or the separate analysis and classification steps below on the current inventory.

## Quickstart (one command)

The fastest way to point the tool at a drive and get a full picture. This is entirely read-only —
it scans, analyses, classifies, and writes reports; it never moves or deletes anything.

```bash
make install                       # create .venv and install with all optional features
make quickstart SOURCE=/mnt/drive  # scan + analyse + classify + reports, then print a summary
make dashboard                     # browse results locally (loopback only)
```

Without `make`, the same thing:

```bash
pip install -e '.[dashboard]'
housekeeper quickstart /mnt/drive        # add --no-reports to skip HTML, --json for machine output
housekeeper dashboard
```

Published platform wheels include the Rust hashing core. Source installs build it when Cargo is
available and otherwise install the Python fallback, so acceleration is never an installation
requirement.

`quickstart` runs every step inside a durable, pausable job and is safe to re-run — each run reports
the current snapshot of the drive. A re-run is **incremental**: stages whose inputs (snapshot
content, configuration, code) are unchanged since a completed *stage* are reused instead of
recomputed, and the summary names every stage it skipped and why. Because the check is per stage, a
re-run after an interrupted one continues where it stopped instead of starting over. `report all` on an
untouched workspace likewise writes nothing. `--full` forces every stage and every report to run
again; `incremental.reuse_unchanged_stages: false` makes that the default.

Three read-only questions the tool can answer directly:

```bash
housekeeper changes                      # what changed since the previous scan (also: report changes)
housekeeper coverage 2 --against 1       # is drive 2's content verified present on drive 1?
housekeeper schedule /mnt/drive --weekly # print a systemd timer (or --format cron|windows) — installs nothing
```

`coverage` reports "verified present elsewhere", never "safe to delete", and counts files with no
verified hash as *unknown* rather than covered. `schedule` prints scheduler text for you to install;
housekeeper never runs resident and never talks to the network — set `notifications.command` to have
the scheduled run pipe its digest into `notify-send`, `mail`, or a webhook of your choosing. It deliberately stops short of any movement: staging approved
files into a review folder remains the separate, explicit, manifest-verified flow shown below.
Run `make help` to see all targets (`install-dev`, `check`, `test`, `lint`, `typecheck`,
`benchmark`, `clean`).

## Install and synthetic workflow

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,analysis]"
housekeeper init-workspace
python scripts/create_test_fixture.py --output /tmp/housekeeper-fixture --clean
housekeeper scan /tmp/housekeeper-fixture
housekeeper analyse exact-duplicates
housekeeper classify
housekeeper report all
housekeeper export-review --output workspace/manifests/review_candidates.csv
housekeeper validate-manifest workspace/manifests/review_candidates.csv
housekeeper move-to-review workspace/manifests/review_candidates.csv /tmp/drive-review --dry-run
housekeeper move-to-review workspace/manifests/review_candidates.csv /tmp/drive-review --yes
```

Edit `approved` to `true` only after manual review. Keep the database and review root off the source drive, and back up the database before long runs. `--yes` is required for an actual move or restore; destination collisions are refused. Reports are static HTML containing paths and metadata, so protect the workspace. Optional archive/document/image/media/project analysers are bounded and conservative: no macros are executed, no archives are extracted, no OCR or embeddings are run, and similarity never becomes an automatic movement recommendation.

### Move and restore safeguards

Export a fresh manifest after a rescan or a change to the canonical copy. Only current files with
matching review classifications and verified content links can move. A duplicate needs an
independent surviving copy that Housekeeper can rehash. Hard-linked sources and paths through
symlinks are refused. Keep both trees idle during a transfer.

Move and restore require POSIX directory handles, no-follow opens, directory sync and a destination
that supports hard links for exclusive publication. Windows and some removable filesystems cannot
perform these transfers. Dry runs cannot prove destination support. The copy preserves file bytes,
ordinary permission bits and timestamps, plus Linux user attributes and access ACLs where available.
Do not rely on it for ownership, alternate streams or platform-specific metadata.

`move-to-review` prints the transaction JSONL path in the `manifests` directory beside the database.
Each completed transfer is logged immediately. Exit code 2 flags transfers that need attention.
If interrupted, compare the transaction log with `move_transactions` in the workspace before
retrying. A `PREPARED` row means a destination was published and source removal may be incomplete.
Check both paths before taking action. Automatic recovery of an interrupted transfer is pending.

Run `pytest`, `ruff check .`, and `mypy src`. Python 3.11+ is supported on Linux, macOS, and Windows where filesystem permissions and mount behavior allow it. Estimated reviewable bytes are not guaranteed reclaimable space.

**Upgrading from an earlier version: read [CHANGELOG.md](CHANGELOG.md) first.** The schema migrates automatically, but an unknown configuration key is now a startup error and twenty-one settings that never did anything were removed. [docs/performance.md](docs/performance.md) records what the performance work achieved, how it was measured, and which designs were closed by measurement rather than built.

## Second-generation platform

Known sources are scanned incrementally by default. Verified full hashes are deduplicated into content objects, and analyser artifacts are reused only when content identity, analyser version, and configuration fingerprint match.

```bash
housekeeper sources list
housekeeper scan /path/to/source --incremental
housekeeper diff 1 2
housekeeper analyse all --changed-only
housekeeper jobs list
housekeeper database migrate --dry-run
housekeeper database backup workspace/backups/inventory.sqlite
housekeeper database purge --yes   # start over: drops every run, all derived analysis, all reports
housekeeper graph build universe
housekeeper benchmark scan /tmp/synthetic-fixture
```

Create a persistent review session, record decisions, and export an immutable, hash-backed manifest. The dashboard can record decisions and inspect manifest status but cannot move files:

```bash
housekeeper review create "April review"
housekeeper review decision SESSION_ID ENTRY ENTRY_ID MARK_KEEP
housekeeper review export SESSION_ID --output workspace/manifests/april.jsonl --format jsonl
housekeeper review validate SESSION_ID
housekeeper validate-manifest workspace/manifests/april.jsonl
housekeeper dashboard --no-open-browser
```

Install the optional local dashboard with `pip install -e '.[dashboard]'`. It binds to loopback, serves local assets only, escapes filenames, enforces bounded pagination/graph requests, and requires CSRF tokens for state-changing decisions. It never exposes arbitrary SQL, paths, file contents, or movement endpoints. See `docs/architecture.md`, `docs/dashboard.md`, `docs/graph_model.md`, `docs/performance.md`, and — for pointing the tool at terabyte drives and multi-day scans — `docs/long_runs.md`.

The dashboard graph is rendered solely with the vendored Cytoscape.js distribution at `/static/vendor/cytoscape.min.js`; no CDN or Node.js runtime is required. Local declarative fragment refreshes keep job tables current without exposing a remote dependency. The standard installation includes conservative DOCX, XLSX, PPTX, PDF, image, and archive metadata/text extraction. Parser failures remain protected artifacts.

### Dashboard and GUI navigation

`housekeeper dashboard` and `housekeeper gui` organize views into top-level navigation groups: **Overview** (`/`), **Find savings** (Guided duplicate review `/wizard`, All duplicate groups `/duplicates`, plus Advanced options: Advanced duplicates `/advanced-duplicates`, Chunk overlap `/chunk-overlap`), **Review** (`/review`), **Explore** (Documents, Images, Projects, Events, Derivations, Backups, Record series, Preservation, Treemap), **Activity** (`/activity`), **More** (Coverage, Graph, Learning, Manifests, plus Diagnostics: Pipeline stages and Analysis errors), and a **Scan & analyse** action (`/control`, hidden in `--read-only`). Navigation badges read cached materialized summaries and active job probes and are omitted whenever stale or unverifiable.

The **Scan & analyse** page (`/control`) offers four one-click actions — **Inventory** (scan a drive), **Exact copies** (verified byte-identical duplicate groups), **Compare drives** (directory-overlap analysis), and **Deep analysis** (every analyser in one pausable pass) — with the three analysis actions disabled until a completed inventory exists. Each source row shows honest live progress (processed counts, rate, and completion where a total is known) and offers a scoped **Retry** button for its latest interrupted or failed run. Analytical actions never authorize movement.

## Opt-in incremental, scheduling, and inspection controls

Several acceleration and change-proportional features are integrated behind conservative, opt-in configuration keys. **Legacy full snapshots in `filesystem_entries` are always written and remain authoritative by default** — there is no default cutover. Unknown config keys are startup errors, and `incremental.delta_enabled`, `incremental.native_walk`, `incremental.journal_enabled`, and `incremental.reuse_unchanged_inventory` require strict YAML booleans (`true`/`false`, unquoted).

```yaml
incremental:
  delta_enabled: false          # opt-in sidecar (<database>.delta); legacy remains authoritative
  native_walk: false            # opt-in streamed native readdir names; falls back to os.scandir
  journal_enabled: false        # opt-in directory narrowing; falls back to full metadata walk
  reuse_unchanged_inventory: false  # opt-in; a provably unchanged rescan reuses the prior run verbatim

hashing:
  io_scheduler:
    enabled: "auto"             # "auto"/true enables per-device admission; false = pass-through
    max_inflight_bytes: 536870912  # 512 MiB per-device byte budget (0 = unbounded)
    max_readers: 0              # 0 = profile full_hash_workers; hdd/network always pinned to 1
  sample_elimination:
    enabled: false              # off by default; standalone find-duplicates only (never --verify)
    auto_enable_storage_classes: []  # opt-in solid-state auto-enable: ["ssd"], ["nvme"], or both

directory_overlap:
  rollup_spill_threshold: null  # null = auto (50,000,000 files), 0 = disable spill, >0 = file cutoff
```

Concrete CLI examples:

```bash
housekeeper --config config.yaml scan /mnt/drive --incremental
housekeeper --config config.yaml inventory                  # streams latest COMPLETE run as JSONL
housekeeper --config config.yaml inventory 4 --force-legacy # bypass sidecar reader for run 4
HOUSEKEEPER_CHANGE_FEED=/path/to/feed.hkfeed housekeeper --config config.yaml scan /mnt/drive --incremental
housekeeper watch /mnt/drive                                # optional foreground change-watch daemon (Linux)
```

- **Delta sidecar & current latest reader (`incremental.delta_enabled`)**: When `true`, completed scans are additionally folded after commit into `<database>.delta` (`housekeeper.delta.live`); shadow errors are isolated and cannot affect the scan or legacy inventory. `housekeeper inventory [RUN_ID]` uses the live sidecar reader only when the run is `COMPLETE`, still the source's current run, has a matching durable run identity, random fold marker (`hk_live_run_marker`), sidecar pointer/revision, complete subtree coverage, and verified parity digest — otherwise it fails closed to legacy `filesystem_entries`. `--force-legacy` bypasses the sidecar for one command, and setting `incremental.delta_enabled: false` is an immediate, data-preserving opt-out with no migration required. `DeltaStore.recover()` cleans abandoned staging generations and `DeltaStore.rollback_to()` restores an earlier promoted generation.
- **Native directory enumeration (`incremental.native_walk`)**: Streams directory entry names in 2,048-entry chunks from the native core (`readdir_open`/`readdir_next`/`readdir_close`, hex-encoded raw bytes for non-UTF-8 fidelity) while still calling `lstat` per entry. Automatically falls back to `os.scandir` if the native core is unavailable or lacks readdir support.
- **Journal-assisted narrowing (`incremental.journal_enabled`)**: Narrows which directories a non-resuming rescan visits; untouched entries are copied forward from the previous `COMPLETE` run so the new run still produces a full legacy inventory, and verification is never skipped. Any doubt — `--force-rehash`, config change, resume, missing baseline, volume mismatch, or `JournalGap` — falls back to a full metadata walk.
  - **Linux watcher & process limitations**: On Linux, the built-in `InotifyJournal` watches directories in-process via `ctypes` libc (`IN_DONT_FOLLOW`, no privilege). Coverage lasts **only for one running process** (cursors carry a random per-session token, so separate CLI invocations fall back to a full walk) and falls back to a full walk on `IN_Q_OVERFLOW`, unmounts, any directory rename/move, watch-limit (`max_user_watches`) or permission failures, or non-Linux platforms (`NullJournal`).
  - **External feed trust requirements**: Point `HOUSEKEEPER_CHANGE_FEED` at a UTF-8 append-only `HKFEED1` file (`HKFEED1 root=<abs-root> volume=<volume-id> epoch=<token> base=<n>` followed by `<seq>\t<relative/dir>`). It survives restarts only when header root, volume ID, epoch, contiguous sequences from `base + 1`, cursor bounds, and safe relative paths (no leading `/` or `..`) all validate; any violation fails closed to a full walk.
  - **Shared cross-process watcher (`housekeeper watch ROOT`)**: An optional foreground Linux daemon that holds one `InotifyJournal` for a tree and serves it over a user-private Unix socket, so other CLI invocations (a scan from a different shell, a scheduled run) can share its continuous `inotify` coverage instead of each starting a fresh single-process session. Nothing is installed or backgrounded, no privilege is involved, and it stops on Ctrl-C; a downtime gap (daemon restart, new session token) turns a stored cursor into a gap so the next scan is a full walk. Still fails closed exactly like the in-process journal.
- **Reuse an unchanged inventory (`incremental.reuse_unchanged_inventory`)**: When `true`, a non-resuming, non-forced incremental rescan that is proven metadata-identical to the last completed, fully healthy run reuses that run verbatim — **no new scan run id is allocated and no `filesystem_entries` rows are written** — instead of copying the whole inventory forward only to classify it UNCHANGED. "Proven" means either a trusted change journal reports zero affected directories since the run's cursor, or a bounded streaming re-`stat` of every entry (O(N) stat calls, no inventory held in memory, no continuous journal required) confirms the full path set is unchanged. Any difference, unreadable directory, config-fingerprint change, symlinked root, or doubt falls back to a normal scan, so a *changed* scan still writes full copies and the feature only ever changes what an unchanged rescan costs. Off by default; strictly a bool.
- **Per-device I/O scheduler & auto-sampling**: `hashing.io_scheduler` enforces a process-wide per-device (`st_dev`) reader cap and in-flight byte budget across roots and read stages (oversized single reads proceed when the device is idle; `hdd`/`network` always stay at 1 reader). `hashing.sample_elimination.auto_enable_storage_classes` optionally enables sample elimination on `ssd` and/or `nvme` only; rotational and network storage never auto-enable.
- **Rollup disk spill & report cursor**: `directory_overlap.rollup_spill_threshold` (or `HOUSEKEEPER_DIRECTORY_ROLLUP=spill`) switches `rollup_run` to a private temporary SQLite spill database with byte-identical output for very large runs. `housekeeper.reports.contexts.duplicates_page` exposes composite-cursor pagination `(redundant_bytes, full_hash, group_id)` with `validity_key` and read-only live fallback.
- **Optional DuckDB analytics (`housekeeper analytics REPORT`)**: Read-only analytical reports over a *consistent snapshot* of the current inventory. Install the engine with the `duckdb` extra (`pip install -e '.[duckdb]'`); without it the command transparently uses the built-in SQLite reference engine, which runs the identical SQL and returns identical answers. Reports: `summary`, `duplicates`, `largest-groups`, `extensions`, `repeated-sizes`. Options: `--engine auto|duckdb|sqlite` (`auto` prefers DuckDB when installed, `duckdb` requires it, `sqlite` forces the reference), `--under`, `--source`, `--scan-run`, `--extension`, `--size-min`/`--size-max`, `--older-than`/`--newer-than`, `--limit` (default 50), `--memory-limit` (default `1GB`), `--threads` (default 4), `--json`. Each run takes a fresh online-backup SQLite snapshot (so the live database is never locked or modified) and, for DuckDB, streams only the needed columns into a throwaway native copy — so the offline snapshot/copy preparation is a real, reported per-report cost (`prep_seconds` vs `query_seconds`). No extension is installed or loaded, scope is the current inventory (never accumulated history), and the command never moves data or authorizes any decision.

  ```bash
  pip install -e '.[duckdb]'                                   # optional; SQLite reference is the fallback
  housekeeper analytics largest-groups --engine auto --limit 20 --json
  housekeeper analytics duplicates --engine sqlite --under /mnt/drive/photos
  ```
- **Deferred (Priority 5 / later)**: Real HDD/NAS device trials, 100k/1M opt-in pipeline runs, and any default delta cutover (retirement of the legacy full-copy writes) remain deferred until measured and validated.
