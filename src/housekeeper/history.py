"""Read-only History and interrupted-transfer reconciliation.

Nothing here writes to the database, the manifests or any inventoried path. The database is opened
with ``mode=ro``; files are only ``lstat``-ed and hashed after a no-symlink check.
"""

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .constants import LEGACY_HASH_ALGORITHM
from .guarded_evidence import presence, probe, read_receipt

_UNFINISHED = {"PLANNED", "PREPARED"}
_RUN_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_ROW_SQL = """SELECT id,transaction_run_id,source_entry_id,source_path,destination_path,expected_size,
   expected_hash,expected_hash_algorithm,status,started_at,completed_at,error,restored_at,restore_status
   FROM move_transactions"""


def _open_ro(database) -> sqlite3.Connection:
    path = Path(database.path)
    if not path.is_file():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _receipt_rel(run_id: str) -> str:
    if not _RUN_ID.match(run_id) or run_id in {".", ".."}:
        raise ValueError("invalid transaction run id")
    return f"manifests/{run_id}.jsonl"


def _receipt(database, run_id: str) -> dict:
    rel = _receipt_rel(run_id)
    anchor = Path(database.path).parent
    state = presence(rel, anchor)
    return {"path": str(anchor / rel), "present": state == "OK", "state": state}


def history(database) -> dict:
    """Context for the ``history`` template variable. Dry runs are kept in their own list."""
    with closing(_open_ro(database)) as conn:
        rows = [dict(r) for r in conn.execute(_ROW_SQL + " ORDER BY id")]
    runs: dict[str, dict] = {}
    for r in rows:
        run = runs.setdefault(
            r["transaction_run_id"],
            {"run_id": r["transaction_run_id"], "started_at": r["started_at"], "files": []},
        )
        run["files"].append(
            {
                "id": r["id"],
                "status": r["status"],
                "original_path": r["source_path"],
                "staged_path": r["destination_path"],
                "reason": r["error"],
                "verified_at": r["completed_at"],
                "restore_status": r["restore_status"],
                "restored_at": r["restored_at"],
            }
        )
    out: dict[str, list[dict]] = {"runs": [], "dry_runs": []}
    for run in runs.values():
        statuses = [f["status"] for f in run["files"]]
        counts: dict[str, int] = {}
        for s in statuses:
            counts[s or ""] = counts.get(s or "", 0) + 1
        dry = all(s == "DRY_RUN" for s in statuses)
        unfinished = any(s in _UNFINISHED for s in statuses)
        run.update(
            counts=counts,
            dry_run=dry,
            unfinished=unfinished,
            receipt=_receipt(database, run["run_id"]),
            # Recovery is only ever a pointer to the read-only CLI inspection.
            recovery_action=(
                f"housekeeper reconcile {run['run_id']}" if unfinished or "FAILED" in counts else None
            ),
        )
        out["dry_runs" if dry else "runs"].append(run)
    for items in out.values():
        items.reverse()  # newest first
    return out


def _log_records(data: bytes) -> tuple[list[dict], int]:
    """Parse JSONL tolerantly; return (records, unreadable_line_count)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [], 1
    records, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                records.append(rec)
            else:
                bad += 1
        except ValueError:
            bad += 1
    return records, bad


def _classify(row: dict, src: dict, dst: dict, log_status: str | None) -> tuple[str, str]:
    s, d = src["state"], dst["state"]
    if "UNAVAILABLE" in (s, d):
        return "UNAVAILABLE", "Reconnect the drive or resolve its identity, then reconcile again."
    if "UNSAFE" in (s, d) or "MISMATCH" in (s, d):
        return "CONFLICT", "Do not act automatically. Keep both paths and the logs; recover manually."
    if s == "VERIFIED" and d == "ABSENT":
        return "SOURCE_INTACT", "The source survives. Validate again and build a new plan."
    if s == "VERIFIED" and d == "VERIFIED":
        return "BOTH_VERIFIED", "Both copies are intact; publication may have happened before the interruption. Keep both."
    if s == "ABSENT" and d == "VERIFIED":
        if row["status"] == "MOVED" and log_status == "MOVED":
            return "CONSISTENT_MOVED", "Receipt and database agree. Restore is available."
        return "RECEIPT_REPAIR_CANDIDATE", "Destination verified, source gone, records incomplete. A confirmed receipt repair may apply."
    if s == "ABSENT" and d == "ABSENT":
        return "CONFLICT", "Both copies are missing. Do not act automatically; recover manually."
    return "CONFLICT", "Evidence is inconsistent. Keep everything and inspect manually."


_TERMINAL = {"MOVED", "FAILED", "DRY_RUN"}


def _contradictions(row: dict, matches: list[dict], log_ok: bool, src: dict, dst: dict) -> list[str]:
    """Evidence that cannot all be true at once. Any hit blocks automatic action."""
    found = []
    if len({m.get("status") for m in matches}) > 1:
        found.append("receipt holds conflicting statuses for this file")
    for m in matches:
        if m.get("expected_hash") not in (None, row["expected_hash"]) or m.get(
            "expected_hash_algorithm"
        ) not in (None, row["expected_hash_algorithm"]):
            found.append("receipt hash or algorithm differs from the transaction row")
            break
    for m in matches:
        if m.get("expected_size") not in (None, row["expected_size"]):
            found.append("receipt size differs from the transaction row")
            break
    status, log_status = row["status"], (matches[0].get("status") if matches else None)
    if log_ok and status in _TERMINAL and log_status and log_status != status:
        found.append(f"database says {status} but receipt says {log_status}")
    restored = row["restore_status"] == "RESTORED"
    if status == "MOVED" and not restored:
        if log_ok and not matches:
            found.append("database says MOVED but the receipt has no record of it")
        if dst["state"] == "ABSENT":
            found.append("database says MOVED but the destination is absent")
    if status == "DRY_RUN" and dst["state"] not in {"ABSENT"}:
        found.append("dry run row but something exists at the destination")
    return found


def reconcile(database, transaction_run_id: str) -> list[dict]:
    """Inspect one transaction run. JSON-ready, side-effect free; never repairs or deletes."""
    rel = _receipt_rel(transaction_run_id)
    with closing(_open_ro(database)) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                _ROW_SQL + " WHERE transaction_run_id=? ORDER BY id", (transaction_run_id,)
            )
        ]
    if not rows:
        raise ValueError(f"unknown transaction run: {transaction_run_id}")
    receipt_state, data = read_receipt(rel, Path(database.path).parent)
    records, bad_lines = _log_records(data)
    # ABSENT receipt is evidence of a missing log; any other failure is ambiguity, not absence.
    log_ok = receipt_state == "OK"
    log_ambiguous = receipt_state not in {"OK", "ABSENT"}
    pairs: dict[tuple, list[dict]] = {}
    source_paths: Counter[str] = Counter()
    destination_paths: Counter[str] = Counter()
    for item in records:
        src_path, dst_path = item.get("source_path"), item.get("destination_path")
        if not isinstance(src_path, str) or not isinstance(dst_path, str):
            bad_lines += 1
            continue
        pairs.setdefault((src_path, dst_path), []).append(item)
        source_paths[src_path] += 1
        destination_paths[dst_path] += 1
    out = []
    for r in rows:
        algorithm = r["expected_hash_algorithm"] or LEGACY_HASH_ALGORITHM
        src = probe(r["source_path"], algorithm, r["expected_hash"], r["expected_size"])
        dst = probe(r["destination_path"], algorithm, r["expected_hash"], r["expected_size"])
        matches = pairs.get((r["source_path"], r["destination_path"]), [])
        rec = matches[0] if matches else None
        log_status = rec.get("status") if rec else None
        conflicts = _contradictions(r, matches, log_ok, src, dst)
        # A receipt entry naming one of our paths in a different pairing is also contradictory.
        if source_paths[r["source_path"]] > len(matches) or destination_paths[r["destination_path"]] > len(matches):
            conflicts.append("receipt pairs these paths differently")
        if "UNAVAILABLE" in (src["state"], dst["state"]) or log_ambiguous:
            state, recommendation = (
                "UNAVAILABLE",
                ("Evidence could not be read (offline drive, I/O error or unreadable receipt). "
                 "Reconnect or resolve it, then reconcile again."),
            )
        elif conflicts:
            state, recommendation = (
                "CONFLICT",
                "Records contradict each other. Do not act automatically; keep all files and logs.",
            )
        else:
            state, recommendation = _classify(r, src, dst, log_status)
        notes = list(conflicts)
        if log_ambiguous:
            notes.append(f"receipt could not be read ({receipt_state})")
        if r["status"] == "DRY_RUN":
            notes.append("dry run: no files were meant to move")
        if r["status"] in _UNFINISHED:
            notes.append("transaction row never reached a terminal status")
        if (r["status"] in _UNFINISHED or log_status) and log_status != r["status"]:
            notes.append(f"database says {r['status']}, log says {log_status or 'nothing'}")
        if r["restore_status"] == "RESTORED" and src["state"] != "VERIFIED":
            notes.append("restore recorded but the original path is not verified")
        out.append(
            {
                "id": r["id"],
                "transaction_run_id": r["transaction_run_id"],
                "status": r["status"],
                "restore_status": r["restore_status"],
                "source_path": r["source_path"],
                "destination_path": r["destination_path"],
                "source_state": src["state"],
                "destination_state": dst["state"],
                "log_status": log_status,
                "log_present": log_ok,
                "log_state": receipt_state,
                "log_unreadable_lines": bad_lines,
                "classification": state,
                "recommendation": recommendation,
                "notes": notes,
                "source_identity": {k: src.get(k) for k in ("size", "dev", "ino")},
                "destination_identity": {k: dst.get(k) for k in ("size", "dev", "ino")},
                "requires_confirmation": state in {"RECEIPT_REPAIR_CANDIDATE", "BOTH_VERIFIED"},
            }
        )
    return out
