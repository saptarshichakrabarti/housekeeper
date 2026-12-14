import hashlib
import json
from collections.abc import Callable
from typing import Any

from ..database import Database


def create_session(
    database: Database, name: str, description: str = "", base_scan_run_id: int | None = None
) -> int:
    cur = database.connect().execute(
        "INSERT INTO review_sessions(name,description,base_scan_run_id) VALUES(?,?,?)",
        (name, description, base_scan_run_id),
    )
    database.connect().commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def record_decision(
    database: Database,
    session_id: int,
    target_type: str,
    target_id: int,
    decision: str,
    user_note: str = "",
    reason: str = "",
    source: str = "cli",
) -> int:
    conn = database.connect()
    decision_id = _write_decision(
        conn, session_id, target_type, target_id, decision, user_note, reason, source
    )
    conn.commit()
    return decision_id


def _write_decision(
    conn,
    session_id: int,
    target_type: str,
    target_id: int,
    decision: str,
    user_note: str,
    reason: str,
    source: str,
) -> int:
    """Validate and write one decision without committing; callers own the transaction."""
    session = conn.execute(
        "SELECT status,base_scan_run_id FROM review_sessions WHERE id=?", (session_id,)
    ).fetchone()
    if not session:
        raise ValueError(f"unknown review session {session_id}")
    if session["status"] in {"LOCKED", "EXPORTED", "ARCHIVED"}:
        raise ValueError("review session is immutable")
    if (session["base_scan_run_id"] is not None and decision in {"APPROVE_FOR_REVIEW", "MARK_KEEP"}
        and (target_type != "ENTRY" or not conn.execute(
            "SELECT 1 FROM current_entries WHERE id=? AND scan_run_id=?",
            (target_id, session["base_scan_run_id"]),
        ).fetchone())):
        raise ValueError("decision outside the basket's current scan")
    if target_type not in {
        "ENTRY",
        "CONTENT_OBJECT",
        "DUPLICATE_GROUP",
        "DIRECTORY_OVERLAP",
        "DOCUMENT_VERSION_GROUP",
        "IMAGE_GROUP",
        "PROJECT",
    }:
        raise ValueError("unsupported review target type")
    if decision == "APPROVE_FOR_REVIEW" and target_type == "ENTRY":
        evidence = conn.execute(
            """SELECT e.entry_type,e.scan_status,e.nlink,s.full_hash,s.hash_status,c.classification
            FROM current_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id LEFT JOIN classifications c ON c.entry_id=e.id WHERE e.id=?""",
            (target_id,),
        ).fetchone()
        if (
            not evidence
            or evidence["entry_type"] != "file"
            or evidence["scan_status"] == "ERROR"
            or (evidence["nlink"] or 0) > 1
            or not evidence["full_hash"]
            or evidence["hash_status"] not in {"OK", "VERIFIED"}
            or evidence["classification"] in {"PROTECTED", "ERROR", "UNKNOWN"}
        ):
            raise ValueError(
                "approval requires a readable, verified full hash and non-protected classification"
            )
    old = conn.execute(
        "SELECT * FROM review_decisions WHERE review_session_id=? AND target_type=? AND target_id=? AND current=1",
        (session_id, target_type, target_id),
    ).fetchone()
    if old:
        # The schema includes current in a unique key. Only 1 means active.
        # Give each superseded decision its own key so repeated undo remains possible.
        conn.execute(
            "UPDATE review_decisions SET current=-id,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (old["id"],),
        )
    cur = conn.execute(
        "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,user_note,reason,source) VALUES(?,?,?,?,?,?,?)",
        (session_id, target_type, target_id, decision, user_note, reason, source),
    )
    assert cur.lastrowid is not None
    decision_id = cur.lastrowid
    conn.execute(
        "INSERT INTO review_decision_history(decision_id,review_session_id,target_type,target_id,previous_decision,new_decision,user_note,source) VALUES(?,?,?,?,?,?,?,?)",
        (
            decision_id,
            session_id,
            target_type,
            target_id,
            old["decision"] if old else None,
            decision,
            user_note,
            source,
        ),
    )
    conn.execute(
        "UPDATE review_sessions SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (session_id,)
    )
    return decision_id


def record_decisions_atomic(
    database: Database,
    session_id: int,
    items: list[tuple[str, int, str]] | Callable[[], list[tuple[str, int, str]]],
    *,
    reason: str = "",
    source: str = "cli",
) -> dict[str, list]:
    """Write many decisions in one write-locked transaction, all or nothing.

    ``items`` are ``(target_type, target_id, decision)``, or a callable returning them. The write
    lock is taken first (``BEGIN IMMEDIATE``) and a callable runs afterwards on the same connection,
    so whatever it revalidates cannot change before the writes commit; if it raises, nothing is
    written. Any failure rolls the whole batch back.

    Duplicate items collapse to one. The same target with two different decisions in one batch is a
    caller bug and refused. A target whose current, non-stale decision already equals the request is
    left alone (``unchanged``); a stale one is re-recorded so it stops being stale. Returns
    ``{"written": [...], "unchanged": [...]}`` of ``(target_type, target_id)``.
    """
    conn = database.connect()
    with database._lock:
        conn.commit()  # BEGIN IMMEDIATE cannot nest inside an implicit transaction
        conn.execute("BEGIN IMMEDIATE")
        try:
            wanted: dict[tuple[str, int], str] = {}
            for target_type, target_id, decision in items() if callable(items) else items:
                key = (target_type, int(target_id))
                if wanted.setdefault(key, decision) != decision:
                    raise ValueError(
                        f"conflicting decisions for {target_type} {target_id} in one batch"
                    )
            written: list[tuple[str, int]] = []
            unchanged: list[tuple[str, int]] = []
            for (target_type, target_id), decision in wanted.items():
                old = conn.execute(
                    "SELECT decision,stale FROM review_decisions WHERE review_session_id=? "
                    "AND target_type=? AND target_id=? AND current=1",
                    (session_id, target_type, target_id),
                ).fetchone()
                if old and old["decision"] == decision and not old["stale"]:
                    unchanged.append((target_type, target_id))
                    continue
                _write_decision(
                    conn, session_id, target_type, target_id, decision, "", reason, source
                )
                written.append((target_type, target_id))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return {"written": written, "unchanged": unchanged}


def mark_stale_for_entry(database: Database, entry_id: int) -> int:
    cur = database.connect().execute(
        "UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP WHERE target_type='ENTRY' AND target_id=? AND current=1",
        (entry_id,),
    )
    database.connect().commit()
    return cur.rowcount


def mark_stale_for_targets(database: Database, target_type: str, target_ids: list[int] | None = None) -> int:
    """Invalidate decisions when an analyser, policy, or relationship group is recomputed."""
    conn = database.connect()
    if target_ids:
        marks = ",".join("?" for _ in target_ids)
        cur = conn.execute(f"UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP WHERE target_type=? AND target_id IN ({marks}) AND current=1", (target_type, *target_ids))
    else:
        cur = conn.execute("UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP WHERE target_type=? AND current=1", (target_type,))
    conn.commit()
    return cur.rowcount


def export_snapshot(
    database: Database, session_id: int, extra: dict[str, Any] | None = None
) -> int:
    rows = database.fetch_all(
        "SELECT * FROM review_decisions WHERE review_session_id=? AND current=1 ORDER BY id",
        (session_id,),
    )
    run = database.fetch_one("SELECT id,config_hash,completed_at FROM scan_runs WHERE status='COMPLETE' ORDER BY id DESC LIMIT 1")
    artifacts = database.fetch_all("SELECT analyser_name,analyser_version,configuration_fingerprint,COUNT(*) AS count FROM analysis_artifacts WHERE status='COMPLETED' GROUP BY analyser_name,analyser_version,configuration_fingerprint")
    payload = {
        "session_id": session_id,
        "schema_version": database.database_stats(check_integrity=False)["schema_version"],
        "decisions": [dict(r) for r in rows],
        "scan": dict(run) if run else None,
        "artifact_versions": [dict(row) for row in artifacts],
        **(extra or {}),
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    cur = database.connect().execute(
        "INSERT INTO review_snapshots(review_session_id,snapshot_json,manifest_hash) VALUES(?,?,?)",
        (session_id, json.dumps(payload, sort_keys=True), digest),
    )
    database.connect().commit()
    database.connect().execute(
        "UPDATE review_sessions SET analysis_snapshot_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (str(cur.lastrowid), session_id),
    )
    database.connect().commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def session_payload(database: Database, session_id: int) -> dict[str, Any]:
    rows = database.fetch_all(
        "SELECT * FROM review_decisions WHERE review_session_id=? AND current=1 ORDER BY id",
        (session_id,),
    )
    return {
        "session_id": session_id,
        "schema_version": database.database_stats(check_integrity=False)["schema_version"],
        "decisions": [dict(r) for r in rows],
    }


def validate_session(database: Database, session_id: int) -> list[str]:
    errors: list[str] = []
    session = database.fetch_one("SELECT status FROM review_sessions WHERE id=?", (session_id,))
    if not session:
        return [f"missing review session {session_id}"]
    stale = database.fetch_one(
        "SELECT COUNT(*) AS n FROM review_decisions WHERE review_session_id=? AND current=1 AND stale=1",
        (session_id,),
    )
    if stale and stale["n"]:
        errors.append(f"{stale['n']} stale decisions require revalidation")
    if session["status"] in {"ARCHIVED"}:
        errors.append("review session is archived")
    return errors
