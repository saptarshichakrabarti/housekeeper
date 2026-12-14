# housekeeper

`housekeeper` builds a factual, resumable SQLite inventory of a messy drive, finds exact duplicate
files and produces conservative review recommendations. Primarily vibe-coded; improvements are welcome.

## Safety promise

- Scanning is read-only. Symbolic links are not followed by default, content is never executed, and
  errors and unsupported formats are treated conservatively.
- Exact duplicates require verified cryptographic hashes (BLAKE3 for new workspaces, SHA-256 for
  workspaces already inventoried with it). Similarity is never proof of disposability.
- Housekeeper never permanently deletes your files. There is no delete command.
- The only operation that changes files is moving individually approved manifest rows into an
  external review folder, from the CLI only. Each move is hashed, recorded and restorable. It
  revalidates size and hash first, refuses collisions and nested source/review roots, verifies the
  destination copy, and only then removes the original path.
- The browser interfaces cannot move or restore files.

## Quick start in your browser

On Unix-like systems, open the project directory and use Python 3.11 or later. The standard install includes the browser interface.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
housekeeper gui
```

Keep the terminal open while using the browser. To open the local URL yourself, run
`housekeeper gui --no-open-browser`. Press Ctrl+C in the terminal to stop the server after work finishes.
Keep the workspace outside the folder you scan.

1. Choose **Scan & analyse** and pick a folder or drive.
2. Select **Find duplicates** to index the folder and verify exact copies.
3. Inspect the proposed keepers. Follow the review link in the scan results to stay within
   that scan. Groups shared across drives are excluded from this view.
4. Create a basket to save decisions. The general wizard opened from navigation can review
   the whole inventory. [File transfers](docs/headless.md) require separate CLI confirmation.

### Viewing results vs starting a scan

| Command | Starts scans | Use it to |
|---|---|---|
| `housekeeper gui` | Yes | Scan folders and review duplicates |
| `housekeeper dashboard` | No | Inspect existing results and record review decisions |

Add `--read-only` to either command to hide scan controls and block decisions. Both bind to
loopback by default. See [dashboard.md](docs/dashboard.md).

Estimated reviewable bytes are not guaranteed reclaimable space: sparse allocation, compression,
shared blocks and hard links all affect the space actually recovered.

## Headless usage

The same installation works entirely from the terminal. Moving files requires the CLI.

```bash
housekeeper --workspace /local-ssd/hk duplicates /mnt/drive        # exact copies for review
housekeeper --workspace /local-ssd/hk status                       # current state and next step
housekeeper --workspace /local-ssd/hk dashboard                    # browse the results
```

The full command guide, including large drives,
review sessions, manifests, analytics and the move and restore workflow, is in
[docs/headless.md](docs/headless.md). Run `housekeeper --help-all` for every command.

## Supported environments for moving files

Staging approved files requires POSIX directory handles, no-follow opens, directory sync and a
destination that supports hard links. Windows and some removable filesystems cannot perform these
transfers; there, use Housekeeper for scanning and review only. Dry runs cannot prove destination
support. Details and safeguards are in [docs/headless.md](docs/headless.md#move-and-restore-safeguards).

## Optional extras

| Extra | Install | Adds |
|---|---|---|
| `dashboard` | `pip install -e '.[dashboard]'` | Compatibility extra. Browser support is included by default. |
| `duckdb` | `pip install -e '.[duckdb]'` | Faster engine for `housekeeper analytics`; SQLite is used without it |
| `dev` | `pip install -e '.[dev]'` | Test and lint tools, see [docs/contributing.md](docs/contributing.md) |

Published platform wheels include the Rust hashing core. Source installs build it when Cargo is
available and otherwise use the Python fallback. `make install` includes browser support.

## Upgrading

**Read [CHANGELOG.md](CHANGELOG.md) first.** The schema migrates automatically, but an unknown
configuration key is now a startup error and twenty-one settings that never did anything were
removed. Back up the database before long runs (`housekeeper database backup PATH`).
`housekeeper database purge --yes` removes inventory records from the workspace database to start
over; it does not delete any of your files.

## Troubleshooting

- **Page does not load, or the port is busy**: the dashboard port comes from the
  `dashboard.port` setting or `--port` on `dashboard`/`gui`. Try `housekeeper gui --port 0` to select an available port.
- **Exit code 2** from a scan, hash or move means partial results or transfers that need attention.
- **Interrupted move**: compare the transaction log in the `manifests` folder beside the database
  with `move_transactions` before retrying; both paths may exist. Automatic recovery is not
  implemented.
- **Repeat scan rehashes everything**: older inventories lack nanosecond timestamps and need one
  refresh; some filesystems report coarse timestamps.
- **Unknown configuration key at startup**: remove it; see the changelog.

## More documentation

[Headless usage](docs/headless.md) · [Advanced tuning](docs/advanced.md) ·
[Contributing and synthetic fixture](docs/contributing.md) · [Architecture](docs/architecture.md) ·
[Dashboard](docs/dashboard.md) · [Threat model](docs/threat_model.md) ·
[Performance](docs/performance.md) · [Long runs](docs/long_runs.md) ·
[Graph model](docs/graph_model.md)
