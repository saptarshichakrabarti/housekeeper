# Advanced tuning and opt-in controls

Several acceleration and change-proportional features sit behind conservative, opt-in
configuration keys. **Legacy full snapshots in `filesystem_entries` are always written and remain
authoritative by default**; there is no default cutover. Unknown config keys are startup errors,
and `incremental.delta_enabled`, `incremental.native_walk`, `incremental.journal_enabled` and
`incremental.reuse_unchanged_inventory` require strict YAML booleans (`true`/`false`, unquoted).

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

```bash
housekeeper --config config.yaml scan /mnt/drive --incremental
housekeeper --config config.yaml inventory                  # streams latest COMPLETE run as JSONL
housekeeper --config config.yaml inventory 4 --force-legacy # bypass sidecar reader for run 4
HOUSEKEEPER_CHANGE_FEED=/path/to/feed.hkfeed housekeeper --config config.yaml scan /mnt/drive --incremental
housekeeper watch /mnt/drive                                # optional foreground change-watch daemon (Linux)
```

- **Delta sidecar and latest reader (`incremental.delta_enabled`)**: when `true`, completed scans
  are additionally folded after commit into `<database>.delta` (`housekeeper.delta.live`); shadow
  errors are isolated and cannot affect the scan or legacy inventory. `housekeeper inventory
  [RUN_ID]` uses the live sidecar reader only when the run is `COMPLETE`, still the source's
  current run, has a matching durable run identity, random fold marker (`hk_live_run_marker`),
  sidecar pointer/revision, complete subtree coverage and verified parity digest. Otherwise it
  fails closed to legacy `filesystem_entries`. `--force-legacy` bypasses the sidecar for one
  command, and `incremental.delta_enabled: false` is an immediate, data-preserving opt-out with no
  migration. `DeltaStore.recover()` cleans abandoned staging generations and
  `DeltaStore.rollback_to()` restores an earlier promoted generation.
- **Native directory enumeration (`incremental.native_walk`)**: streams directory entry names in
  2,048-entry chunks from the native core (`readdir_open`/`readdir_next`/`readdir_close`,
  hex-encoded raw bytes for non-UTF-8 fidelity) while still calling `lstat` per entry. Falls back
  to `os.scandir` if the native core is unavailable or lacks readdir support.
- **Journal-assisted narrowing (`incremental.journal_enabled`)**: narrows which directories a
  non-resuming rescan visits; untouched entries are copied forward from the previous `COMPLETE`
  run so the new run still produces a full legacy inventory, and verification is never skipped.
  Any doubt (`--force-rehash`, config change, resume, missing baseline, volume mismatch or
  `JournalGap`) falls back to a full metadata walk.
  - **Linux watcher and process limits**: the built-in `InotifyJournal` watches directories
    in-process via `ctypes` libc (`IN_DONT_FOLLOW`, no privilege). Coverage lasts only for one
    running process (cursors carry a random per-session token, so separate CLI invocations fall
    back to a full walk) and falls back to a full walk on `IN_Q_OVERFLOW`, unmounts, any directory
    rename/move, watch-limit (`max_user_watches`) or permission failures, or non-Linux platforms
    (`NullJournal`).
  - **External feed trust requirements**: point `HOUSEKEEPER_CHANGE_FEED` at a UTF-8 append-only
    `HKFEED1` file (`HKFEED1 root=<abs-root> volume=<volume-id> epoch=<token> base=<n>` followed by
    `<seq>\t<relative/dir>`). It survives restarts only when header root, volume ID, epoch,
    contiguous sequences from `base + 1`, cursor bounds and safe relative paths (no leading `/` or
    `..`) all validate; any violation fails closed to a full walk.
  - **Shared cross-process watcher (`housekeeper watch ROOT`)**: an optional foreground Linux
    daemon holding one `InotifyJournal` for a tree, served over a user-private Unix socket so other
    CLI invocations can share its continuous coverage. Nothing is installed or backgrounded, no
    privilege is involved, and it stops on Ctrl-C. A downtime gap (daemon restart, new session
    token) turns a stored cursor into a gap, so the next scan is a full walk.
- **Reuse an unchanged inventory (`incremental.reuse_unchanged_inventory`)**: when `true`, a
  non-resuming, non-forced incremental rescan proven metadata-identical to the last completed,
  fully healthy run reuses that run verbatim. No new scan run id is allocated and no
  `filesystem_entries` rows are written. "Proven" means either a trusted change journal reports
  zero affected directories since the run's cursor, or a bounded streaming re-`stat` of every
  entry (O(N) stat calls, no inventory held in memory) confirms the path set is unchanged. Any
  difference, unreadable directory, config-fingerprint change, symlinked root or doubt falls back
  to a normal scan. Off by default; strictly a bool.
- **Per-device I/O scheduler and auto-sampling**: `hashing.io_scheduler` enforces a process-wide
  per-device (`st_dev`) reader cap and in-flight byte budget across roots and read stages
  (oversized single reads proceed when the device is idle; `hdd`/`network` always stay at 1
  reader). `hashing.sample_elimination.auto_enable_storage_classes` optionally enables sample
  elimination on `ssd` and/or `nvme` only; rotational and network storage never auto-enable.
- **Rollup disk spill and report cursor**: `directory_overlap.rollup_spill_threshold` (or
  `HOUSEKEEPER_DIRECTORY_ROLLUP=spill`) switches `rollup_run` to a private temporary SQLite spill
  database with byte-identical output for very large runs.
  `housekeeper.reports.contexts.duplicates_page` exposes composite-cursor pagination
  `(redundant_bytes, full_hash, group_id)` with `validity_key` and a read-only live fallback.
- **Not enabled by default**: real HDD/NAS device trials, 100k/1M opt-in pipeline runs and any
  default delta cutover (retiring the legacy full-copy writes) have not been validated.

See [performance](performance.md) for measurements and [long runs](long_runs.md) for very large
drives.
