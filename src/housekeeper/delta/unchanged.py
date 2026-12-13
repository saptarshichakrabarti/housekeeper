"""Opt-in reuse of an unchanged inventory on a rescan (``incremental.reuse_unchanged_inventory``).

The ordinary incremental scan is already change-proportional in the *work* it does — unchanged files
keep their verified hashes rather than being re-read — but it still writes a **complete new copy** of
every ``filesystem_entries`` row for the new scan run. On a large tree that nothing has touched, that
rewrite is the entire cost of the rescan: millions of rows copied forward only to be classified
UNCHANGED.

This module eliminates that rewrite for the one case where it is provably pointless: a rescan whose
tree is byte-for-metadata identical to the last completed run. When so, no new scan run is generated at
all — the prior complete run *is* the current inventory, its views already point at it, and the rescan
reduces to a bounded metadata comparison plus a job row recording that the inventory was reused.

Safety is strictly conservative. Reuse happens only when every one of these holds; any doubt falls back
to a normal scan, which rewrites the inventory exactly as before:

* the feature is enabled, the run is incremental, not a resume, and not a forced re-hash;
* there is a previous run that is the **latest** run for this source and is fully healthy and COMPLETE
  (no FAILED/outstanding directory work, no errored entries, no mount crossings — ``is_run_clean``);
* the active configuration fingerprint matches the one that previous run was taken under (so exclusion
  rules, ``stay_on_filesystem`` and every other scan-shaping knob are identical);
* the root is a real directory (not a symlink) with a resolvable, stable physical identity;
* **and** the tree is confirmed unchanged, either by a trusted change journal reporting zero affected
  directories since that run's stored cursor, or — when no trusted journal is available — by a bounded
  streaming metadata walk that re-``stat``s every entry with the scanner's normal semantics (type, size,
  mtime/ctime nanoseconds, device/inode, hidden flag, symlink target, link count, permissions) and
  confirms the set of paths is unchanged with none added, removed, errored, or altered.

The metadata walk holds no inventory in memory: it streams the tree directory by directory and checks
each entry against the previous run's stored row with a single indexed lookup, so its cost is O(stat
calls) with zero inventory writes. The instant anything differs — or any directory cannot be read — it
stops and the caller takes the normal path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import config_fingerprint
from ..constants import EntryType
from ..core import counters
from ..jobs import check_cancelled, create_job, update_job
from . import journal_scan

if TYPE_CHECKING:
    from ..scanner import DriveScanner

#: Columns compared between a freshly-``stat``ed entry and the previous run's stored row. Any
#: difference in any of them means the entry is not provably unchanged, so the rescan falls back to a
#: normal scan. This is a superset of the scanner's ``_UNCHANGED`` reuse predicate: reuse of the whole
#: inventory is a stronger claim than reuse of one signature, so it checks hidden/symlink/permission
#: metadata too, and treats every type (not only files) conservatively.
_COMPARED_COLUMNS = (
    "entry_type",
    "size_bytes",
    "device_id",
    "inode_or_file_id",
    "nlink",
    "mode",
    "is_hidden",
    "is_symlink",
    "symlink_target",
    "modified_at",
    "modified_at_ns",
    "metadata_changed_at_ns",
)

_COMPARE_SELECT = ",".join(_COMPARED_COLUMNS)

#: Freshly-``stat``ed entries buffered before one indexed lookup resolves the whole batch against the
#: previous run's rows. Bounds the walk's memory (at most this many records plus their JSON key list
#: held at once) while amortising query overhead over hundreds of entries instead of paying it per
#: entry. The previous rows for a batch are likewise held only for the duration of that batch.
_METADATA_BATCH = 512


def reuse_unchanged_inventory(
    scanner: DriveScanner,
    root: Path,
    raw_root_fp: str,
    root_fp: str,
    *,
    incremental: bool,
    resuming: bool,
    force_rehash: bool,
    job_id: int | None,
    parent_job_id: int | None,
) -> dict[str, int] | None:
    """Reuse the prior complete run's inventory if the tree is provably unchanged.

    Returns a ``counts`` dict identical in shape to :meth:`DriveScanner.scan`'s when reuse happened —
    in which case **no** new scan run was generated and ``scanner.last_run_id`` points at the reused
    run — or ``None`` to signal the caller to perform a normal scan.
    """
    config = scanner.config
    if config.section("incremental").get("reuse_unchanged_inventory", False) is not True:
        return None
    # Reuse only applies to an ordinary incremental rescan. A resume has outstanding work to finish, a
    # forced re-hash is an explicit request to re-read everything, and a non-incremental scan has no
    # baseline to reuse — each must take the normal path.
    if resuming or force_rehash or not incremental:
        return None

    previous_id = _healthy_baseline(scanner, root, raw_root_fp, root_fp)
    if previous_id is None:
        return None

    decision = _journal_decision(scanner, root, raw_root_fp, previous_id)
    if decision == "changed":
        # A trusted journal says something changed: a normal scan must rewrite the inventory.
        return None
    if decision != "unchanged" and not _tree_matches_previous(
        scanner, root, previous_id, job_id=job_id
    ):
        # No trusted journal continuity — prove it the hard way, by metadata.
        return None

    return _record_reuse(
        scanner, root, root_fp, previous_id, job_id=job_id, parent_job_id=parent_job_id
    )


def _healthy_baseline(
    scanner: DriveScanner, root: Path, raw_root_fp: str, root_fp: str
) -> int | None:
    """The previous run id to reuse, or ``None`` if there is no safe baseline.

    Requires the *latest* run for this source to be the one reused: a newer INTERRUPTED/PAUSED run means
    there is pending work to resume, which reuse must never paper over. That run must be COMPLETE, fully
    healthy, and taken under the current configuration fingerprint.
    """
    db = scanner.db
    latest = db.fetch_one(
        "SELECT id,status,config_hash FROM scan_runs WHERE source_root_fingerprint=? "
        "ORDER BY id DESC LIMIT 1",
        (root_fp,),
    )
    if latest is None or latest["status"] != "COMPLETE":
        return None
    previous_id = int(latest["id"])
    if str(latest["config_hash"] or "") != config_fingerprint(scanner.config):
        return None
    root_dev = scanner._device_of(root)
    if root_dev is None:
        return None
    # The root must be a real directory with a stable physical identity, never a symlink or a
    # replaced/remounted path masquerading as the earlier one.
    root_identity_now = journal_scan.build_root_identity(root, raw_root_fp)
    if root_identity_now is None:
        return None
    # Validate the root's physical identity against the one stored when the previous run completed —
    # independently of the change journal, which may be disabled. Without a stored identity to match
    # (an older run that never recorded one), or if the inode/realpath has since changed, reuse cannot
    # prove the stored inventory still describes *this* directory, so it is refused. This is what stops
    # a replaced or remounted root from being trusted when no journal is in play.
    stored_identity = journal_scan.load_cursor_identity(db, previous_id)
    if stored_identity is None or stored_identity != root_identity_now:
        return None
    if not journal_scan.is_run_clean(
        db, previous_id, require_complete=True, root_device=root_dev
    ):
        return None
    return previous_id


def _journal_decision(
    scanner: DriveScanner, root: Path, raw_root_fp: str, previous_id: int
) -> str:
    """``"unchanged"`` / ``"changed"`` / ``"unknown"`` from a trusted change journal.

    ``"unknown"`` whenever the journal is disabled, unavailable, or cannot be trusted for the whole
    interval since the previous run's stored cursor — the caller then falls back to a metadata walk.
    """
    config = scanner.config
    if config.section("incremental").get("journal_enabled", False) is not True:
        return "unknown"
    root_identity_now = journal_scan.build_root_identity(root, raw_root_fp)
    if root_identity_now is None:
        return "unknown"
    journal = scanner._load_journal(root)
    if journal is None:
        return "unknown"
    if scanner._journal_capture(journal) is None:
        return "unknown"
    affected = journal_scan.resolve_affected(
        journal,
        journal_scan.load_cursor(scanner.db, previous_id),
        config_fingerprint(config),
        full_verification=False,
        stored_root_identity=journal_scan.load_cursor_identity(scanner.db, previous_id),
        root_identity_now=root_identity_now,
    )
    if affected is None:
        return "unknown"
    return "unchanged" if len(affected) == 0 else "changed"


def _tree_matches_previous(
    scanner: DriveScanner, root: Path, previous_id: int, *, job_id: int | None
) -> bool:
    """Stream the tree and confirm it is metadata-identical to ``previous_id``.

    Uses the scanner's own entry semantics (``inspect_entry`` over the same enumerator the walk uses),
    so hidden detection, symlink handling, exclusions, ``stay_on_filesystem`` and cycle guarding behave
    exactly as a real scan. Returns ``True`` only when every entry matches an existing previous-run row,
    nothing is added, nothing errored, and the entry count matches the previous run exactly (which, with
    per-path matching, proves nothing was deleted either). Any mismatch, new/missing path, read error,
    or unreadable directory returns ``False`` so the caller takes the normal path.

    Freshly-``stat``ed entries are compared in bounded batches: rather than one indexed lookup per
    entry, up to ``_METADATA_BATCH`` entries are resolved against the previous run's rows in a single
    indexed ``json_each`` join, keeping memory bounded while removing the per-entry query. Each batch is
    also a pause/cancel checkpoint, so a long walk over a large unchanged tree can be stopped promptly;
    a pause/cancel propagates (it is not swallowed as "unchanged") so no reuse is recorded on it.
    """
    from ..scanner import SCAN_DIR_SORT_LIMIT

    db = scanner.db
    section = scanner.config.section("scanner")
    excluded_names = frozenset(section.get("excluded_names", []))
    excluded_paths = frozenset(section.get("excluded_paths", []))
    cycle_cap = max(0, int(section.get("cycle_guard_max_directories", 0) or 0))
    root_device = scanner._device_of(root) if section.get("stay_on_filesystem") else None

    visited: set[tuple[int, int]] = set()
    root_identity = scanner._identity(*scanner._device_and_inode(root))
    if root_identity is not None:
        visited.add(root_identity)

    # (relative_path, freshly-stat'd record) awaiting one batched comparison. Bounded by
    # ``_METADATA_BATCH`` and emptied by ``_flush`` before it can grow past it.
    pending: list[tuple[str, Any]] = []
    matched = 0

    def _flush() -> bool:
        """Resolve the pending batch against the previous run in one indexed query.

        Returns ``False`` on the first missing or altered entry. May raise ``JobPaused``/
        ``JobCancelled`` from the checkpoint; that propagates so the caller settles the job rather
        than treating a stop as proof of no change.
        """
        nonlocal matched
        if not pending:
            return True
        if job_id is not None:
            check_cancelled(db, job_id)
        keys = json.dumps([rel for rel, _ in pending])
        rows = db.fetch_all(
            f"SELECT relative_path,{_COMPARE_SELECT} FROM filesystem_entries "
            "WHERE scan_run_id=? AND relative_path IN (SELECT value FROM json_each(?))",
            (previous_id, keys),
        )
        by_path = {row["relative_path"]: row for row in rows}
        for rel, rec in pending:
            prev = by_path.get(rel)
            if prev is None or not _entry_identical(rec, prev):
                return False
        matched += len(pending)
        pending.clear()
        return True

    stack: list[tuple[Path, str, bool]] = [(root, "", False)]
    while stack:
        directory, rel_dir, dir_hidden = stack.pop()
        # One try spans enumeration *and* iteration: a lazy enumerator (e.g. the native walk) may raise
        # part-way through the loop, not only at the opening call. Either is uncertainty — fall back.
        try:
            entries, _overflow = scanner._enumerate_directory(directory, SCAN_DIR_SORT_LIMIT)
            for dent in entries:
                relative = f"{rel_dir}/{dent.name}" if rel_dir else dent.name
                if dent.name in excluded_names or relative in excluded_paths:
                    continue
                path = Path(dent.path)
                hidden = dir_hidden or dent.name.startswith(".")
                rec = scanner.inspect_entry(path, root, dent, relative, hidden)
                if rec.read_error:
                    return False
                pending.append((relative, rec))
                if rec.entry_type == EntryType.DIRECTORY:
                    descend = root_device is None or rec.device_id == root_device
                    identity = scanner._identity(rec.device_id, rec.inode_or_file_id)
                    if descend and identity is not None and identity in visited:
                        descend = False
                    if descend:
                        if identity is not None and cycle_cap and len(visited) < cycle_cap:
                            visited.add(identity)
                        stack.append((path, relative, hidden))
                if len(pending) >= _METADATA_BATCH and not _flush():
                    return False
        except OSError:
            return False  # an unreadable directory or failing enumerator is uncertainty — fall back
    if not _flush():
        return False
    total_row = db.fetch_one(
        "SELECT COUNT(*) AS n FROM filesystem_entries WHERE scan_run_id=? AND relative_path<>''",
        (previous_id,),
    )
    previous_total = int(total_row["n"]) if total_row else -1
    return matched == previous_total


def _entry_identical(rec: Any, prev: Any) -> bool:
    """True iff a freshly-``stat``ed record equals the previous run's stored row in every compared field."""
    return (
        str(rec.entry_type) == (prev["entry_type"] or "")
        and _same(rec.size_bytes, prev["size_bytes"])
        and _same(rec.device_id, prev["device_id"])
        and _same(rec.inode_or_file_id, prev["inode_or_file_id"])
        and _same(rec.nlink, prev["nlink"])
        and _same(rec.mode, prev["mode"])
        and int(bool(rec.is_hidden)) == int(prev["is_hidden"] or 0)
        and int(bool(rec.is_symlink)) == int(prev["is_symlink"] or 0)
        and _same(rec.symlink_target, prev["symlink_target"])
        and _same(rec.modified_at, prev["modified_at"])
        and _same(rec.modified_at_ns, prev["modified_at_ns"])
        and _same(rec.metadata_changed_at_ns, prev["metadata_changed_at_ns"])
    )


def _same(current: Any, stored: Any) -> bool:
    """Compare a freshly-stat'd value against a stored one, treating only ``None``==``None`` as a null match."""
    if current is None or stored is None:
        return current is None and stored is None
    return current == stored


def _record_reuse(
    scanner: DriveScanner,
    root: Path,
    root_fp: str,
    previous_id: int,
    *,
    job_id: int | None,
    parent_job_id: int | None,
) -> dict[str, int]:
    """Point the scan at the reused run, settle its job, and return the previous run's totals.

    No ``filesystem_entries`` rows are written and no new ``scan_runs`` row is created: the reused run
    is already this source's current inventory (``latest_complete_scan_run_id`` and the current views
    already resolve to it). Only the source's ``last_seen`` bookkeeping and a COMPLETED job row — which
    an operator and the reaper read as "a scan happened and reused an unchanged inventory" — are written.
    """
    db = scanner.db
    conn = db.connect()
    conn.execute(
        "UPDATE source_roots SET last_seen_at=CURRENT_TIMESTAMP,last_mount_path=? "
        "WHERE source_fingerprint=?",
        (str(root), root_fp),
    )
    conn.commit()

    row = db.fetch_one(
        "SELECT files_seen,directories_seen,symlinks_seen,errors_seen,bytes_seen "
        "FROM scan_runs WHERE id=?",
        (previous_id,),
    )
    counts = {
        "files": int(row["files_seen"] or 0) if row else 0,
        "dirs": int(row["directories_seen"] or 0) if row else 0,
        "symlinks": int(row["symlinks_seen"] or 0) if row else 0,
        "errors": 0,
        "bytes": int(row["bytes_seen"] or 0) if row else 0,
    }

    job_id = job_id or create_job(
        db,
        "SCAN",
        {"source_root": str(root), "incremental": True, "reused_unchanged_inventory": True},
        config_fingerprint(scanner.config),
        parent_job_id=parent_job_id,
    )
    update_job(db, job_id, "RUNNING")
    entries_processed = counts["files"] + counts["dirs"] + counts["symlinks"]
    update_job(
        db,
        job_id,
        "COMPLETED",
        processed_count=entries_processed,
        success_count=entries_processed,
        current_item=f"reused unchanged inventory from scan run {previous_id}",
        checkpoint={"scan_run_id": previous_id, "reused_unchanged_inventory": True},
    )
    scanner.last_run_id = previous_id
    # Flag the reuse on the scanner (never inside ``counts``, whose shape callers assert on) so a
    # user-facing caller such as quickstart knows this rescan generated no new run: the newest run's
    # own ``scan_entry_changes`` describe what changed when *it* was first taken, not this rescan, so
    # reporting them would surface stale changes for a run that in fact changed nothing.
    scanner.reused_unchanged_inventory = True
    counters.count("inventory_reused_unchanged")
    return counts
