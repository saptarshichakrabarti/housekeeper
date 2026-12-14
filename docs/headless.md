# Headless and command-line usage

Tuning and opt-in features are in [advanced.md](advanced.md); the synthetic fixture and developer
checks are in [contributing.md](contributing.md).

The CLI and browser interface share one installation.

```bash
pip install -e .            # CLI and local browser interface
pip install -e '.[duckdb]'      # optional analytics engine (see `analytics` below)
```

Published platform wheels include the Rust hashing core. Source installs build it when Cargo is
available and otherwise install the Python fallback, so acceleration is never an installation
requirement. Use Python 3.11+ on Unix-like systems.

## Find copies for review

Use one workspace throughout. Pass its absolute path explicitly when moving between interfaces.

```bash
housekeeper --workspace /local-ssd/hk duplicates /mnt/drive --json
housekeeper --workspace /local-ssd/hk status --json
housekeeper --workspace /local-ssd/hk status --source 1
```

`duplicates` indexes one folder, verifies exact candidates, publishes groups and applies
review rules. Its totals describe the selected source. A global keeper on another drive
can leave a group excluded. The returned sample is limited to 200 eligible groups.
Exit code 2 indicates partial results. This operation never approves or moves a file.
The review link from a browser scan limits the wizard to that run and excludes groups
shared across sources. Opening `/wizard` directly without a run or basket uses the whole inventory.

Use `status` to check the most recent attempt and last completed inventory. A reachable
path alone cannot prove that the same drive is connected. Run `housekeeper --help-all`
for the complete command list.

## Inspect a previous transfer

Use the transaction ID from History (the receipt filename without the JSONL extension).
These commands can read entire files to verify their contents. Neither repairs a receipt
nor changes a file. Keep both trees idle while checking.

```bash
housekeeper --workspace /local-ssd/hk reconcile transaction-EXAMPLE
housekeeper --workspace /local-ssd/hk preview-restore transaction-EXAMPLE --entry 42
```

Omit `--entry` to inspect the whole transaction. The existing restore command operates
on the whole receipt even when you preview a single entry. Reconnect and verify the
original drives before interpreting an absent path.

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

Entirely read-only: it scans, analyses, classifies and writes reports; it never moves or deletes
anything.

```bash
make install                       # create .venv and install Housekeeper
make quickstart SOURCE=/mnt/drive  # scan + analyse + classify + reports, then print a summary
make dashboard                     # browse results locally (loopback only)
```

Without `make`:

```bash
pip install -e .
housekeeper quickstart /mnt/drive        # add --no-reports to skip HTML, --json for machine output
housekeeper dashboard
```

`quickstart` runs every step inside a durable, pausable job and is safe to re-run; each run reports
the current snapshot of the drive. A re-run is **incremental**: stages whose inputs (snapshot
content, configuration, code) are unchanged since a completed *stage* are reused instead of
recomputed, and the summary names every stage it skipped and why. Because the check is per stage, a
re-run after an interrupted one continues where it stopped. `report all` on an untouched workspace
likewise writes nothing. `--full` forces every stage and every report to run again;
`incremental.reuse_unchanged_stages: false` makes that the default.

Three read-only questions the tool can answer directly:

```bash
housekeeper changes                      # what changed since the previous scan (also: report changes)
housekeeper coverage 2 --against 1       # is drive 2's content verified present on drive 1?
housekeeper schedule /mnt/drive --weekly # print a systemd timer (or --format cron|windows); installs nothing
```

`coverage` reports "verified present elsewhere", never "safe to delete", and counts files with no
verified hash as *unknown* rather than covered. `schedule` prints scheduler text for you to install;
housekeeper never runs resident and never talks to the network. Set `notifications.command` to have
a scheduled run pipe its digest into `notify-send`, `mail` or a webhook of your choosing. Nothing
here moves files.

`make help` lists all targets (`install-dev`, `check`, `test`, `lint`, `typecheck`, `benchmark`,
`clean`).

## Step-by-step analysis and review manifest

```bash
housekeeper init-workspace
housekeeper scan /path/to/source
housekeeper analyse exact-duplicates
housekeeper classify
housekeeper report all
housekeeper export-review --output workspace/manifests/review_candidates.csv
housekeeper validate-manifest workspace/manifests/review_candidates.csv
housekeeper move-to-review workspace/manifests/review_candidates.csv /path/to/review-root --dry-run
housekeeper move-to-review workspace/manifests/review_candidates.csv /path/to/review-root --yes
```

Edit `approved` to `true` only after manual review. Keep the database and review root off the
source drive and back up the database before long runs. `--yes` is required for an actual move or
restore; destination collisions are refused. Reports are static HTML containing paths and
metadata, so protect the workspace. Optional archive, document, image, media and project
analysers are bounded and conservative: no macros are executed, no archives are extracted, no OCR
or embeddings are run, and similarity never becomes an automatic movement recommendation.

## Move and restore safeguards

Export a fresh manifest after a rescan or a change to the canonical copy. Only current files with
matching review classifications and verified content links can move. A duplicate needs an
independent surviving copy that Housekeeper can rehash. Hard-linked sources and paths through
symlinks are refused. Keep both trees idle during a transfer.

A move removes the original path after verifying the destination copy. It is a move into a review
folder, not a deletion: the staged copy stays in the review root until you restore or remove it
yourself.

Move and restore require POSIX directory handles, no-follow opens, directory sync and a destination
that supports hard links for exclusive publication. Windows and some removable filesystems cannot
perform these transfers. Dry runs cannot prove destination support. The copy preserves file bytes,
ordinary permission bits and timestamps, plus Linux user attributes and access ACLs where available.
Do not rely on it for ownership, alternate streams or platform-specific metadata.

`move-to-review` prints the transaction JSONL path in the `manifests` directory beside the database.
Each completed transfer is logged immediately. Exit code 2 flags transfers that need attention.
If interrupted, compare the transaction log with `move_transactions` in the workspace before
retrying. A `PREPARED` row means a destination was published and source removal may be incomplete:
check both paths before taking action. Automatic recovery of an interrupted transfer is not
implemented.

## Sources, incremental scans, jobs and maintenance

Known sources are scanned incrementally by default. Verified full hashes are deduplicated into
content objects, and analyser artifacts are reused only when content identity, analyser version and
configuration fingerprint match.

```bash
housekeeper sources list
housekeeper scan /path/to/source --incremental
housekeeper diff 1 2
housekeeper analyse all --changed-only
housekeeper jobs list
housekeeper database migrate --dry-run
housekeeper database backup workspace/backups/inventory.sqlite
housekeeper database purge --yes   # inventory purge, see below
housekeeper graph build universe
housekeeper benchmark scan /tmp/synthetic-fixture
```

**`database purge` deletes inventory records, never your files.** It drops every recorded run, all
derived analysis and all generated reports from the workspace database so you can start over.
Nothing on any scanned drive or review folder is touched. There is no command that permanently
deletes user files.

## Review sessions

Create a persistent review session, record decisions and export an immutable, hash-backed manifest.
The dashboard can record decisions and inspect manifest status but cannot move files.

```bash
housekeeper review create "April review"
housekeeper review decision SESSION_ID ENTRY ENTRY_ID MARK_KEEP
housekeeper review export SESSION_ID --output workspace/manifests/april.jsonl --format jsonl
housekeeper review validate SESSION_ID
housekeeper validate-manifest workspace/manifests/april.jsonl
housekeeper dashboard --no-open-browser
```

## Analytics (optional DuckDB engine)

`housekeeper analytics REPORT` runs read-only analytical reports over a consistent snapshot of the
current inventory. Install the engine with the `duckdb` extra; without it the command uses the
built-in SQLite reference engine, which runs the identical SQL and returns identical answers.

```bash
pip install -e '.[duckdb]'
housekeeper analytics largest-groups --engine auto --limit 20 --json
housekeeper analytics duplicates --engine sqlite --under /mnt/drive/photos
```

Reports: `summary`, `duplicates`, `largest-groups`, `extensions`, `repeated-sizes`. Options:
`--engine auto|duckdb|sqlite`, `--under`, `--source`, `--scan-run`, `--extension`,
`--size-min`/`--size-max`, `--older-than`/`--newer-than`, `--limit` (default 50),
`--memory-limit` (default `1GB`), `--threads` (default 4), `--json`. Each run takes a fresh
online-backup SQLite snapshot, so the live database is never locked or modified. For DuckDB it
also streams the needed columns into a throwaway native copy, so snapshot preparation is a real,
reported cost (`prep_seconds` vs `query_seconds`). No extension is installed or loaded, scope is the
current inventory (never accumulated history), and the command never moves data or authorizes any
decision.

## Dashboard pages

`housekeeper dashboard` and `housekeeper gui` organize views into top-level groups: **Overview**
(`/`), **Find savings** (Guided duplicate review `/wizard`, All duplicate groups `/duplicates`,
plus Advanced duplicates `/advanced-duplicates` and Chunk overlap `/chunk-overlap`), **Review**
(`/review`), **Explore** (Documents, Images, Projects, Events, Derivations, Backups, Record
series, Preservation, Treemap), **Activity** (`/activity`), **More** (Coverage, Graph, Learning,
Manifests, plus Diagnostics: Pipeline stages and Analysis errors), and **Scan & analyse**
(`/control`, hidden in `--read-only`). Navigation badges read cached summaries and active job
probes and are omitted whenever stale or unverifiable.

The **Scan & analyse** page offers four one-click actions: **Inventory** (scan a drive), **Exact
copies** (verified byte-identical duplicate groups), **Compare drives** (directory-overlap
analysis) and **Deep analysis** (every analyser in one pausable pass). The three analysis actions
are disabled until a completed inventory exists. Each source row shows live progress (processed
counts, rate, and completion where a total is known) and a scoped **Retry** button for its latest
interrupted or failed run. Analytical actions never authorize movement.

The dashboard binds to loopback, serves local assets only, escapes filenames, bounds pagination and
graph requests, and requires CSRF tokens for state-changing decisions. It exposes no arbitrary SQL,
paths, file contents or movement endpoints. The graph is rendered with the vendored Cytoscape.js at
`/static/vendor/cytoscape.min.js`; no CDN or Node.js runtime is needed. The standard installation
includes conservative DOCX, XLSX, PPTX, PDF, image and archive metadata/text extraction; parser
failures remain protected artifacts.

See also [architecture](architecture.md), [dashboard](dashboard.md), [graph model](graph_model.md),
[performance](performance.md) and [long runs](long_runs.md) for terabyte drives and multi-day
scans.
