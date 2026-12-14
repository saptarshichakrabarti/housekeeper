"""Read-only restore selection preview (C2).

Identity comes from the ``move_transactions`` rows (the trusted receipt), never from a JSONL file
the caller names.  Nothing is written, moved or hashed outside the recorded paths.  The per-file
checks mirror ``restore.restore_transaction`` so a preview never promises what execution refuses.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

from .constants import LEGACY_HASH_ALGORITHM
from .guarded_evidence import probe

_CHUNK = 500  # bounded IN (...) lists, well under SQLite's variable limit
MAX_ENTRIES = 10_000  # selection cap: a preview is a review step, not a bulk query
_READ = 8_388_608

#: Statuses on which restore would proceed.
RESTORABLE = "READY"


_IDENT = ("size", "dev", "ino", "mtime_ns")


def _ident(p: dict | None) -> list | None:
    """Observed identity of a probed path, or ``None`` if never reached."""
    return None if p is None else [p["state"], *(p.get(k) for k in _IDENT)]


def _classify(row: dict) -> tuple[str, str, list | None, list | None]:
    """Return (status, reason, review identity, original identity) for one receipt row.

    Every path is read through guarded descriptors (no links followed, size and hash taken from
    the opened file), and only recorded paths are touched.
    """
    if row["status"] != "MOVED":
        return "NOT_MOVED", f"Transfer status is {row['status']}; nothing to restore.", None, None
    if row["restore_status"] == "RESTORED" or row["restored_at"]:
        return "ALREADY_RESTORED", "This row was already restored.", None, None
    algorithm = row["expected_hash_algorithm"] or LEGACY_HASH_ALGORITHM
    expected, size = row["expected_hash"], row["expected_size"]
    if not expected or size is None:
        return "NO_RECORDED_IDENTITY", "The receipt row has no recorded hash or size to verify against.", None, None
    rv = probe(row["destination_path"], algorithm, expected, size)
    ri = _ident(rv)
    s = rv["state"]
    # An unreachable parent may be an unmounted volume: unavailable, never proof of absence.
    if s == "UNAVAILABLE":
        return "UNAVAILABLE", "Review location could not be inspected (volume offline?).", ri, None
    if s == "UNSAFE":
        return "UNSAFE_SOURCE", "Review copy is a link, not a plain file, has multiple links or changed while read.", ri, None
    if s == "ABSENT":
        return "MISSING_REVIEW_COPY", "Review copy is missing.", ri, None
    if s != "VERIFIED":
        return "HASH_MISMATCH", "Review copy no longer matches the recorded size or hash.", ri, None
    ov = probe(row["source_path"], algorithm, expected, size)
    oi, s = _ident(ov), ov["state"]
    if s == "UNAVAILABLE":
        return "UNAVAILABLE", "Original location could not be inspected (volume offline?).", ri, oi
    if s == "UNSAFE":
        return "UNSAFE_DESTINATION", "Original path is a link, special file, or has multiple links; both kept.", ri, oi
    if s == "VERIFIED":
        return "ALREADY_SATISFIED", "A matching file is already at the original path.", ri, oi
    if s != "ABSENT":
        return "DESTINATION_EXISTS", "Original path is occupied by different content; both kept.", ri, oi
    return RESTORABLE, "Review copy verified; original path is free.", ri, oi


def preview_restore(database, transaction_run_id: str, entry_ids=None) -> dict:
    """Preview restoring a transaction (``entry_ids=None``) or a selection of ``source_entry_id``s."""
    path = Path(getattr(database, "path", database))
    wanted = None if entry_ids is None else sorted({int(i) for i in entry_ids})
    if wanted is not None and len(wanted) > MAX_ENTRIES:
        raise ValueError(f"selection exceeds {MAX_ENTRIES} entries")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM move_transactions WHERE transaction_run_id=?"
        if wanted is None:
            rows = [dict(r) for r in conn.execute(sql + " ORDER BY id LIMIT ?", (transaction_run_id, MAX_ENTRIES + 1))]
        else:
            rows = []
            for i in range(0, len(wanted), _CHUNK):
                part = wanted[i : i + _CHUNK]
                marks = ",".join("?" * len(part))
                found = conn.execute(
                    f"{sql} AND source_entry_id IN ({marks}) ORDER BY id",
                    (transaction_run_id, *part),
                )
                rows += [dict(r) for r in found]
            rows.sort(key=lambda r: r["id"])
        if len(rows) > MAX_ENTRIES:
            raise ValueError(f"More than {MAX_ENTRIES} rows. Use --entry to inspect a smaller selection.")
        known = bool(
            rows
            or conn.execute(
                "SELECT 1 FROM move_transactions WHERE transaction_run_id=? LIMIT 1",
                (transaction_run_id,),
            ).fetchone()
        )
    finally:
        conn.close()

    files = []
    for row in rows:
        status, reason, review_id, original_id = _classify(row)
        files.append(
            {
                "review_identity": review_id,
                "original_identity": original_id,
                "row_id": row["id"],
                "entry_id": row["source_entry_id"],
                "original_path": row["source_path"],
                "review_path": row["destination_path"],
                "expected_size": row["expected_size"],
                "expected_hash": row["expected_hash"],
                "hash_algorithm": row["expected_hash_algorithm"] or LEGACY_HASH_ALGORITHM,
                "status": status,
                "restorable": status == RESTORABLE,
                "reason": reason,
            }
        )
    missing = (
        []
        if wanted is None
        else sorted(set(wanted) - {r["entry_id"] for r in files})
    )
    counts: dict[str, int] = {}
    for f in files:
        counts[f["status"]] = counts.get(f["status"], 0) + 1
    # Binds a later confirmation to exactly these rows and observed states.
    binding = hashlib.sha256(
        json.dumps(
            [
                (
                    f["row_id"], f["entry_id"], f["original_path"], f["review_path"],
                    f["expected_hash"], f["hash_algorithm"], f["expected_size"], f["status"],
                    f["review_identity"], f["original_identity"],
                )
                for f in files
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return {
        "read_only": True,
        "transaction_run_id": transaction_run_id,
        "transaction_found": known,
        "scope": "transaction" if wanted is None else "selection",
        "files": files,
        "unmatched_entry_ids": missing,
        "counts": counts,
        "restorable_count": counts.get(RESTORABLE, 0),
        "can_restore_all": bool(files) and not missing and counts.get(RESTORABLE, 0) == len(files),
        "selection_digest": binding,
    }
