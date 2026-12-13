"""Journal-assisted narrowed rescans for the legacy scanner (opt-in).

A filesystem change journal (USN journal, FSEvents, fanotify; see :mod:`housekeeper.delta.journal`)
only ever *narrows which directories the scanner visits*. It never authorises skipping verification:
a narrowed run still produces a **complete** inventory for the new scan run. Entries under directories
the journal did not report are copied forward from the previous completed run with their recorded
stats, the reported directories (and, through ordinary descent, their subtrees) are walked fresh, and
the scanner's existing set-based change detection then classifies the whole run exactly as a full
walk would — unchanged paths UNCHANGED (their verified signatures reused), vanished ones MISSING, new
ones NEW.

Every doubt falls back to a full metadata walk. The caller must do so when:

* the journal is unavailable, reports no durable volume id, or its current volume differs from the one
  the stored cursor was taken on;
* the journal raises :class:`~housekeeper.delta.journal.JournalGap` (reset, wrap, remount) — it can no
  longer vouch for the whole interval since the cursor;
* the operator asked for explicit full verification (``force_rehash``);
* the configuration changed since the stored cursor was taken;
* the run is a resume, or there is no previous completed run to copy forward from.

The cursor is captured *before* the walk and stored only once the run completes, keyed by that run
(:func:`store_cursor`). Capturing before the walk means a change racing the walk is re-examined by the
next scan rather than missed; storing only on completion means an interrupted run never advances the
cursor past events it did not inventory.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Iterable
from pathlib import Path, PurePosixPath, PureWindowsPath

from ..path_utils import descendant_path_range, is_within, normalize_absolute_path
from .journal import ChangeJournal, directories_to_visit

#: Columns copied verbatim from the previous run's entry into the new run. ``scan_run_id`` is set to
#: the new run; ``parent_entry_id`` is deliberately omitted (the scanner's ``_link_parents`` recomputes
#: it by path for the new run), and ``id``/``first_seen_at``/``last_seen_at`` are left to their defaults.
#: Every stat column the change detector compares (type, size, mtime, device, inode, the nanosecond
#: times) is carried across unchanged, so a copied entry classifies as UNCHANGED against its origin.
_COPY_COLUMNS = (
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
    "owner",
    "group_name",
    "created_at",
    "modified_at",
    "metadata_changed_at",
    "modified_at_ns",
    "metadata_changed_at_ns",
    "accessed_at",
    "birth_time_available",
    "scan_status",
    "read_error",
)

_CURSOR_TABLE = (
    "CREATE TABLE IF NOT EXISTS scan_journal_cursors("
    "scan_run_id INTEGER PRIMARY KEY REFERENCES scan_runs(id) ON DELETE CASCADE,"
    "volume_id TEXT NOT NULL, cursor TEXT NOT NULL, config_hash TEXT NOT NULL,"
    "root_identity TEXT NOT NULL DEFAULT '',"
    "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
)


def ensure_cursor_table(db) -> None:
    """Create the journal-cursor table if it is missing, and commit it.

    Done once, before the walk, so :func:`store_cursor` can run as a bare INSERT inside the scanner's
    completion transaction without issuing DDL there.
    """
    conn = db.connect()
    conn.execute(_CURSOR_TABLE)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(scan_journal_cursors)").fetchall()}
    if "root_identity" not in columns:
        conn.execute(
            "ALTER TABLE scan_journal_cursors ADD COLUMN root_identity TEXT NOT NULL DEFAULT ''"
        )
    conn.commit()


def build_root_identity(root: Path, root_fingerprint: str) -> str | None:
    """Durable physical identity of ``root``, or ``None`` if ``root`` is not a real directory.

    Captures the raw source-root fingerprint (before any ``last_mount_path`` association override),
    ``lstat`` device/inode, and canonical ``realpath`` so a replaced, remounted, or symlinked root
    never narrows against an earlier directory's inventory.
    """
    if not root_fingerprint:
        return None
    try:
        lst = os.lstat(root)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            return None
        resolved = os.path.realpath(root)
        st = os.stat(resolved)
    except OSError:
        return None
    if st.st_dev != lst.st_dev or st.st_ino != lst.st_ino:
        return None
    payload = json.dumps(
        {
            "fp": root_fingerprint,
            "dev": lst.st_dev,
            "ino": lst.st_ino,
            "realpath": resolved,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_cursor(db, run_id: int | None) -> tuple[str, str, str] | None:
    """The ``(volume_id, cursor, config_hash)`` stored for ``run_id``, or ``None`` if there is none.

    Ensures the table exists first, so the very first journal-assisted scan (no table yet) simply reads
    back ``None`` and takes a full walk.
    """
    if run_id is None:
        return None
    ensure_cursor_table(db)
    row = db.fetch_one(
        "SELECT volume_id, cursor, config_hash FROM scan_journal_cursors WHERE scan_run_id=?",
        (run_id,),
    )
    if row is None:
        return None
    return str(row["volume_id"]), str(row["cursor"]), str(row["config_hash"])


def load_cursor_identity(db, run_id: int | None) -> str | None:
    """The ``root_identity`` stored for ``run_id``, or ``None`` if missing or empty."""
    if run_id is None:
        return None
    ensure_cursor_table(db)
    row = db.fetch_one(
        "SELECT root_identity FROM scan_journal_cursors WHERE scan_run_id=?",
        (run_id,),
    )
    if row is None or not row["root_identity"]:
        return None
    return str(row["root_identity"])


def store_cursor(
    db,
    run_id: int,
    volume_id: str,
    cursor: str,
    config_hash: str,
    root_identity: str = "",
) -> None:
    """Record the pre-walk cursor for a completed, error-free run. Does **not** commit.

    Called inside the scanner's single completion transaction, so the cursor becomes visible only when —
    and atomically with — the run being marked COMPLETE. An interrupted run or a run with FAILED
    directories or read errors never reaches here, so its cursor is never stored and the next scan
    re-derives changes from the last genuinely complete run.
    """
    db.connect().execute(
        "INSERT INTO scan_journal_cursors"
        "(scan_run_id, volume_id, cursor, config_hash, root_identity) "
        "VALUES(?,?,?,?,?) ON CONFLICT(scan_run_id) DO UPDATE SET "
        "volume_id=excluded.volume_id, cursor=excluded.cursor, "
        "config_hash=excluded.config_hash, root_identity=excluded.root_identity, "
        "created_at=CURRENT_TIMESTAMP",
        (run_id, volume_id, cursor, config_hash, root_identity),
    )


def is_run_clean(
    db,
    run_id: int,
    *,
    require_complete: bool = True,
    root_device: int | None = None,
) -> bool:
    """True iff ``run_id`` finished without errors, FAILED/outstanding dirs, or mount crossings."""
    run = db.fetch_one(
        "SELECT status, completed_at, errors_seen FROM scan_runs WHERE id=?",
        (run_id,),
    )
    if run is None:
        return False
    if require_complete and (run["status"] != "COMPLETE" or run["completed_at"] is None):
        return False
    if int(run["errors_seen"] or 0) != 0:
        return False
    bad_work = db.fetch_one(
        "SELECT COUNT(*) AS n FROM scan_directory_work WHERE scan_run_id=? AND state<>'DONE'",
        (run_id,),
    )
    if bad_work is not None and int(bad_work["n"]) > 0:
        return False
    bad_entries = db.fetch_one(
        "SELECT COUNT(*) AS n FROM filesystem_entries "
        "WHERE scan_run_id=? AND (scan_status='ERROR' OR read_error IS NOT NULL)",
        (run_id,),
    )
    if bad_entries is not None and int(bad_entries["n"]) > 0:
        return False
    if root_device is not None:
        cross_mount = db.fetch_one(
            "SELECT COUNT(*) AS n FROM filesystem_entries "
            "WHERE scan_run_id=? AND device_id IS NOT NULL AND device_id<>?",
            (run_id, root_device),
        )
        if cross_mount is not None and int(cross_mount["n"]) > 0:
            return False
    return True


def is_safe_affected_path(raw: object) -> bool:
    """True iff ``raw`` is a canonical, non-root, non-escaping, non-hidden relative directory path."""
    if not isinstance(raw, str) or not raw:
        return False
    if "\x00" in raw or "\\" in raw:
        return False
    if raw.startswith("/") or raw.endswith("/"):
        return False
    if PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        return False
    if PureWindowsPath(raw).drive:
        return False
    for part in raw.split("/"):
        if not part or part in (".", ".."):
            return False
        if part.startswith("."):
            return False
    return True


def _is_excluded_path(
    rel: str,
    excluded_names: frozenset[str],
    excluded_paths: frozenset[str],
) -> bool:
    prefix = ""
    for part in rel.split("/"):
        if part in excluded_names:
            return True
        prefix = f"{prefix}/{part}" if prefix else part
        if prefix in excluded_paths:
            return True
    return False


def _prune_descendants(paths: set[str]) -> set[str]:
    """Drop any path that already has a strict ancestor in ``paths``."""
    pruned: set[str] = set()
    for rel in sorted(paths):
        prefix = ""
        covered = False
        for part in rel.split("/")[:-1]:
            prefix = f"{prefix}/{part}" if prefix else part
            if prefix in pruned:
                covered = True
                break
        if not covered:
            pruned.add(rel)
    return pruned


def resolve_affected(
    journal: ChangeJournal,
    stored: tuple[str, str, str] | None,
    config_hash_now: str,
    *,
    full_verification: bool,
    stored_root_identity: str | None = None,
    root_identity_now: str | None = None,
) -> set[str] | None:
    """The directories a narrowed walk may restrict itself to, or ``None`` to force a full walk.

    ``None`` whenever narrowing cannot be trusted: no stored cursor, explicit full verification,
    missing journal capabilities, changed root identity, a configuration change since the cursor was
    taken, a volume mismatch, any ``JournalGap`` or journal error, or any unsafe/ambiguous path.
    """
    if stored is None or full_verification:
        return None
    caps = getattr(journal, "capabilities", None)
    if caps is None or not (caps.durable_volume_id and caps.reports_directories):
        return None
    if root_identity_now is not None and (
        not stored_root_identity or stored_root_identity != root_identity_now
    ):
        return None
    volume, cursor, config_hash = stored
    if config_hash != config_hash_now:
        return None
    try:
        raw = directories_to_visit(journal, volume, cursor, full_verification=False)
    except Exception:  # noqa: BLE001 — any journal error falls back conservatively to full walk
        return None
    if raw is None:
        return None
    for item in raw:
        if not is_safe_affected_path(item):
            return None
    return raw


def validate_affected_directories(
    db,
    root: Path,
    previous_id: int,
    affected: Iterable[object],
    *,
    excluded_names: frozenset[str] = frozenset(),
    excluded_paths: frozenset[str] = frozenset(),
) -> tuple[set[str], set[str]] | None:
    """Validate ``affected`` against ``root`` and ``previous_id`` before any DB narrowing writes.

    Returns ``(pruned_affected, existing_dirs)`` when narrowing is provably safe, or ``None`` to
    force a full walk. Rejects:

    * incomplete, errored, or cross-mount previous scans;
    * non-directory or symlink roots;
    * absolute, parent-traversing, drive-qualified, escaping, hidden, or excluded paths;
    * symlink or non-directory ancestors, mount crossings, and unreported modified/missing ancestors;
    * non-directory or symlink targets, unreadable targets, or ambiguous deletions.
    """
    try:
        root_st = os.lstat(root)
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            return None
        root_resolved = Path(os.path.realpath(root))
        resolved_st = os.stat(root_resolved)
    except OSError:
        return None
    if resolved_st.st_dev != root_st.st_dev or resolved_st.st_ino != root_st.st_ino:
        return None
    root_dev = root_st.st_dev
    if not is_run_clean(db, previous_id, require_complete=True, root_device=root_dev):
        return None

    excluded_paths_norm = frozenset(p.strip("/") for p in excluded_paths if p) | excluded_paths
    raw_set: set[str] = set()
    for item in affected:
        if not is_safe_affected_path(item):
            return None
        assert isinstance(item, str)
        if _is_excluded_path(item, excluded_names, excluded_paths_norm):
            return None
        candidate = normalize_absolute_path(root / item)
        if candidate == root or not is_within(candidate, root):
            return None
        raw_set.add(item)

    if not raw_set:
        return set(), set()

    for rel in sorted(raw_set):
        parts = rel.split("/")
        anc_prefix = ""
        ancestor_missing_reported = False
        for part in parts[:-1]:
            anc_prefix = f"{anc_prefix}/{part}" if anc_prefix else part
            anc_path = root / anc_prefix
            try:
                anc_st = os.lstat(anc_path)
            except FileNotFoundError:
                if anc_prefix not in raw_set:
                    return None
                ancestor_missing_reported = True
                break
            except OSError:
                return None
            if stat.S_ISLNK(anc_st.st_mode) or not stat.S_ISDIR(anc_st.st_mode):
                return None
            if anc_st.st_dev != root_dev:
                return None
            try:
                anc_resolved = Path(os.path.realpath(anc_path))
            except OSError:
                return None
            if anc_resolved == root_resolved or not is_within(anc_resolved, root_resolved):
                return None
            if anc_prefix not in raw_set:
                prev_anc = db.fetch_one(
                    "SELECT entry_type, device_id, inode_or_file_id, "
                    "modified_at_ns, metadata_changed_at_ns "
                    "FROM filesystem_entries WHERE scan_run_id=? AND relative_path=?",
                    (previous_id, anc_prefix),
                )
                if prev_anc is None or prev_anc["entry_type"] != "directory":
                    return None
                if (
                    prev_anc["device_id"] != anc_st.st_dev
                    or prev_anc["inode_or_file_id"] != getattr(anc_st, "st_ino", None)
                    or prev_anc["modified_at_ns"] != getattr(anc_st, "st_mtime_ns", None)
                    or prev_anc["metadata_changed_at_ns"] != getattr(anc_st, "st_ctime_ns", None)
                ):
                    return None

        if ancestor_missing_reported:
            continue

        target = root / rel
        try:
            target_st = os.lstat(target)
        except FileNotFoundError:
            if "/" in rel:
                parent_rel = rel.rsplit("/", 1)[0]
                if parent_rel not in raw_set:
                    return None
            continue
        except OSError:
            return None
        if stat.S_ISLNK(target_st.st_mode) or not stat.S_ISDIR(target_st.st_mode):
            return None
        if target_st.st_dev != root_dev:
            return None
        try:
            target_resolved = Path(os.path.realpath(target))
        except OSError:
            return None
        if target_resolved == root_resolved or not is_within(target_resolved, root_resolved):
            return None

    pruned = _prune_descendants(raw_set)
    existing: set[str] = set()
    for rel in sorted(pruned):
        target = root / rel
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_dev != root_dev:
            return None
        existing.add(rel)

    return pruned, existing


def copy_unaffected_entries(db, previous_id: int, run_id: int, affected: Iterable[str]) -> None:
    """Stage the previous run's untouched entries into ``run_id``. Does **not** commit.

    The whole previous inventory is copied forward, then every reported directory and its subtree is
    deleted again — those are walked fresh. Each removal is an indexed half-open range on the
    ``(scan_run_id, relative_path)`` key, so it is proportional to the reported subtree, not the
    inventory. Run inside the scanner's single narrowing transaction, so a crash leaves the new run with
    no entries at all rather than a half-copied one.
    """
    prefixes = list(affected)
    for prefix in prefixes:
        if not is_safe_affected_path(prefix):
            raise ValueError(f"unsafe affected directory path: {prefix!r}")
    conn = db.connect()
    select = ",".join(_COPY_COLUMNS)
    conn.execute(
        f"INSERT INTO filesystem_entries(scan_run_id,{select}) "
        f"SELECT ?,{select} FROM filesystem_entries "
        "WHERE scan_run_id=? AND relative_path<>''",
        (run_id, previous_id),
    )
    for prefix in prefixes:
        low, high = descendant_path_range(prefix)
        conn.execute(
            "DELETE FROM filesystem_entries WHERE scan_run_id=? AND "
            "(relative_path=? OR (relative_path>=? AND relative_path<?))",
            (run_id, prefix, low, high),
        )
