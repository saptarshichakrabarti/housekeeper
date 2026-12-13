"""Filesystem traversal and incremental set-based diffing.

Stage entries in batches; decide changes, signature reuse, missing entries, and renames with
set-based SQL after the walk — not per-entry queries during traversal.
"""

import hashlib
import itertools
import json
import os
import platform
import stat
import sys
import time
from pathlib import Path

from .config import AppConfig, config_fingerprint, performance_profile
from .constants import EntryType
from .core import counters
from .core.scan_identity import discover_source_identity
from .core.scan_work import DirectoryWork, ScanIncomplete
from .database import Database
from .delta import journal_scan
from .delta.unchanged import reuse_unchanged_inventory
from .hashing import compute_quick_hash, workspace_hash_algorithm
from .jobs import JobCancelled, JobPaused, check_cancelled, create_job, update_job
from .models import FileStatRecord
from .path_utils import is_hidden_path, is_within, normalize_absolute_path, safe_relative_path

#: Entries staged per transaction when ``scanner.batch_size`` is unset or nonsensical. Large enough
#: that per-entry overhead disappears, small enough that an interrupted scan loses little and other
#: processes see progress promptly.
SCAN_BATCH_SIZE = 5_000

#: Above this many entries in a single directory, that directory is streamed unsorted rather than
#: read entirely into memory to sort — a 50M-file flat folder would otherwise be tens of GB of
#: DirEntry objects at once. Reproducible ids (the sort) still hold for every directory under it,
#: which is every real one; a folder this size is pathological and its audit order is not worth an
#: out-of-memory kill.
SCAN_DIR_SORT_LIMIT = 1_000_000

#: A parallel directory reader hands its records to the coordinator in chunks of at most this many
#: entries or this many estimated bytes, whichever is hit first, and may have only two chunks per
#: worker waiting. A million-entry flat directory therefore costs a few thousand records of memory
#: and its first rows are committed long before the directory is fully read.
SCAN_CHUNK_ENTRIES = 2_048
SCAN_CHUNK_BYTES = 2 * 1024 * 1024
#: Estimated bytes per staged record beyond its path text (stat fields, tuple and object overhead).
_CHUNK_RECORD_OVERHEAD = 400

#: Names requested per batch from the native directory lister (opt-in ``incremental.native_walk``).
#: The same bounded-chunk discipline the parallel reader uses: a pathologically wide directory is
#: never pulled into memory in one slab, whichever enumerator reads it.
SCAN_NATIVE_CHUNK = SCAN_CHUNK_ENTRIES


class _NativeDirEntry:
    """A minimal :class:`os.DirEntry` stand-in over one name from the native directory lister.

    The native backend yields names only, so — unlike ``scandir`` — there is no cached directory-entry
    type. The first ``stat`` resolves a single ``lstat`` and every later type query is answered from it,
    so one entry still costs one syscall, exactly as a ``DirEntry`` does. The scanner's ``inspect_entry``
    asks only for ``stat(follow_symlinks=False)``, ``is_symlink()``, ``is_dir(follow_symlinks=False)``
    and ``is_file(follow_symlinks=False)``; all four are served here, so the traversal cannot tell a
    native entry from a ``scandir`` one.
    """

    __slots__ = ("_lstat", "name", "path")

    def __init__(self, name: str, path: str) -> None:
        self.name = name
        self.path = path
        self._lstat: os.stat_result | None = None

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        if follow_symlinks:
            return os.stat(self.path)
        if self._lstat is None:
            self._lstat = os.lstat(self.path)
        return self._lstat

    def is_symlink(self) -> bool:
        return stat.S_ISLNK(self.stat(follow_symlinks=False).st_mode)

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        try:
            return stat.S_ISDIR(self.stat(follow_symlinks=follow_symlinks).st_mode)
        except OSError:
            return False

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        try:
            return stat.S_ISREG(self.stat(follow_symlinks=follow_symlinks).st_mode)
        except OSError:
            return False

#: Rows per window for the set-based scan epilogue. Small enough that one window is seconds even on
#: a billion-entry inventory — the point being that a cancel lands within a window, the WAL is
#: settled per window instead of growing to the size of the whole diff, and a failure loses one
#: window rather than hours. Not a config knob: no operator can choose it more meaningfully than
#: "large enough to amortise per-statement overhead, small enough to stay interruptible".
SET_OP_CHUNK_ROWS = 250_000

#: Columns staged for each entry, in the order `_row` builds them.
_ENTRY_COLUMNS = (
    "scan_run_id",
    "source_root_id",
    "source_root",
    "absolute_path",
    "relative_path",
    "name",
    "suffix",
    "entry_type",
    "is_hidden",
    "is_symlink",
    "symlink_target",
    "size_bytes",
    "device_id",
    "inode_or_file_id",
    "nlink",
    "mode",
    "created_at",
    "modified_at",
    "modified_at_ns",
    "metadata_changed_at_ns",
    "scan_status",
    "read_error",
)

# Classification and both identity copy operations must agree. A same-size edit
# can preserve mtime, and float timestamps lose nanoseconds. Require a known file
# identity and compare the scanner's integer timestamps before carrying a hash
# forward. Older inventories without these columns get one conservative refresh.
_UNCHANGED = (
    "cur.entry_type=old.entry_type AND cur.size_bytes IS old.size_bytes "
    "AND cur.modified_at IS old.modified_at AND cur.device_id IS old.device_id "
    "AND cur.inode_or_file_id IS old.inode_or_file_id "
    "AND (cur.entry_type<>'file' OR (cur.device_id IS NOT NULL "
    "AND cur.inode_or_file_id IS NOT NULL AND cur.modified_at_ns=old.modified_at_ns "
    "AND cur.metadata_changed_at_ns=old.metadata_changed_at_ns))"
)

# Keep the existing format of the stored reuse hint (see stat_fingerprint).
_FINGERPRINT_SQL = (
    "printf('%s|%s|%s|%s|%s',cur.entry_type,COALESCE(cur.size_bytes,''),"
    "COALESCE(cur.modified_at,''),COALESCE(cur.device_id,''),COALESCE(cur.inode_or_file_id,''))"
)


def build_source_root_fingerprint(source_root: Path) -> str:
    st = source_root.stat()
    filesystem_uuid, _label, metadata = discover_source_identity(source_root)
    return hashlib.sha256(
        f"{filesystem_uuid or ''}|{st.st_dev}|{st.st_ino}|{getattr(st, 'st_rdev', 0)}|{json.dumps(metadata, sort_keys=True)}".encode()
    ).hexdigest()


def stat_fingerprint(record: FileStatRecord) -> str:
    """A reuse hint, never a substitute for a verified content hash.

    A plain composite key rather than a digest. It is only ever compared against another
    fingerprint of the same shape, so hashing bought nothing — and made the value impossible to
    compute inside the set-based diff, where most of them are now produced.
    """
    return (
        f"{record.entry_type}|{record.size_bytes or ''}|{record.modified_at or ''}"
        f"|{record.device_id or ''}|{record.inode_or_file_id or ''}"
    )


class DriveScanner:
    def __init__(self, database: Database, config: AppConfig):
        self.db, self.config = database, config
        # Durable directory work rows of the scan in progress (None outside scan()).
        self._work: DirectoryWork | None = None
        # The scan_run id written by the most recent scan() call (set before scan returns), so a
        # caller can scope follow-up analysis to exactly the run just produced rather than guessing
        # via MAX(scan_runs.id) — which is wrong when a scan resumes an earlier interrupted run.
        self.last_run_id: int | None = None
        # Set by delta.unchanged.reuse_unchanged_inventory when a rescan proved nothing changed and
        # the previous run stays the current inventory (no new run generated). A user-facing caller
        # reads it to know this rescan's newest run describes no changes. Reset at every scan start so
        # a prior reuse never leaks into a scan that does produce a run.
        self.reused_unchanged_inventory: bool = False

    def inspect_entry(
        self,
        path: Path,
        root: Path,
        dirent: os.DirEntry | None = None,
        relative: str | None = None,
        hidden: bool | None = None,
    ) -> FileStatRecord:
        """Stat one entry. Given the ``DirEntry`` from ``scandir`` this costs a single syscall.

        ``scandir`` already carries the directory-entry type on every platform this runs on, so
        ``is_symlink``/``is_dir``/``is_file`` are answered from cache; only ``stat`` touches the
        filesystem. The old path called ``Path.stat``, ``is_symlink``, ``is_dir`` and ``is_file``
        separately — four syscalls per entry to learn what one already knew.

        ``relative`` and ``hidden`` are carried down the traversal stack. Deriving them here meant
        ``safe_relative_path`` normalising *both* the entry path and the root for every entry, and
        ``is_hidden_path`` walking every path component; the traversal already knows both answers
        for the parent directory, so each is one concatenation or one ``startswith``.
        """
        try:
            source = dirent if dirent is not None else path
            st = source.stat(follow_symlinks=False)
            islink = source.is_symlink()
            counters.count("stat_calls")
            if islink:
                kind = EntryType.SYMLINK
            elif (
                # Path.is_dir/is_file only accept follow_symlinks from 3.13; this package supports
                # 3.11. A DirEntry accepts it everywhere and answers from the cached readdir type.
                dirent.is_dir(follow_symlinks=False) if dirent is not None else path.is_dir()
            ):
                kind = EntryType.DIRECTORY
            elif dirent.is_file(follow_symlinks=False) if dirent is not None else path.is_file():
                kind = EntryType.FILE
            else:
                kind = EntryType.OTHER
            relative_path = Path(relative) if relative is not None else safe_relative_path(path, root)
            return FileStatRecord(
                path,
                relative_path,
                path.name,
                kind,
                st.st_size,
                # Relative, not absolute: a source root under a dotted ancestor
                # (/Volumes/.Backup, ~/.local/share) otherwise marks the entire drive hidden.
                # Stored values are recomputed by the next scan of each source.
                is_hidden_path(relative_path) if hidden is None else hidden,
                islink,
                os.readlink(path) if islink else None,
                st.st_mtime,
                st.st_ctime,
                st.st_mode,
                st.st_dev,
                getattr(st, "st_ino", None),
                getattr(st, "st_nlink", None),
                getattr(st, "st_mtime_ns", None),
                getattr(st, "st_ctime_ns", None),
            )
        except OSError as exc:
            return FileStatRecord(
                path,
                Path(relative) if relative is not None else safe_relative_path(path, root),
                path.name,
                EntryType.OTHER,
                read_error=str(exc),
            )

    def should_exclude(self, path: Path, root: Path) -> bool:
        rel = str(safe_relative_path(path, root))
        s = self.config.section("scanner")
        return rel in s.get("excluded_paths", []) or path.name in s.get("excluded_names", [])

    def scan(
        self,
        source_root: Path,
        resume: bool = True,
        incremental: bool = True,
        force_rehash: bool = False,
        job_id: int | None = None,
        parent_job_id: int | None = None,
    ):
        # Reset before any reuse path runs: a prior rescan that reused an unchanged inventory must
        # not leave this flag set for a scan that goes on to generate a real run.
        self.reused_unchanged_inventory = False
        root = normalize_absolute_path(source_root)
        raw_root_fp = build_source_root_fingerprint(root)
        root_fp = raw_root_fp
        self.db.initialize()
        filesystem_uuid, volume_label, device_metadata = discover_source_identity(root)
        # A user may explicitly associate a remounted path when the filesystem exposes no
        # portable UUID.  Preserve that selected source identity instead of making a twin.
        associated = self.db.fetch_one(
            "SELECT source_fingerprint FROM source_roots WHERE last_mount_path=?", (str(root),)
        )
        if associated:
            root_fp = str(associated["source_fingerprint"])
        # `storage_profile: auto` prefers what this source measured last time over the path
        # heuristic. First scan of a drive has no observation and falls back, so nothing waits on it.
        observed = self.db.observed_hash_throughput(root_fp)
        if observed is not None:
            device_metadata[self.db.OBSERVED_THROUGHPUT_KEY] = observed
        profile = performance_profile(self.config, root, observed)
        old = (
            self.db.fetch_one(
                "SELECT id,status,source_root_fingerprint FROM scan_runs WHERE source_root_fingerprint=? ORDER BY id DESC LIMIT 1",
                (root_fp,),
            )
            if resume
            else None
        )
        resuming = bool(old and old["status"] != "COMPLETE")
        # Opt-in reuse of an unchanged inventory (`incremental.reuse_unchanged_inventory`). Before any
        # new run is generated, check whether this rescan changed nothing against the last completed
        # run; if so, that run stays the current inventory and the whole walk/rewrite is skipped. Any
        # doubt returns None and the normal scan below proceeds unchanged. Kept to one localized call so
        # the traversal and resume paths are untouched (the comparison lives in delta/unchanged.py).
        if (
            not resuming
            and incremental
            and not force_rehash
            and self.config.section("incremental").get("reuse_unchanged_inventory", False) is True
        ):
            reused = reuse_unchanged_inventory(
                self,
                root,
                raw_root_fp,
                root_fp,
                incremental=incremental,
                resuming=resuming,
                force_rehash=force_rehash,
                job_id=job_id,
                parent_job_id=parent_job_id,
            )
            if reused is not None:
                return reused
        if resuming:
            assert old is not None  # resuming implies old is set; narrows for the type checker
            run_id = int(old["id"])
        else:
            run_id = self.db.create_scan_run(
                str(root),
                root_fp,
                config_fingerprint(self.config),
                hostname=platform.node(),
                platform=platform.platform(),
                python_version=sys.version,
            )
        self.last_run_id = run_id
        # On resume, continue from the interrupted walk's frontier rather than re-walking the whole
        # tree — the difference between O(remaining) and O(tree) on a multi-day scan. A missing or
        # over-large frontier (or a fresh run) falls back to a full walk from the root.
        legacy_stack = self._resume_stack(root, run_id) if resuming else None
        self._work = DirectoryWork(self.db, run_id)
        initial_stack = [
            (root / rel if rel else root, rel, hidden)
            for rel, hidden in self._work.begin(
                resuming,
                [(rel, hidden) for _path, rel, hidden in legacy_stack] if legacy_stack else None,
            )
        ]
        previous_row = (
            self.db.fetch_one(
                "SELECT id FROM scan_runs WHERE source_root_fingerprint=? AND id<>? AND status='COMPLETE' ORDER BY id DESC LIMIT 1",
                (root_fp, run_id),
            )
            if incremental
            else None
        )
        previous_id = int(previous_row["id"]) if previous_row else None
        self.db.connect().execute(
            "INSERT INTO source_roots(display_name,source_fingerprint,filesystem_uuid,volume_label,device_metadata_json,last_mount_path) VALUES(?,?,?,?,?,?) ON CONFLICT(source_fingerprint) DO UPDATE SET last_seen_at=CURRENT_TIMESTAMP,last_mount_path=excluded.last_mount_path,filesystem_uuid=COALESCE(excluded.filesystem_uuid,source_roots.filesystem_uuid),volume_label=COALESCE(excluded.volume_label,source_roots.volume_label),device_metadata_json=excluded.device_metadata_json",
            (
                root.name or str(root),
                root_fp,
                filesystem_uuid,
                volume_label,
                json.dumps(device_metadata, sort_keys=True),
                str(root),
            ),
        )
        source_root_row = self.db.fetch_one(
            "SELECT id FROM source_roots WHERE source_fingerprint=?", (root_fp,)
        )
        assert source_root_row is not None
        source_root_id = int(source_root_row["id"])
        self.db.connect().execute(
            "UPDATE source_roots SET device_metadata_json=json_set(COALESCE(device_metadata_json,'{}'),'$.storage_profile',?) WHERE id=?",
            (str(profile["profile_name"]), source_root_id),
        )
        self.db.connect().commit()
        # Journal-assisted narrowing (opt-in `incremental.journal_enabled`). When a change journal can
        # account for everything since the previous completed run's stored cursor, copy that run's
        # untouched entries forward and walk only the reported directories; every doubt (no cursor, a
        # volume mismatch, a JournalGap, a changed config, explicit verification, a resume) falls back
        # to the full walk the default `initial_stack` already describes. The cursor is captured *before*
        # the walk — a change racing the walk is re-examined next time, never missed — and persisted only
        # once the run completes (see the completion transaction below), so an interrupted run never
        # advances the cursor past events it did not inventory.
        journal_store: tuple[str, str, str, str] | None = None
        narrowed = False
        if (
            not resuming
            and not force_rehash
            and self.config.section("incremental").get("journal_enabled", False) is True
        ):
            root_identity_now = journal_scan.build_root_identity(root, raw_root_fp)
            journal = self._load_journal(root) if root_identity_now is not None else None
            captured = self._journal_capture(journal) if journal is not None else None
            if captured is not None and root_identity_now is not None and journal is not None:
                config_now = config_fingerprint(self.config)
                journal_store = (captured[0], captured[1], config_now, root_identity_now)
                journal_scan.ensure_cursor_table(self.db)
                if incremental and previous_id is not None:
                    affected = journal_scan.resolve_affected(
                        journal,
                        journal_scan.load_cursor(self.db, previous_id),
                        config_now,
                        full_verification=False,
                        stored_root_identity=journal_scan.load_cursor_identity(
                            self.db, previous_id
                        ),
                        root_identity_now=root_identity_now,
                    )
                    if affected is not None:
                        narrowed_stack = self._apply_journal_narrowing(
                            root, run_id, previous_id, source_root_id, affected
                        )
                        if narrowed_stack is not None:
                            initial_stack = narrowed_stack
                            narrowed = True
        job_id = job_id or create_job(
            self.db,
            "SCAN",
            {
                "source_root": str(root),
                "incremental": incremental,
                "storage_profile": profile["profile_name"],
            },
            config_fingerprint(self.config),
            # scandir+stat release the GIL, so a small pool overlaps a walk's I/O on fast or
            # high-latency storage; hdd stays at one worker. Recorded honestly on the job row.
            worker_count=int(profile.get("traversal_workers", 1)),
            parent_job_id=parent_job_id,
        )
        update_job(self.db, job_id, "RUNNING")
        counts = {"files": 0, "dirs": 0, "symlinks": 0, "errors": 0, "bytes": 0}
        traversal_workers = max(1, int(profile.get("traversal_workers", 1)))
        try:
            if traversal_workers > 1:
                self._traverse_parallel(
                    root, run_id, source_root_id, job_id, counts, initial_stack, traversal_workers
                )
            else:
                self._traverse(root, run_id, source_root_id, job_id, counts, initial_stack)
            self._work.verify_finished()
        except (JobCancelled, JobPaused, ScanIncomplete):
            # A scan that stops early — cancelled outright or paused at a checkpoint — leaves an
            # incomplete inventory; mark the run INTERRUPTED so it is never mistaken for a full scan.
            # (check_cancelled has already settled the job row itself to CANCELLED/PAUSED.)
            self.db.execute("UPDATE scan_runs SET status='INTERRUPTED' WHERE id=?", (run_id,))
            self.db.connect().commit()
            raise
        if resuming or narrowed:
            # The frontier can replay part of a directory and skip completed ones; a narrowed walk
            # staged most of the inventory by copy-forward and only walked the reported directories.
            # Either way the live `counts` undercounts, so take the run's true totals from the committed
            # rows once, after the last batch.
            totals = self.db.fetch_one(
                """SELECT COUNT(*) FILTER (WHERE entry_type='file') files,
                          COUNT(*) FILTER (WHERE entry_type='directory') dirs,
                          COUNT(*) FILTER (WHERE entry_type='symlink') symlinks,
                          COUNT(*) FILTER (WHERE scan_status='ERROR') errors,
                          COALESCE(SUM(size_bytes) FILTER (WHERE entry_type='file'),0) bytes
                   FROM filesystem_entries WHERE scan_run_id=?""", (run_id,)
            )
            assert totals is not None
            for key in ("files", "dirs", "symlinks", "bytes"):
                counts[key] = totals[key]
            counts["errors"] = max(counts["errors"], totals["errors"])
            self._checkpoint_counts(run_id, counts)
        self._link_parents(run_id, job_id)
        self._record_changes(run_id, previous_id, force_rehash, job_id)
        # One transaction: a run is COMPLETE exactly when it is this source's current inventory.
        # Splitting these would leave a window in which the newest complete scan is not the one
        # every current-state analyser reads.
        self.db.execute(
            "UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP WHERE id=?",
            (run_id,),
        )
        self.db.execute(
            "UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?",
            (run_id, source_root_id),
        )
        # Same transaction as COMPLETE: the pre-walk cursor becomes visible exactly when this run
        # becomes the current inventory, so a crash between them stores neither and the next scan
        # re-derives changes from the last genuinely complete run. A resumed run, an explicit full
        # verification, a run with any FAILED directory or read error, or a run whose root identity
        # changed mid-scan never stores a cursor.
        if counts["errors"] == 0:
            reuse_enabled = (
                self.config.section("incremental").get("reuse_unchanged_inventory", False) is True
            )
            # With no journal captured this scan and the unchanged-inventory reuse option off,
            # nothing will ever consume a stored identity or cursor, so skip the O(N) run-health
            # probe and the journal-table write entirely rather than persisting an identity no
            # future scan can use.
            if journal_store is not None or reuse_enabled:
                root_dev = self._device_of(root)
                try:
                    post_root_fp = build_source_root_fingerprint(root)
                except OSError:
                    post_root_fp = ""
                post_root_identity = journal_scan.build_root_identity(root, post_root_fp)
                if post_root_identity is not None and journal_scan.is_run_clean(
                    self.db, run_id, require_complete=True, root_device=root_dev
                ):
                    if journal_store is not None and post_root_identity == journal_store[3]:
                        journal_scan.store_cursor(self.db, run_id, *journal_store)
                    elif journal_store is None:
                        # reuse_enabled holds here. No journal this scan, but still record the root's
                        # immutable physical identity so an opt-in unchanged-inventory reuse on the
                        # next rescan can prove the root was not replaced/remounted since this run.
                        # Verify the root's pre-walk identity still matches now — comparing the full
                        # identity covers the raw source-root fingerprint, device/inode and realpath —
                        # so a root swapped mid-scan never stores an identity a later reuse would
                        # trust. Empty volume id and cursor are stored, so this can never enable
                        # journal narrowing later; only the identity is meaningful.
                        pre_root_identity = journal_scan.build_root_identity(root, raw_root_fp)
                        if pre_root_identity is not None and post_root_identity == pre_root_identity:
                            journal_scan.ensure_cursor_table(self.db)
                            journal_scan.store_cursor(
                                self.db,
                                run_id,
                                "",
                                "",
                                config_fingerprint(self.config),
                                post_root_identity,
                            )
        # Same transaction: the views carry the run ids as literals, so they are part of "which
        # snapshot is current" rather than a cache of it.
        self.db.refresh_current_inventory_views()
        self.db.connect().execute("DELETE FROM graph_layout_cache")
        self._work.discard(self.db.connect())
        self._work = None
        self.db.connect().commit()
        # Entries, not counter values: `counts` also carries `bytes`, so summing every value told
        # the jobs page a 47-entry scan "processed 1,419" (43 files + 4 dirs + 1,372 bytes).
        entries_processed = (
            counts["files"] + counts["dirs"] + counts["symlinks"] + counts["errors"]
        )
        update_job(
            self.db,
            job_id,
            "COMPLETED",
            processed_count=entries_processed,
            success_count=entries_processed - counts["errors"],
        )
        self.db.refresh_materialized_summaries(run_id)
        # After the first completed scan the planner has no statistics; analyse once so the new
        # dashboard indexes are actually chosen. Every scan also settles the WAL a big write left
        # behind so later dashboard reads stay fast.
        completed_scans = self.db.fetch_one(
            "SELECT COUNT(*) n FROM scan_runs WHERE status='COMPLETE'"
        )
        first_scan = int(completed_scans["n"] if completed_scans else 0) == 1
        self.db.optimize_after_write(analyse=first_scan)
        # Opt-in PR 6 shadow inventory, folded only after the run is COMPLETE and every legacy write
        # above has committed. It runs in its own connection to a separate sidecar file and is wrapped
        # so no shadow error — a failed fold, a locked sidecar, a bug — can touch the scan that just
        # succeeded or the legacy inventory it wrote. The legacy inventory stays authoritative either way.
        self._fold_delta_shadow(run_id)
        return counts

    def _fold_delta_shadow(self, run_id: int) -> None:
        """Best-effort fold of the completed run into the delta sidecar; never raises into the scan."""
        if not self.config.section("incremental").get("delta_enabled", False):
            return
        try:
            from .delta.live import fold_completed_run

            fold_completed_run(self.db, self.config, run_id)
        except Exception:  # noqa: BLE001 — a shadow fold must never fail a completed scan
            counters.count("delta_shadow_fold_errors")

    # ---------------------------------------------------------------- traversal

    @staticmethod
    def _read_directory(directory: Path, sort_limit: int):
        """Return ``(entries, overflow)`` for one directory.

        Within ``sort_limit`` a sorted list (so entry ids stay reproducible across runs); beyond it
        the raw ``scandir`` iterator, streamed unsorted, so a pathologically large flat directory is
        never fully materialised. May raise ``OSError`` exactly as ``os.scandir`` does.
        """
        iterator = os.scandir(directory)
        buffered: list[os.DirEntry] = []
        for dent in iterator:
            buffered.append(dent)
            if len(buffered) >= sort_limit:
                # Chain the buffered head with the un-consumed tail; the caller streams both. The
                # scandir handle closes when the chain is exhausted (or on GC if the walk stops).
                return itertools.chain(buffered, iterator), True
        iterator.close()
        buffered.sort(key=lambda e: e.name.casefold())
        return buffered, False

    def _enumerate_directory(self, directory: Path, sort_limit: int):
        """Read one directory, preferring the native lister when it is enabled and available.

        Opt-in `incremental.native_walk` routes enumeration through
        ``housekeeper.core.native_walk.native_names`` (supplied separately); it falls back to ``scandir``
        when the backend is unavailable (``NotImplementedError``/``ImportError``). The return shape and
        the ``OSError``-on-unreadable-directory contract are identical either way, so the traversal and
        the resume bookkeeping are untouched.
        """
        if self.config.section("incremental").get("native_walk", False):
            native = self._read_directory_native(directory, sort_limit)
            if native is not None:
                return native
        return self._read_directory(directory, sort_limit)

    def _read_directory_native(self, directory: Path, sort_limit: int):
        """``(entries, overflow)`` from the native lister, or ``None`` when it is unavailable.

        ``None`` means fall back to ``scandir``: the backend signals "not built/usable here" by raising
        ``NotImplementedError`` before its first name (or the module is absent). A genuine read error
        surfaces as ``OSError`` and propagates, exactly as ``scandir`` would, so the caller still records
        the directory as unreadable. ``sort_limit`` is honoured identically — a sorted list within it (so
        entry ids stay reproducible), the raw stream beyond it.
        """
        try:
            from .core.native_walk import native_names
        except ImportError:
            return None
        try:
            iterator = native_names(directory, SCAN_NATIVE_CHUNK)
            first = next(iterator)
        except NotImplementedError:
            # The backend is not built/usable here — whether it signals that from the call or before
            # its first name. Either way: fall back to scandir.
            return None
        except StopIteration:
            return [], False
        buffered: list[_NativeDirEntry] = [self._native_entry(directory, first)]
        for name in iterator:
            buffered.append(self._native_entry(directory, name))
            if len(buffered) >= sort_limit:
                tail = (self._native_entry(directory, n) for n in iterator)
                return itertools.chain(buffered, tail), True
        buffered.sort(key=lambda e: e.name.casefold())
        return buffered, False

    @staticmethod
    def _native_entry(directory: Path, name: str) -> _NativeDirEntry:
        return _NativeDirEntry(name, os.path.join(str(directory), name))

    @staticmethod
    def _identity(device: int | None, inode: int | None) -> tuple[int, int] | None:
        """A directory's ``(device, inode)`` identity, or ``None`` when either is unknown."""
        return (device, inode) if device is not None and inode is not None else None

    def _resume_stack(self, root: Path, run_id: int) -> list[tuple[Path, str, bool]] | None:
        """Reconstruct the pending-directory stack from a resumed run's persisted frontier.

        ``None`` when there is no usable frontier (a first interruption before any batch, an
        over-large frontier stored as NULL, or a corrupt value), which makes the caller fall back to
        a full re-walk from the root — correct, just not incremental.

        Every element is validated before use: the frontier is persisted JSON that a crashed older
        build wrote, so a malformed value must never crash the resume or — worse — reconstruct a
        directory outside the root. Any element that is not a ``[relative-path, flag]`` pair, whose
        path is not a string, or whose path is absolute, contains ``..``, or otherwise escapes the
        root rejects the whole frontier (``None``), falling back to the safe full re-walk.
        """
        row = self.db.fetch_one("SELECT frontier_json FROM scan_runs WHERE id=?", (run_id,))
        if not row or not row["frontier_json"]:
            return None
        try:
            frontier = json.loads(row["frontier_json"])
        except (TypeError, ValueError):
            return None
        if not isinstance(frontier, list) or not frontier:
            return None
        stack: list[tuple[Path, str, bool]] = []
        for item in frontier:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return None
            rel, hidden = item
            if not isinstance(rel, str):
                return None
            # rel is relative to root; "" is the root itself. Reject anything that could escape the
            # root before joining it, then confirm the normalised result is still within root.
            if rel:
                rel_path = Path(rel)
                if rel_path.is_absolute() or ".." in rel_path.parts:
                    return None
            directory = normalize_absolute_path(root / rel) if rel else normalize_absolute_path(root)
            if not is_within(directory, root):
                return None
            stack.append((directory, rel, bool(hidden)))
        return stack

    def _traverse(
        self,
        root: Path,
        run_id: int,
        source_root_id: int,
        job_id: int,
        counts: dict,
        initial_stack: list[tuple[Path, str, bool]] | None = None,
    ) -> None:
        """Walk the tree, staging entries in bounded batches.

        No per-entry query: the traversal only reads the filesystem and appends rows. Parent links
        and change detection are resolved afterwards, set-based, so nothing here needs an id back
        from the database.

        ``initial_stack`` seeds the pending directories from a resumed run's frontier, so a scan
        interrupted on day two continues from where it stopped rather than re-walking day one.
        """
        section = self.config.section("scanner")
        excluded_names = frozenset(section.get("excluded_names", []))
        excluded_paths = frozenset(section.get("excluded_paths", []))
        batch_size = max(1, int(section.get("batch_size") or SCAN_BATCH_SIZE))
        error_limit = int(section.get("pause_after_consecutive_errors", 0) or 0)
        cycle_cap = max(0, int(section.get("cycle_guard_max_directories", 0) or 0))
        # `stay_on_filesystem` means exactly one thing: do not descend into a directory that lives
        # on a different device from the root. The entry is still recorded — a mount point is part
        # of this drive's inventory — but its contents belong to whatever is mounted there.
        root_device = self._device_of(root) if section.get("stay_on_filesystem") else None
        batch: list[tuple] = []
        processed = 0
        # A run of consecutive unreadable entries is the signature of a drive that dropped mid-scan.
        # Reset by any readable entry, so a few scattered permission errors never trip the breaker.
        consecutive_errors = 0
        cap_noted = False
        # Directory identities already entered, so a bind mount or crafted symlink loop *within one
        # filesystem* cannot be walked forever — stay_on_filesystem only stops cross-device loops.
        visited: set[tuple[int, int]] = set()
        root_identity = self._identity(*self._device_and_inode(root))
        if root_identity is not None:
            visited.add(root_identity)
        # (absolute directory, its path relative to the root, whether it is hidden). "" is the
        # root itself, which is never hidden by virtue of where it happens to be mounted.
        stack: list[tuple[Path, str, bool]] = (
            list(initial_stack) if initial_stack is not None else [(root, "", False)]
        )
        work = self._work
        assert work is not None  # scan() installs the durable work rows before walking
        while stack:
            check_cancelled(self.db, job_id)
            directory, rel_dir, dir_hidden = stack.pop()
            replaying = work.lease(rel_dir)
            try:
                entries, overflow = self._enumerate_directory(directory, SCAN_DIR_SORT_LIMIT)
            except OSError as exc:
                counts["errors"] += 1
                consecutive_errors += 1
                update_job(self.db, job_id, error_count=counts["errors"], current_item=f"{directory}: {exc}")
                if error_limit and consecutive_errors >= error_limit:
                    # Still leased, so a resume reads it again once the fault clears.
                    self._pause_on_error_storm(batch, run_id, counts, processed, job_id, directory, consecutive_errors)
                work.fail(rel_dir, str(exc))
                continue
            if overflow:
                counters.count("directories_streamed_unsorted")
                update_job(self.db, job_id, current_item=f"{directory}: >{SCAN_DIR_SORT_LIMIT} entries, streamed unsorted")
            for dent in entries:
                counters.count("entries_enumerated")
                relative = f"{rel_dir}/{dent.name}" if rel_dir else dent.name
                if dent.name in excluded_names or relative in excluded_paths:
                    continue
                if replaying:
                    # Streamed to the durable staging table each flush, never held as a set, so a
                    # replayed directory of any size reconciles in bounded memory.
                    work.record_seen(rel_dir, relative)
                path = Path(dent.path)
                hidden = dir_hidden or dent.name.startswith(".")
                rec = self.inspect_entry(path, root, dent, relative, hidden)
                batch.append(self._row(rec, run_id, source_root_id, root, path))
                processed += 1
                if rec.read_error:
                    counts["errors"] += 1
                    consecutive_errors += 1
                else:
                    consecutive_errors = 0
                if rec.entry_type == EntryType.FILE:
                    counts["files"] += 1
                    counts["bytes"] += rec.size_bytes
                elif rec.entry_type == EntryType.DIRECTORY:
                    counts["dirs"] += 1
                    descend = root_device is None or rec.device_id == root_device
                    identity = self._identity(rec.device_id, rec.inode_or_file_id)
                    if descend and identity is not None and identity in visited:
                        counters.count("directories_skipped_as_cycles")
                        descend = False
                    if descend:
                        if identity is not None and cycle_cap:
                            if len(visited) < cycle_cap:
                                visited.add(identity)
                            elif not cap_noted:
                                cap_noted = True
                                update_job(self.db, job_id, current_item=f"cycle guard cap reached ({cycle_cap} dirs); descending unguarded")
                        if work.enqueue(relative, hidden, replaying=replaying):
                            stack.append((path, relative, hidden))
                elif rec.entry_type == EntryType.SYMLINK:
                    counts["symlinks"] += 1
                if len(batch) >= batch_size:
                    self._flush(batch, run_id, counts, processed, job_id, str(directory))
                if error_limit and consecutive_errors >= error_limit:
                    self._pause_on_error_storm(batch, run_id, counts, processed, job_id, directory, consecutive_errors)
            # Every entry is staged; the mark commits with the flush that carries the last of them.
            work.complete(rel_dir, replaying)
        # The walk is complete: the last flush commits the final rows and completion marks.
        self._flush(batch, run_id, counts, processed, job_id, str(root))

    def _pause_on_error_storm(self, batch, run_id, counts, processed, job_id, where, consecutive) -> None:
        """Commit what has been read, park the scan as PAUSED, and stop — instead of walking a dead
        drive to the end. Resume re-walks safely (the entry upsert is idempotent)."""
        self._flush(batch, run_id, counts, processed, job_id, str(where))
        update_job(
            self.db,
            job_id,
            "PAUSED",
            current_item=f"paused after {consecutive} consecutive read errors near {where}",
        )
        raise JobPaused(f"scan paused after {consecutive} consecutive read errors")

    # ------------------------------------------------------------ parallel traversal (opt-in)

    def _scan_directory_for_worker(
        self,
        dir_tuple: tuple[Path, str, bool],
        root: Path,
        excluded_names: frozenset[str],
        excluded_paths: frozenset[str],
    ):
        """Read one directory — the pure-I/O half of the walk, run on a worker thread.

        A generator: it yields ``("chunk", listing)`` for each bounded slice of the directory and ends
        with ``("end", overflow, error, truncated)``; ``truncated`` means the read stopped early at the
        consecutive-error limit, so the directory is incomplete and must not count as staged. Touches no database and no shared mutable state: it only
        reads the filesystem (``scandir`` + ``stat``, which release the GIL). Counters are
        process-global and lock-guarded, so enumeration and stat counts are recorded here exactly as
        the serial walk records them.
        """
        directory, rel_dir, dir_hidden = dir_tuple
        try:
            entries, overflow = self._enumerate_directory(directory, SCAN_DIR_SORT_LIMIT)
        except OSError as exc:
            yield "end", False, str(exc), False
            return
        listing: list[tuple[FileStatRecord, str, bool, Path]] = []
        approximate = 0
        error_limit = int(
            self.config.section("scanner").get("pause_after_consecutive_errors", 0) or 0
        )
        consecutive_errors = 0
        truncated = False
        for dent in entries:
            counters.count("entries_enumerated")
            relative = f"{rel_dir}/{dent.name}" if rel_dir else dent.name
            if dent.name in excluded_names or relative in excluded_paths:
                continue
            path = Path(dent.path)
            hidden = dir_hidden or dent.name.startswith(".")
            record = self.inspect_entry(path, root, dent, relative, hidden)
            listing.append((record, relative, hidden, path))
            approximate += 2 * len(relative) + _CHUNK_RECORD_OVERHEAD
            consecutive_errors = consecutive_errors + 1 if record.read_error else 0
            # The main thread owns the global breaker and persists the pause. Bound this worker's
            # read-ahead too, otherwise a wide directory can be inspected in full before the main
            # thread sees the first result and a fast parallel profile defeats the safety limit.
            if error_limit and consecutive_errors >= error_limit:
                truncated = True
                break
            if len(listing) >= SCAN_CHUNK_ENTRIES or approximate >= SCAN_CHUNK_BYTES:
                yield "chunk", listing
                listing = []
                approximate = 0
        if listing:
            yield "chunk", listing
        yield "end", overflow, None, truncated

    def _traverse_parallel(
        self,
        root: Path,
        run_id: int,
        source_root_id: int,
        job_id: int,
        counts: dict,
        initial_stack: list[tuple[Path, str, bool]] | None,
        workers: int,
    ) -> None:
        """Walk the tree with ``workers`` directory readers, all bookkeeping on this thread.

        Only ``scandir``/``stat`` is offloaded; the single writer, the batch, the cycle guard and the
        frontier stay here, so there is exactly one representation of scan state and no SQLite
        connection ever crosses a thread. At ``workers == 1`` the serial walk is used instead, so
        this path is purely additive.

        Resume state is the durable directory work rows (``core/scan_work.py``): child work, entry
        rows and completion marks commit in one transaction at each flush. A directory still in
        flight at an interruption is LEASED, is replayed on resume, and has entries it no longer
        contains reconciled away; the entry upsert makes the replay idempotent.
        """
        import queue
        import threading
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor

        section = self.config.section("scanner")
        excluded_names = frozenset(section.get("excluded_names", []))
        excluded_paths = frozenset(section.get("excluded_paths", []))
        batch_size = max(1, int(section.get("batch_size") or SCAN_BATCH_SIZE))
        error_limit = int(section.get("pause_after_consecutive_errors", 0) or 0)
        cycle_cap = max(0, int(section.get("cycle_guard_max_directories", 0) or 0))
        root_device = self._device_of(root) if section.get("stay_on_filesystem") else None

        batch: list[tuple] = []
        processed = 0
        consecutive_errors = 0
        cap_noted = False
        visited: set[tuple[int, int]] = set()
        root_identity = self._identity(*self._device_and_inode(root))
        if root_identity is not None:
            visited.add(root_identity)
        pending: deque[tuple[Path, str, bool]] = deque(
            initial_stack if initial_stack is not None else [(root, "", False)]
        )
        work = self._work
        assert work is not None  # scan() installs the durable work rows before walking
        # Replayed directories (resumed after an earlier attempt) stream the names they contain to
        # the durable staging table so entries that vanished meanwhile are reconciled, in bounded
        # memory, when the directory completes.
        replaying: set[int] = set()
        # Directories being read right now, keyed by a task token. A directory stays here, and so in
        # the frontier, from submission until its final chunk is staged: an interruption partway
        # through a directory larger than one chunk or one batch re-walks it, never drops its
        # undiscovered tail or subtree.
        inflight: dict[int, tuple[Path, str, bool]] = {}

        def flush(current: str) -> None:
            self._flush(batch, run_id, counts, processed, job_id, current)

        # Bounded hand-off: two chunks per worker may wait, so a fast reader cannot run ahead of the
        # single writer. Workers block on timed puts so a stop request always frees them.
        results: queue.Queue = queue.Queue(maxsize=max(2, 2 * workers))
        stop = threading.Event()

        def read_directory(token: int, dir_tuple: tuple[Path, str, bool]) -> None:
            def put(item) -> bool:
                while not stop.is_set():
                    try:
                        results.put((token, item), timeout=0.1)
                        return True
                    except queue.Full:
                        continue
                return False

            try:
                for item in self._scan_directory_for_worker(
                    dir_tuple, root, excluded_names, excluded_paths
                ):
                    if not put(item):
                        return
            except BaseException as exc:  # noqa: BLE001  forwarded to the coordinator, which re-raises it
                put(("crash", exc))

        tokens = itertools.count()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                last_poll = 0.0
                while pending or inflight:
                    # One control-row read per quarter second, not per chunk: with many small
                    # directories the per-message poll dominated the coordinator.
                    now = time.monotonic()
                    if now - last_poll >= 0.25:
                        last_poll = now
                        check_cancelled(self.db, job_id)
                    while pending and len(inflight) < workers:
                        dir_tuple = pending.popleft()
                        token = next(tokens)
                        inflight[token] = dir_tuple
                        if work.lease(dir_tuple[1]):
                            replaying.add(token)
                        pool.submit(read_directory, token, dir_tuple)
                    try:
                        token, item = results.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    directory, rel_dir, _dir_hidden = inflight[token]
                    kind = item[0]
                    if kind == "crash":
                        raise item[1]
                    if kind == "end":
                        _, overflow, error, truncated = item
                        # The directory stays leased (its work row is not marked DONE) through every
                        # pause below: an interrupted or truncated directory is re-walked on resume.
                        if truncated:
                            self._pause_on_error_storm(batch, run_id, counts, processed, job_id, directory, max(consecutive_errors, error_limit))
                        if error is not None:
                            counts["errors"] += 1
                            consecutive_errors += 1
                            update_job(self.db, job_id, error_count=counts["errors"], current_item=f"{directory}: {error}")
                            if error_limit and consecutive_errors >= error_limit:
                                self._pause_on_error_storm(batch, run_id, counts, processed, job_id, directory, consecutive_errors)
                        del inflight[token]
                        was_replay = token in replaying
                        replaying.discard(token)
                        if error is not None:
                            work.fail(rel_dir, error)
                            continue
                        if overflow:
                            counters.count("directories_streamed_unsorted")
                        # Fully staged: the mark commits with the flush carrying its last rows.
                        work.complete(rel_dir, was_replay)
                        continue
                    children: list[tuple[Path, str, bool]] = []
                    recording = token in replaying
                    for rec, relative, hidden, path in item[1]:
                        if recording:
                            work.record_seen(rel_dir, relative)
                        batch.append(self._row(rec, run_id, source_root_id, root, path))
                        processed += 1
                        if rec.read_error:
                            counts["errors"] += 1
                            consecutive_errors += 1
                        else:
                            consecutive_errors = 0
                        if rec.entry_type == EntryType.FILE:
                            counts["files"] += 1
                            counts["bytes"] += rec.size_bytes
                        elif rec.entry_type == EntryType.DIRECTORY:
                            counts["dirs"] += 1
                            descend = root_device is None or rec.device_id == root_device
                            identity = self._identity(rec.device_id, rec.inode_or_file_id)
                            if descend and identity is not None and identity in visited:
                                counters.count("directories_skipped_as_cycles")
                                descend = False
                            if descend:
                                if identity is not None and cycle_cap:
                                    if len(visited) < cycle_cap:
                                        visited.add(identity)
                                    elif not cap_noted:
                                        cap_noted = True
                                        update_job(self.db, job_id, current_item=f"cycle guard cap reached ({cycle_cap} dirs); descending unguarded")
                                if work.enqueue(relative, hidden, replaying=token in replaying):
                                    children.append((path, relative, hidden))
                        elif rec.entry_type == EntryType.SYMLINK:
                            counts["symlinks"] += 1
                        if len(batch) >= batch_size:
                            # Children found so far are queued first so this flush records them.
                            pending.extend(children)
                            children = []
                            flush(str(directory))
                        if error_limit and consecutive_errors >= error_limit:
                            pending.extend(children)
                            children = []
                            self._pause_on_error_storm(batch, run_id, counts, processed, job_id, directory, consecutive_errors)
                    pending.extend(children)
            except (JobCancelled, JobPaused):
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                stop.set()
        # The walk is complete: the last flush commits the final rows and completion marks.
        self._flush(batch, run_id, counts, processed, job_id, str(root))

    @staticmethod
    def _device_and_inode(path: Path) -> tuple[int | None, int | None]:
        try:
            st = os.stat(path, follow_symlinks=False)
            return st.st_dev, getattr(st, "st_ino", None)
        except OSError:
            return None, None

    @staticmethod
    def _device_of(path: Path) -> int | None:
        try:
            return os.stat(path, follow_symlinks=False).st_dev
        except OSError:
            return None

    @staticmethod
    def _row(rec: FileStatRecord, run_id: int, source_root_id: int, root: Path, path: Path) -> tuple:
        return (
            run_id,
            source_root_id,
            str(root),
            str(rec.path),
            str(rec.relative_path),
            rec.name,
            path.suffix.lower(),
            rec.entry_type,
            int(rec.is_hidden),
            int(rec.is_symlink),
            rec.symlink_target,
            rec.size_bytes,
            rec.device_id,
            rec.inode_or_file_id,
            rec.nlink,
            rec.mode,
            rec.created_at,
            rec.modified_at,
            rec.modified_at_ns,
            rec.metadata_changed_at_ns,
            "ERROR" if rec.read_error else "OK",
            rec.read_error,
        )

    def _flush(
        self,
        batch: list[tuple],
        run_id: int,
        counts: dict,
        processed: int,
        job_id: int,
        current: str,
        frontier: object = None,  # unused: resume state is the directory work rows
    ) -> None:
        """Write one batch and its directory work rows and commit them: the scan's unit of durability."""
        if batch:
            columns = ",".join(_ENTRY_COLUMNS)
            marks = ",".join("?" for _ in _ENTRY_COLUMNS)
            updates = ",".join(
                f"{key}=excluded.{key}"
                for key in _ENTRY_COLUMNS
                if key not in {"scan_run_id", "relative_path"}
            )
            # A real upsert, not INSERT OR REPLACE: replacing deletes the row, cascading away its
            # signatures, content links and classifications and reallocating the id, which is how
            # resume used to destroy verified evidence.
            self.db.connect().executemany(
                f"INSERT INTO filesystem_entries({columns}) VALUES({marks}) "
                f"ON CONFLICT(scan_run_id,relative_path) DO UPDATE SET {updates},"
                "last_seen_at=CURRENT_TIMESTAMP",
                batch,
            )
            batch.clear()
        # Directory work rows commit with the entries they describe: child work, completion marks
        # and vanished-entry reconciliation all land in this transaction or none of them do.
        if self._work is not None:
            self._work.apply(self.db.connect())
        self._checkpoint_counts(run_id, counts)
        self.db.connect().commit()
        update_job(
            self.db,
            job_id,
            processed_count=processed,
            success_count=processed - counts["errors"],
            error_count=counts["errors"],
            current_item=current,
            checkpoint={"scan_run_id": run_id, "processed": processed},
        )
        # A batch that is committed is a safe place to stop, so it is also where a pause/cancel is
        # honoured. The traversal loop above only polls per *directory*, which on a drive with one
        # flat folder of 200k photos is no stop point at all — Cancel then did nothing until the
        # whole tree had been walked.
        check_cancelled(self.db, job_id)

    def _checkpoint_counts(self, run_id: int, counts: dict) -> None:
        self.db.connect().execute(
            "UPDATE scan_runs SET files_seen=?,directories_seen=?,symlinks_seen=?,errors_seen=?,bytes_seen=?,last_checkpoint_at=CURRENT_TIMESTAMP WHERE id=?",
            (*counts.values(), run_id),
        )

    # ----------------------------------------------------- journal-assisted narrowing (opt-in)

    def _load_journal(self, root: Path):
        """The change journal for ``root``, or ``None`` when none is available.

        The adapter is supplied out of tree (``housekeeper.delta.journal_runtime.get_journal``); a
        missing module or any construction failure means "no journal", i.e. a full metadata walk. The
        scanner never fails a scan because the journal does.
        """
        try:
            from .delta.journal_runtime import get_journal
        except ImportError:
            return None
        try:
            return get_journal(root)
        except Exception:  # noqa: BLE001  a journal is best-effort; any failure means full walk
            return None

    @staticmethod
    def _journal_capture(journal) -> tuple[str, str] | None:
        """The journal's ``(volume_id, cursor)`` taken *before* the walk, or ``None`` if unusable.

        Without a durable volume id there is nothing to match a stored cursor against on the next scan,
        and without a cursor there is nothing to store, so either absence disables narrowing entirely.
        """
        caps = getattr(journal, "capabilities", None)
        if caps is None or not (caps.durable_volume_id and caps.reports_directories):
            return None
        try:
            volume = journal.volume_id()
            cursor = journal.current_cursor()
        except Exception:  # noqa: BLE001  a flaky journal must never break the scan
            return None
        if not isinstance(volume, str) or not isinstance(cursor, str) or not volume or not cursor:
            return None
        return volume, cursor

    def _apply_journal_narrowing(
        self,
        root: Path,
        run_id: int,
        previous_id: int,
        source_root_id: int,
        affected: set[str],
    ) -> list[tuple[Path, str, bool]] | None:
        """Validate ``affected``, stage the narrowed baseline, and return the walk's initial stack.

        Returns ``None`` without touching the database whenever narrowing cannot be proven safe, so
        the caller cleanly falls back to a full walk. Otherwise, in one transaction: copies the
        previous run's untouched entries forward, re-``stat``s each surviving top-level affected
        directory's own row, marks the synthetic root DONE, and enqueues only those directories.
        """
        section = self.config.section("scanner")
        excluded_names = frozenset(section.get("excluded_names", []))
        excluded_paths = frozenset(section.get("excluded_paths", []))
        validated = journal_scan.validate_affected_directories(
            self.db,
            root,
            previous_id,
            affected,
            excluded_names=excluded_names,
            excluded_paths=excluded_paths,
        )
        if validated is None:
            return None
        pruned_affected, existing_dirs = validated
        root_dev = self._device_of(root)
        if root_dev is None:
            return None
        seed: list[tuple[str, bool]] = []
        restat: list[tuple] = []
        for rel in sorted(existing_dirs):
            path = root / rel
            hidden = is_hidden_path(Path(rel))
            if hidden:
                return None
            record = self.inspect_entry(path, root, None, rel, hidden)
            if (
                record.read_error
                or record.is_symlink
                or record.entry_type != EntryType.DIRECTORY
                or record.device_id != root_dev
            ):
                return None
            restat.append(self._row(record, run_id, source_root_id, root, path))
            seed.append((rel, hidden))
        conn = self.db.connect()
        journal_scan.copy_unaffected_entries(self.db, previous_id, run_id, pruned_affected)
        if restat:
            self._upsert_entries(conn, restat)
        conn.execute(
            "UPDATE scan_directory_work SET state='DONE',updated_at=CURRENT_TIMESTAMP "
            "WHERE scan_run_id=? AND relative_path=''",
            (run_id,),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO scan_directory_work(scan_run_id,relative_path,hidden,state) "
            "VALUES(?,?,?,'PENDING')",
            [(run_id, rel, int(hidden)) for rel, hidden in seed],
        )
        conn.commit()
        counters.count("journal_narrowed_scans")
        return [(root / rel, rel, hidden) for rel, hidden in seed]

    def _upsert_entries(self, conn, rows: list[tuple]) -> None:
        """Upsert staged entry rows on ``conn`` without committing (the same upsert ``_flush`` uses)."""
        columns = ",".join(_ENTRY_COLUMNS)
        marks = ",".join("?" for _ in _ENTRY_COLUMNS)
        updates = ",".join(
            f"{key}=excluded.{key}"
            for key in _ENTRY_COLUMNS
            if key not in {"scan_run_id", "relative_path"}
        )
        conn.executemany(
            f"INSERT INTO filesystem_entries({columns}) VALUES({marks}) "
            f"ON CONFLICT(scan_run_id,relative_path) DO UPDATE SET {updates},"
            "last_seen_at=CURRENT_TIMESTAMP",
            rows,
        )

    # ---------------------------------------------------------------- set-based diff

    def _id_bounds(self, run_id: int) -> tuple[int | None, int | None]:
        """The ``(min, max)`` entry id of one run — the range the epilogue windows walk."""
        row = self.db.fetch_one(
            "SELECT MIN(id) AS lo, MAX(id) AS hi FROM filesystem_entries WHERE scan_run_id=?",
            (run_id,),
        )
        return (row["lo"], row["hi"]) if row else (None, None)

    def _window_guard(self, job_id: int | None):
        return (lambda: check_cancelled(self.db, job_id)) if job_id else None

    def _link_parents(self, run_id: int, job_id: int | None = None) -> None:
        """Resolve every entry's parent by path, windowed by entry id.

        Doing this afterwards is what lets traversal be a pure append: it no longer needs the
        database to hand back an id before it can descend into a subdirectory. Each entry's parent
        is computed independently, so the id-windowing changes nothing but the transaction size.
        """
        self.db.execute_windowed(
            """UPDATE filesystem_entries SET parent_entry_id=(
                 SELECT p.id FROM filesystem_entries p
                 WHERE p.scan_run_id=filesystem_entries.scan_run_id
                   AND p.relative_path=substr(filesystem_entries.relative_path,1,
                       length(filesystem_entries.relative_path)-length(filesystem_entries.name)-1))
               WHERE scan_run_id=? AND instr(relative_path,'/')>0{window}""",
            (run_id,),
            key="id",
            bounds=self._id_bounds(run_id),
            chunk=SET_OP_CHUNK_ROWS,
            on_window=self._window_guard(job_id),
        )
        self.db.connect().commit()

    def _record_changes(
        self, run_id: int, previous_id: int | None, force_rehash: bool, job_id: int | None = None
    ) -> None:
        conn = self.db.connect()
        if previous_id is None:
            conn.commit()
            return
        guard = self._window_guard(job_id)
        cur_bounds = self._id_bounds(run_id)
        prev_bounds = self._id_bounds(previous_id)
        # 1. What happened to every entry in this run — windowed by cur.id, so the classification of
        #    a billion entries is a sequence of committed steps. `old.id IS NULL` is NEW; the stat
        #    tuple decides UNCHANGED; else CONTENT_POSSIBLY_CHANGED (file) or METADATA_CHANGED. INSERT
        #    OR IGNORE behind UNIQUE(scan_run_id,entry_id): a resumed re-run of a window is a no-op.
        self.db.execute_windowed(
            f"""INSERT OR IGNORE INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status,evidence_json)
                SELECT ?,cur.id,cur.relative_path,
                  CASE WHEN cur.scan_status='ERROR' THEN 'ERROR'
                       WHEN old.id IS NULL THEN 'NEW'
                       WHEN {_UNCHANGED} THEN 'UNCHANGED'
                       WHEN cur.entry_type='file' THEN 'CONTENT_POSSIBLY_CHANGED'
                       ELSE 'METADATA_CHANGED' END,
                  json_object('stat_fingerprint',{_FINGERPRINT_SQL},
                              'prior_entry_id',old.id,'read_error',cur.read_error)
                FROM filesystem_entries cur
                LEFT JOIN filesystem_entries old
                  ON old.scan_run_id=? AND old.relative_path=cur.relative_path
                WHERE cur.scan_run_id=?{{window}}""",
            (run_id, previous_id, run_id),
            key="cur.id",
            bounds=cur_bounds,
            chunk=SET_OP_CHUNK_ROWS,
            on_window=guard,
        )
        if not force_rehash:
            # 2. Copy forward the verified identity of every file that did not change — the whole
            #    point of an incremental scan. Windowed by cur.id; the upsert is already idempotent.
            self.db.execute_windowed(
                f"""INSERT INTO file_signatures(entry_id,quick_hash,full_hash,hash_algorithm,hash_status,hash_error,full_hash_computed_at)
                    SELECT cur.id,s.quick_hash,s.full_hash,s.hash_algorithm,s.hash_status,s.hash_error,s.full_hash_computed_at
                    FROM filesystem_entries cur
                    JOIN filesystem_entries old ON old.scan_run_id=? AND old.relative_path=cur.relative_path
                    JOIN file_signatures s ON s.entry_id=old.id
                    WHERE cur.scan_run_id=? AND cur.entry_type='file' AND s.full_hash IS NOT NULL AND {_UNCHANGED}{{window}}
                    ON CONFLICT(entry_id) DO UPDATE SET quick_hash=excluded.quick_hash,full_hash=excluded.full_hash,
                      hash_algorithm=excluded.hash_algorithm,hash_status=excluded.hash_status,
                      hash_error=excluded.hash_error,full_hash_computed_at=excluded.full_hash_computed_at""",
                (previous_id, run_id),
                key="cur.id",
                bounds=cur_bounds,
                chunk=SET_OP_CHUNK_ROWS,
                on_window=guard,
            )
            self.db.execute_windowed(
                f"""INSERT INTO entry_content_links(entry_id,content_object_id,link_status,size_verified,hash_verified,entry_stat_fingerprint)
                    SELECT cur.id,l.content_object_id,COALESCE(l.link_status,'VERIFIED'),1,1,{_FINGERPRINT_SQL}
                    FROM filesystem_entries cur
                    JOIN filesystem_entries old ON old.scan_run_id=? AND old.relative_path=cur.relative_path
                    JOIN file_signatures s ON s.entry_id=old.id
                    JOIN entry_content_links l ON l.entry_id=old.id
                    WHERE cur.scan_run_id=? AND cur.entry_type='file' AND s.full_hash IS NOT NULL AND {_UNCHANGED}{{window}}
                    ON CONFLICT(entry_id) DO UPDATE SET content_object_id=excluded.content_object_id,
                      link_status=excluded.link_status,entry_stat_fingerprint=excluded.entry_stat_fingerprint,
                      linked_at=CURRENT_TIMESTAMP""",
                (previous_id, run_id),
                key="cur.id",
                bounds=cur_bounds,
                chunk=SET_OP_CHUNK_ROWS,
                on_window=guard,
            )
        # 3. Anything in the previous run with no counterpart here is gone — windowed by old.id.
        #    But a file under a directory this run could NOT enumerate (a FAILED work row) is absent
        #    only because the subtree was unreadable, not because it was deleted. Inferring MISSING
        #    there would let an offline or permission-denied subtree masquerade as a mass deletion,
        #    so those paths are excluded: previous coverage is preserved, never silently retired.
        self.db.execute_windowed(
            """INSERT OR IGNORE INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status,evidence_json)
               SELECT ?,old.id,old.relative_path,'MISSING',json_object('previous_size',old.size_bytes)
               FROM filesystem_entries old LEFT JOIN filesystem_entries current
               ON current.scan_run_id=? AND current.relative_path=old.relative_path
               WHERE old.scan_run_id=? AND current.id IS NULL
                 AND NOT EXISTS(
                   SELECT 1 FROM scan_directory_work w
                   WHERE w.scan_run_id=? AND w.state='FAILED'
                     AND (old.relative_path=w.relative_path
                          OR substr(old.relative_path,1,length(w.relative_path)+1)=w.relative_path||'/')
                 ){window}""",
            (run_id, run_id, previous_id, run_id),
            key="old.id",
            bounds=prev_bounds,
            chunk=SET_OP_CHUNK_ROWS,
            on_window=guard,
        )
        conn = self.db.connect()
        # 4. A changed or vanished entry invalidates any review decision recorded against it.
        conn.execute(
            f"""UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP
                WHERE target_type='ENTRY' AND current=1 AND target_id IN (
                  SELECT old.id FROM filesystem_entries cur
                  JOIN filesystem_entries old ON old.scan_run_id=? AND old.relative_path=cur.relative_path
                  WHERE cur.scan_run_id=? AND NOT ({_UNCHANGED})
                  UNION ALL
                  SELECT entry_id FROM scan_entry_changes WHERE scan_run_id=? AND change_status='MISSING')""",
            (previous_id, run_id, run_id),
        )
        conn.commit()
        # The only genuinely optional part of the diff: rename detection is a heuristic that reads
        # candidate files to confirm itself, where everything above is bookkeeping the rescan needs.
        if self.config.section("incremental").get("detect_renames", True):
            self._detect_moves(run_id, previous_id, force_rehash)

    def _detect_moves(self, run_id: int, previous_id: int, force_rehash: bool) -> None:
        """Promote NEW entries to move/rename candidates. Evidence only, never content reuse."""
        conn = self.db.connect()
        # Same device+inode+size as something in the previous run that is not still at its old
        # path: the strongest available hint short of a full hash.
        conn.execute(
            """UPDATE scan_entry_changes AS fresh SET change_status='MOVED_OR_RENAMED_CANDIDATE',
               evidence_json=json_object('previous_entry_id',old.id,'previous_relative_path',old.relative_path,
               'same_device_inode',1,'same_size',1)
               FROM filesystem_entries current JOIN filesystem_entries old
               ON old.scan_run_id=? AND old.device_id=current.device_id AND old.inode_or_file_id=current.inode_or_file_id
               AND old.size_bytes=current.size_bytes
               WHERE fresh.scan_run_id=? AND fresh.entry_id=current.id AND fresh.change_status='NEW'
               AND NOT EXISTS(SELECT 1 FROM filesystem_entries existing WHERE existing.scan_run_id=? AND existing.relative_path=old.relative_path)""",
            (previous_id, run_id, run_id),
        )
        # A path that returns after having been recorded MISSING keeps that history explicitly.
        conn.execute(
            """UPDATE scan_entry_changes AS fresh SET
               evidence_json=json_patch(fresh.evidence_json,
                 json_object('reappeared_after_missing',json('true'),'previous_entry_id',(
                   SELECT old.id FROM filesystem_entries old JOIN scan_entry_changes change ON change.entry_id=old.id
                   WHERE old.source_root_id=(SELECT source_root_id FROM filesystem_entries WHERE id=fresh.entry_id)
                     AND old.relative_path=fresh.relative_path AND change.change_status='MISSING'
                   ORDER BY change.id DESC LIMIT 1),
                 'requires_full_hash_confirmation',json('true')))
               WHERE fresh.scan_run_id=? AND fresh.change_status='NEW' AND EXISTS(
                 SELECT 1 FROM filesystem_entries old JOIN scan_entry_changes change ON change.entry_id=old.id
                 WHERE old.source_root_id=(SELECT source_root_id FROM filesystem_entries WHERE id=fresh.entry_id)
                   AND old.relative_path=fresh.relative_path AND change.change_status='MISSING')""",
            (run_id,),
        )
        conn.commit()
        if not force_rehash:
            self._quick_hash_rename_candidates(run_id, previous_id)
        # Content that is verifiably the same as something recorded MISSING in this run is the
        # strongest move evidence there is, so it runs last and overwrites the weaker hints.
        conn.execute(
            """UPDATE scan_entry_changes AS fresh SET change_status='MOVED_OR_RENAMED_CANDIDATE',
               evidence_json=json_object('previous_entry_id',(
                   SELECT old.entry_id FROM scan_entry_changes old JOIN entry_content_links old_link ON old_link.entry_id=old.entry_id
                   JOIN entry_content_links fresh_link ON fresh_link.entry_id=fresh.entry_id AND fresh_link.content_object_id=old_link.content_object_id
                   WHERE old.scan_run_id=fresh.scan_run_id AND old.change_status='MISSING' AND old_link.link_status='VERIFIED' AND fresh_link.link_status='VERIFIED' LIMIT 1),
                   'verified_content_match',1)
               WHERE fresh.scan_run_id=? AND fresh.change_status='NEW' AND EXISTS(
                   SELECT 1 FROM scan_entry_changes old JOIN entry_content_links old_link ON old_link.entry_id=old.entry_id
                   JOIN entry_content_links fresh_link ON fresh_link.entry_id=fresh.entry_id AND fresh_link.content_object_id=old_link.content_object_id
                   WHERE old.scan_run_id=fresh.scan_run_id AND old.change_status='MISSING' AND old_link.link_status='VERIFIED' AND fresh_link.link_status='VERIFIED')""",
            (run_id,),
        )
        conn.commit()

    def _quick_hash_rename_candidates(self, run_id: int, previous_id: int) -> None:
        """Quick-hash the few NEW files that could be a rename, and only those.

        Cross-directory moves usually lose inode identity, so a size match against the previous
        run is the funnel. The candidate set is chosen in SQL, so the only files opened are the
        ones a rename could actually explain — the old code hashed a file the first time it saw
        *any* previous-run file of the same size, whatever that size's population.
        """
        section = self.config.section("hashing")
        # These quick hashes are compared against ones the *previous* scan recorded, so they must be
        # computed with that scan's algorithm — a changed default would otherwise turn every rename
        # into a new file rather than into an error.
        algorithm = workspace_hash_algorithm(self.db, section["algorithm"])
        conn = self.db.connect()
        candidates = self.db.fetch_all(
            """SELECT fresh.entry_id,cur.absolute_path,cur.size_bytes
               FROM scan_entry_changes fresh JOIN filesystem_entries cur ON cur.id=fresh.entry_id
               WHERE fresh.scan_run_id=? AND fresh.change_status='NEW' AND cur.entry_type='file'
                 AND EXISTS(SELECT 1 FROM filesystem_entries old JOIN file_signatures s ON s.entry_id=old.id
                            WHERE old.scan_run_id=? AND old.size_bytes=cur.size_bytes AND s.quick_hash IS NOT NULL)
               ORDER BY fresh.entry_id""",
            (run_id, previous_id),
        )
        for candidate in candidates:
            quick = compute_quick_hash(
                Path(candidate["absolute_path"]),
                section["quick_hash_chunk_bytes"],
                section["quick_hash_middle_samples"],
                algorithm,
            )
            if not quick.stable or not quick.digest:
                continue
            match = self.db.fetch_one(
                """SELECT old.id,old.relative_path FROM filesystem_entries old
                   JOIN file_signatures s ON s.entry_id=old.id
                   WHERE old.scan_run_id=? AND old.size_bytes=? AND s.quick_hash=? ORDER BY old.id LIMIT 1""",
                (previous_id, candidate["size_bytes"], quick.digest),
            )
            if not match:
                continue
            conn.execute(
                "INSERT INTO file_signatures(entry_id,quick_hash,hash_algorithm,hash_status) VALUES(?,?,?,'QUICK_MATCH') "
                "ON CONFLICT(entry_id) DO UPDATE SET quick_hash=excluded.quick_hash,hash_algorithm=excluded.hash_algorithm",
                (candidate["entry_id"], quick.digest, algorithm),
            )
            conn.execute(
                """UPDATE scan_entry_changes SET change_status='MOVED_OR_RENAMED_CANDIDATE',
                   evidence_json=json_object('previous_entry_id',?,'previous_relative_path',?,
                   'quick_hash_match',json('true'),'requires_full_hash_confirmation',json('true'))
                   WHERE scan_run_id=? AND entry_id=?""",
                (match["id"], match["relative_path"], run_id, candidate["entry_id"]),
            )
        conn.commit()
