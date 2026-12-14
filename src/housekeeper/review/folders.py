"""Conservative exact folder review: compare two folders of one scan, propose file decisions.

Reads only until ``apply_folder``, which writes ``review_decisions`` rows (``MARK_KEEP`` on the keep
copy, ``APPROVE_FOR_REVIEW`` on the extra copy) through ``record_decision``. No file or directory is
ever moved or removed, and no folder-level decision exists: a folder action is just an explicit set
of per-file decisions, one per entry id.

Rules, strictest first:

* "identical" only when every entry under both folders (files, directories, empty directories) has a
  counterpart at the same normalized relative path with the same type, size and verified full hash,
  and nothing is unreadable, linked or ambiguous. Anything else is reported as "overlap".
* Path comparison is NFC + casefold, so ``Café`` and ``café`` match; two entries of one folder
  that collide after normalization make the folder ambiguous and are never paired.
* A pair is proposed only if both files are in the same current exact group, the keep copy is that
  group's canonical choice, both pass the same preconditions as ``record_decision``, and the keep
  copy is still present on disk. Otherwise it is skipped with a reason, never approved.
* Apply re-derives everything from the database and refuses on a fingerprint mismatch.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path, PurePosixPath

from ..database import Database
from .decisions import record_decisions_atomic
from .wizard import _approvable

REASON = "folder-review"
_VERIFIED = {"OK", "VERIFIED"}


def _norm(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _folder(value: str, label: str) -> str:
    text = (value or "").replace("\\", "/").strip().strip("/")
    parts = PurePosixPath(text).parts
    if not text or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"{label} must be a relative folder path inside the scan")
    return "/".join(parts)


def _overlaps(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _load(database: Database, run_id: int, folder: str) -> list[dict]:
    rows = database.fetch_all(
        """SELECT e.id,e.relative_path,e.entry_type,e.is_symlink,e.scan_status,e.size_bytes,
                  e.device_id,e.inode_or_file_id,e.absolute_path,s.full_hash,s.hash_status
           FROM current_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id
           WHERE e.scan_run_id=? AND (e.relative_path=? OR (e.relative_path>? AND e.relative_path<?))
           ORDER BY e.id""",
        (run_id, folder, folder + "/", folder + "0"),
    )
    if not any(r["relative_path"] == folder and r["entry_type"] == "directory" for r in rows):
        raise ValueError(f"folder not found in this scan: {folder}")
    return [dict(r) for r in rows if r["relative_path"] != folder]


def _side(rows: list[dict], folder: str) -> tuple[dict[str, dict], list[str], list[str]]:
    """Entries keyed by normalized path below the folder, plus collisions and incomplete paths."""
    keyed: dict[str, dict] = {}
    collisions: set[str] = set()
    incomplete: list[str] = []
    for row in rows:
        rel = row["relative_path"][len(folder) + 1 :]
        row["rel"] = rel
        key = _norm(rel)
        if key in keyed:
            collisions.add(key)
        keyed[key] = row
        kind = row["entry_type"]
        if (
            row["is_symlink"]
            or kind not in {"file", "directory"}
            or row["scan_status"] == "ERROR"
            or (kind == "file" and (not row["full_hash"] or row["hash_status"] not in _VERIFIED))
        ):
            incomplete.append(rel)
    return keyed, sorted(collisions), sorted(incomplete)


def _groups(database: Database, entry_ids: list[int]) -> dict[int, tuple[int, int]]:
    """entry id -> (group id, canonical entry id) for current exact groups."""
    out: dict[int, tuple[int, int]] = {}
    for start in range(0, len(entry_ids), 500):
        chunk = entry_ids[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        for row in database.fetch_all(
            f"""SELECT m.entry_id,g.id,g.canonical_entry_id FROM current_exact_duplicate_members m
                JOIN current_exact_duplicate_groups g ON g.id=m.group_id
                WHERE g.canonical_entry_id IS NOT NULL AND m.entry_id IN ({marks})""",
            tuple(chunk),
        ):
            out[int(row["entry_id"])] = (int(row["id"]), int(row["canonical_entry_id"]))
    return out


def _public(entry: dict) -> dict:
    return {
        "entry_id": int(entry["id"]),
        "relative_path": entry["relative_path"],
        "path_in_folder": entry["rel"],
        "size_bytes": int(entry["size_bytes"] or 0),
    }


def _fingerprint(plan: dict) -> str:
    material = {
        "run_id": plan["run_id"],
        "keep": plan["keep_folder"],
        "extra": plan["extra_folder"],
        "relation": plan["relation"],
        "pairs": [(p["keep"]["entry_id"], p["extra"]["entry_id"]) for p in plan["pairs"]],
        "skipped": [(s["extra"]["entry_id"], s["reason"]) for s in plan["skipped"]],
        "only_keep": plan["only_in_keep"],
        "only_extra": plan["only_in_extra"],
        "different": plan["different"],
        "incomplete": plan["incomplete"],
        "ambiguous": plan["ambiguous"],
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def folder_preview(database: Database, run_id: int, keep_folder: str, extra_folder: str) -> dict:
    """Side-by-side comparison and the file decisions it would record. Reads only."""
    keep_folder = _folder(keep_folder, "keep_folder")
    extra_folder = _folder(extra_folder, "extra_folder")
    if _overlaps(keep_folder, extra_folder):
        raise ValueError("the folders are the same or nested; choose two separate folders")
    run_id = int(run_id)
    keep_rows = _load(database, run_id, keep_folder)
    extra_rows = _load(database, run_id, extra_folder)
    keep, keep_collide, keep_bad = _side(keep_rows, keep_folder)
    extra, extra_collide, extra_bad = _side(extra_rows, extra_folder)

    only_keep = sorted(keep[k]["rel"] for k in keep.keys() - extra.keys())
    only_extra = sorted(extra[k]["rel"] for k in extra.keys() - keep.keys())
    paired = sorted(keep.keys() & extra.keys())
    different: list[str] = []
    matched: list[str] = []
    for key in paired:
        a, b = keep[key], extra[key]
        same = a["entry_type"] == b["entry_type"] and (
            a["entry_type"] == "directory"
            or (
                a["full_hash"]
                and a["full_hash"] == b["full_hash"]
                and int(a["size_bytes"] or 0) == int(b["size_bytes"] or 0)
            )
        )
        (matched if same else different).append(key)
    different_paths = sorted(extra[k]["rel"] for k in different)
    ambiguous = sorted(set(keep_collide + extra_collide))
    incomplete = sorted({f"keep:{p}" for p in keep_bad} | {f"extra:{p}" for p in extra_bad})
    identical = not (only_keep or only_extra or different or ambiguous or incomplete)

    candidates = [
        (keep[k], extra[k])
        for k in matched
        if extra[k]["entry_type"] == "file" and k not in set(ambiguous)
    ]
    ids = [int(x["id"]) for pair in candidates for x in pair]
    problems = {}
    for start in range(0, len(ids), 500):
        problems.update(_approvable(database, ids[start:start + 500]))
    groups = _groups(database, ids)
    pairs: list[dict] = []
    skipped: list[dict] = []
    for a, b in candidates:
        reason = None
        ga, gb = groups.get(int(a["id"])), groups.get(int(b["id"]))
        if not ga or ga != gb:
            reason = "not in one current exact duplicate group"
        elif ga[1] != int(a["id"]):
            reason = "keeper conflicts with the group's canonical choice; resolve explicitly"
        elif int(a["id"]) in problems:
            reason = f"keep copy: {problems[int(a['id'])]}"
        elif int(b["id"]) in problems:
            reason = problems[int(b["id"])]
        elif (a["device_id"], a["inode_or_file_id"]) == (b["device_id"], b["inode_or_file_id"]) and (
            a["inode_or_file_id"] is not None
        ):
            reason = "same underlying file"
        elif not Path(a["absolute_path"]).is_file():
            reason = "keep copy is not available on disk"
        item = {"keep": _public(a), "extra": _public(b), "group_id": ga[0] if ga else None}
        if reason:
            skipped.append({**item, "reason": reason})
        else:
            pairs.append(item)

    plan = {
        "run_id": run_id,
        "keep_folder": keep_folder,
        "extra_folder": extra_folder,
        "relation": "identical" if identical else "overlap",
        "matched": len(matched),
        "different": different_paths,
        "only_in_keep": only_keep,
        "only_in_extra": only_extra,
        "ambiguous": ambiguous,
        "incomplete": incomplete,
        "pairs": pairs,
        "skipped": skipped,
    }
    plan["counts"] = {
        "would_keep": len(pairs),
        "would_approve": len(pairs),
        "would_approve_bytes": sum(p["extra"]["size_bytes"] for p in pairs),
        "skipped": len(skipped),
        "matched": len(matched),
        "different": len(different_paths),
        "only_in_keep": len(only_keep),
        "only_in_extra": len(only_extra),
    }
    plan["fingerprint"] = _fingerprint(plan)
    return plan


def apply_folder(
    database: Database,
    session_id: int,
    run_id: int,
    keep_folder: str,
    extra_folder: str,
    fingerprint: str,
) -> dict:
    """Record the previewed decisions after re-deriving them; refuse if the preview is stale."""
    if not fingerprint:
        raise ValueError("a preview fingerprint is required to apply")
    state: dict = {}

    def build() -> list[tuple[str, int, str]]:
        # Runs under the write lock: session state, the preview re-derivation, the fingerprint
        # check and the existing-decision read all see the data the writes will commit against.
        session = database.fetch_one(
            "SELECT status FROM review_sessions WHERE id=?", (int(session_id),)
        )
        if not session:
            raise ValueError(f"unknown review session {session_id}")
        if session["status"] in {"LOCKED", "EXPORTED", "ARCHIVED"}:
            raise ValueError("review session is immutable")
        plan = folder_preview(database, run_id, keep_folder, extra_folder)
        if len(plan["pairs"]) > 500:
            raise ValueError("Choose smaller folders so every proposed pair can be displayed")
        if plan["fingerprint"] != fingerprint:
            raise ValueError(
                "the preview is out of date: these folders changed since it was shown "
                "(a rescan, or different content) — preview again and re-read it before applying"
            )
        ids = [p[side]["entry_id"] for p in plan["pairs"] for side in ("keep", "extra")]
        existing: dict[int, tuple[str, int]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            for row in database.fetch_all(
                f"""SELECT target_id,decision,stale FROM review_decisions WHERE review_session_id=?
                    AND target_type='ENTRY' AND current=1 AND target_id IN ({marks})""",
                (int(session_id), *chunk),
            ):
                existing[int(row["target_id"])] = (row["decision"], int(row["stale"] or 0))
        skipped = [
            {"entry_id": s["extra"]["entry_id"], "reason": s["reason"]} for s in plan["skipped"]
        ]
        items: list[tuple[str, int, str]] = []
        seen: set[int] = set()
        for pair in plan["pairs"]:
            k, e = pair["keep"]["entry_id"], pair["extra"]["entry_id"]
            if e in seen or k == e:  # nested selections never decide one entry twice
                continue
            seen.add(e)
            # An explicit earlier choice for this session is never silently flipped, stale or not.
            if existing.get(e, (None, 0))[0] not in (None, "APPROVE_FOR_REVIEW") or existing.get(
                k, (None, 0)
            )[0] not in (None, "MARK_KEEP"):
                skipped.append({"entry_id": e, "reason": "conflicts with an existing decision"})
                continue
            items += [("ENTRY", k, "MARK_KEEP"), ("ENTRY", e, "APPROVE_FOR_REVIEW")]
        state.update(plan=plan, skipped=skipped)
        return items

    result = record_decisions_atomic(
        database, int(session_id), build, reason=REASON, source="folder-review"
    )
    plan = state["plan"]
    return {
        "session_id": int(session_id),
        "relation": plan["relation"],
        "kept": sum(1 for _t, _i in result["written"] if _is(plan, _i, "keep")),
        "approved": sum(1 for _t, _i in result["written"] if _is(plan, _i, "extra")),
        "skipped": state["skipped"],
        "fingerprint": plan["fingerprint"],
    }


def _is(plan: dict, entry_id: int, side: str) -> bool:
    return any(p[side]["entry_id"] == entry_id for p in plan["pairs"])
