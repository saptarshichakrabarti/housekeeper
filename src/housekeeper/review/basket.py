"""Basket: an inspection-only view of one review session's approvals.

A basket *is* a review session plus its current decisions — nothing new is stored. Reads only;
no move, no destination write, no implicit approval. ``remove_selection`` is the one writer and it
records a superseding decision through ``record_decision`` so the audit trail keeps the approval.
"""

from __future__ import annotations

from ..database import Database
from .decisions import record_decision
from .wizard import _approvable

#: Decision that supersedes an approval. Not an approval, so it leaves the basket.
REMOVED = "DEFER"
_CHUNK = 400
_ACTIVE = ("OPEN",)


def _chunks(ids: list[int]):
    for i in range(0, len(ids), _CHUNK):
        yield ids[i : i + _CHUNK]


def _sessions(database: Database) -> list[dict]:
    rows = database.fetch_all(
        """SELECT s.id,s.name,s.status,s.updated_at,s.base_scan_run_id,
                  COALESCE(SUM(d.decision='APPROVE_FOR_REVIEW'),0) AS selected
           FROM review_sessions s
           LEFT JOIN review_decisions d ON d.review_session_id=s.id AND d.current=1
                AND d.target_type='ENTRY'
           WHERE s.status!='ARCHIVED' GROUP BY s.id ORDER BY s.updated_at DESC,s.id DESC"""
    )
    return [dict(r) for r in rows]


def _keepers(database: Database, session_id: int, entry_ids: list[int]) -> dict[int, dict]:
    """Keeper this session recorded in each entry's current duplicate group."""
    out: dict[int, dict] = {}
    for part in _chunks(entry_ids):
        marks = ",".join("?" for _ in part)
        for r in database.fetch_all(
            f"""SELECT m.entry_id,ke.id keeper_id,ke.relative_path,ke.size_bytes,kd.stale
                FROM current_exact_duplicate_members m
                JOIN current_exact_duplicate_members km
                  ON km.group_id=m.group_id AND km.entry_id!=m.entry_id
                JOIN review_decisions kd ON kd.target_type='ENTRY' AND kd.target_id=km.entry_id
                  AND kd.review_session_id=? AND kd.current=1 AND kd.decision='MARK_KEEP'
                JOIN filesystem_entries ke ON ke.id=km.entry_id
                WHERE m.entry_id IN ({marks}) ORDER BY ke.id""",
            (session_id, *part),
        ):
            out.setdefault(int(r["entry_id"]), dict(r))
    return out


def basket_preview(
    database: Database, session_id: int | None = None, offset: int = 0, limit: int = 100
) -> dict:
    """Totals and one page of per-file rows for a session. Reads only.

    Several sessions and no ``session_id``: ``chooser`` is true and nothing is selected — baskets
    are never merged. Row ``status`` is ``stale`` > ``blocked`` > ``selected``; stale entries stay
    listed even when no longer in the current inventory.
    """
    offset, limit = max(0, int(offset)), max(1, min(int(limit), 500))
    sessions = _sessions(database)
    chosen = None
    if session_id is not None:
        chosen = next((s for s in sessions if s["id"] == int(session_id)), None)
    elif len(sessions) == 1:
        chosen = sessions[0]
    result: dict = {
        "sessions": sessions,
        "chooser": chosen is None and len(sessions) > 1,
        "session": chosen,
        "unknown_session": session_id is not None and chosen is None,
        "editable": bool(chosen and chosen["status"] in _ACTIVE),
        "counts": {"eligible": 0, "selected": 0, "stale": 0, "blocked": 0, "retained": 0},
        "bytes": {"selected": 0, "stale": 0, "blocked": 0, "retained": 0},
        "exclusions": {},
        "rows": [],
        "retained": [],
        "offset": offset,
        "limit": limit,
        "next_offset": None,
        "total_rows": 0,
    }
    if not chosen:
        return result
    sid = chosen["id"]
    run_id = chosen["base_scan_run_id"]
    result["wizard_url"] = f"/wizard?session_id={sid}" + (f"&run_id={run_id}" if run_id else "")
    approvals = database.fetch_all(
        """SELECT d.id decision_id,d.target_id entry_id,d.stale,d.reason,d.source,d.updated_at,
                  e.relative_path,e.size_bytes,e.id IS NOT NULL AS known,
                  (SELECT 1 FROM current_entries c WHERE c.id=d.target_id) AS in_current
           FROM review_decisions d LEFT JOIN filesystem_entries e ON e.id=d.target_id
           WHERE d.review_session_id=? AND d.target_type='ENTRY' AND d.current=1
             AND d.decision='APPROVE_FOR_REVIEW' ORDER BY d.id""",
        (sid,),
    )
    ids = [int(r["entry_id"]) for r in approvals]
    problems: dict[int, str] = {}
    for part in _chunks(ids):
        problems.update(_approvable(database, part))
    keepers = _keepers(database, sid, ids)
    rows: list[dict] = []
    for r in approvals:
        eid = int(r["entry_id"])
        keeper = keepers.get(eid)
        reason = code = None
        if r["stale"]:
            status, code, reason = "stale", "DECISION_STALE", "decision invalidated by a rescan or policy change"
        elif not r["in_current"]:
            status, code, reason = "stale", "ENTRY_NOT_CURRENT", "entry is not in the current inventory"
        elif keeper and keeper["stale"]:
            status, code, reason = "stale", "KEEPER_STALE", "keeper decision needs re-review"
        elif eid in problems:
            status, code, reason = "blocked", "NOT_APPROVABLE", problems[eid]
        else:
            status = "selected"
        size = int(r["size_bytes"] or 0)
        result["counts"][status] += 1
        result["bytes"][status] += size
        rows.append(
            {
                "entry_id": eid,
                "relative_path": r["relative_path"] or f"(entry {eid} no longer exists)",
                "size_bytes": size,
                "status": status,
                "reason_code": code,
                "reason": reason,
                "reason_recorded": r["reason"],
                "source": r["source"],
                "decided_at": r["updated_at"],
                "keeper": (
                    {"entry_id": keeper["keeper_id"], "relative_path": keeper["relative_path"],
                     "size_bytes": int(keeper["size_bytes"] or 0), "stale": bool(keeper["stale"])}
                    if keeper
                    else None
                ),
            }
        )
    # Keepers (retained) and every other recorded decision, as exclusions.
    for r in database.fetch_all(
        """SELECT d.decision,d.target_id,d.stale,e.relative_path,e.size_bytes
           FROM review_decisions d LEFT JOIN filesystem_entries e ON e.id=d.target_id
           WHERE d.review_session_id=? AND d.current=1 AND d.decision!='APPROVE_FOR_REVIEW'
           ORDER BY d.id""",
        (sid,),
    ):
        if r["decision"] == "MARK_KEEP":
            result["counts"]["retained"] += 1
            result["bytes"]["retained"] += int(r["size_bytes"] or 0)
            if len(result["retained"]) < 50:
                result["retained"].append(
                    {"entry_id": r["target_id"], "relative_path": r["relative_path"], "stale": bool(r["stale"])}
                )
        else:
            result["exclusions"][r["decision"]] = result["exclusions"].get(r["decision"], 0) + 1
    # Eligible: current verified duplicate members not yet decided in this session.
    row = database.fetch_one(
        """SELECT COUNT(*) n FROM current_exact_duplicate_members m
           JOIN filesystem_entries e ON e.id=m.entry_id
           JOIN file_signatures s ON s.entry_id=e.id
           LEFT JOIN classifications c ON c.entry_id=e.id
           WHERE e.entry_type='file' AND COALESCE(e.scan_status,'')!='ERROR' AND COALESCE(e.nlink,0)<=1
             AND s.full_hash IS NOT NULL AND s.full_hash!='' AND s.hash_status IN ('OK','VERIFIED')
             AND COALESCE(c.classification,'') NOT IN ('PROTECTED','ERROR','UNKNOWN')
             AND (? IS NULL OR (e.scan_run_id=? AND NOT EXISTS (
                 SELECT 1 FROM current_exact_duplicate_members other
                 JOIN current_entries oe ON oe.id=other.entry_id
                 WHERE other.group_id=m.group_id AND oe.scan_run_id<>e.scan_run_id)))
             AND NOT EXISTS (SELECT 1 FROM review_decisions d WHERE d.review_session_id=?
                 AND d.target_type='ENTRY' AND d.target_id=e.id AND d.current=1)""",
        (run_id, run_id, sid),
    )
    result["counts"]["eligible"] = int(row["n"]) if row else 0
    # Worst first, so stale and blocked entries cannot hide on a later page.
    order = {"stale": 0, "blocked": 1, "selected": 2}
    rows.sort(key=lambda x: order[x["status"]])
    result["total_rows"] = len(rows)
    result["rows"] = rows[offset : offset + limit]
    result["next_offset"] = offset + limit if offset + limit < len(rows) else None
    return result


def remove_selection(database: Database, session_id: int, entry_id: int) -> int:
    """Take one entry out of the basket. Supersedes its approval; history keeps the old one."""
    row = database.fetch_one(
        """SELECT 1 FROM review_decisions WHERE review_session_id=? AND target_type='ENTRY'
           AND target_id=? AND current=1 AND decision='APPROVE_FOR_REVIEW'""",
        (int(session_id), int(entry_id)),
    )
    if not row:
        raise ValueError(f"entry {entry_id} is not selected in session {session_id}")
    return record_decision(
        database, int(session_id), "ENTRY", int(entry_id), REMOVED,
        reason="basket:remove", source="dashboard-basket",
    )
