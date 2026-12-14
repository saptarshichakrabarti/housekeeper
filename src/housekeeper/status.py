"""Read-only workspace status and the single next-action policy.

``workspace_status`` never creates, migrates or writes anything: a missing workspace yields setup
guidance, and the database is opened with ``mode=ro``. No filesystem walk or hashing happens here;
the only filesystem touch is one ``exists()`` per source to report whether it is connected.

Action codes are stable. ``command`` is a CLI presentation of the code; the dashboard maps the same
code to its own link.
"""

from __future__ import annotations

import json
import platform
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from .constants import SCHEMA_VERSION
from .jobs import ACTIVE_STATES, _worker_process_alive

# Root-job window: status is a cheap page-load query, not a history scan.
_JOB_WINDOW = 200
# Transfers that ended one way or the other. Anything else (e.g. PREPARED) is unresolved.
_SETTLED_TRANSFER = ("MOVED", "FAILED", "DRY_RUN", "RESTORED")
_RESUMABLE = {"INTERRUPTED", "PAUSED"}

ACTION_CODES = (
    "setup_workspace",
    "retry_later",
    "check_access",
    "upgrade_workspace",
    "resolve_transfer",
    "wait_for_active_work",
    "resume_interrupted_work",
    "refresh_stale_approvals",
    "review_basket",
    "choose_source",
    "review_duplicates",
    "start_first_scan",
    "reconnect_source",
    "nothing_to_do",
)


def _cmd(config, *parts: str) -> str:
    # --workspace keeps suggested commands pointing at the workspace the user is looking at.
    return shlex.join(["housekeeper", "--workspace", str(config.workspace), *parts])


def _action(config, code: str, message: str, *cmd: str, source_id: int | None = None) -> dict:
    return {
        "code": code,
        "message": message,
        "command": _cmd(config, *cmd) if cmd else None,
        "source_id": source_id,
    }


def _base(config, state: str, action: dict, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "state": state,
        "workspace": {
            "path": str(config.workspace),
            "database": str(config.database_path),
        },
        "sources": [],
        "source": None,
        "latest_snapshot": None,
        "latest_attempt": None,
        "active_jobs": [],
        "interrupted_jobs": [],
        "review": {"ready": 0, "stale_approvals": 0, "duplicate_groups": 0},
        "unresolved_transfers": 0,
        "capabilities": {"read_only": True, "moves_require_cli": True},
        "warnings": [],
        "action": action,
    }
    result.update(extra)
    return result


def workspace_status(config, source_id: int | None = None) -> dict[str, Any]:
    db_path = Path(config.database_path)
    if not db_path.exists():
        return _base(
            config,
            "no_workspace",
            _action(
                config,
                "setup_workspace",
                "No workspace data yet. Scan a folder to create one; nothing is created until you do.",
                "duplicates",
                "<folder>",
            ),
        )
    try:
        # Avoid creating SQLite sidecars on a closed, checkpointed workspace.
        # An active WAL must always be read via normal SQLite locking.
        wal = Path(f"{db_path}-wal")
        journal = Path(f"{db_path}-journal")
        idle = not wal.exists() and not journal.exists()
        before = db_path.stat()
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri + ("&immutable=1" if idle else ""), uri=True, timeout=1.0)
    except (sqlite3.Error, OSError) as exc:
        return _failure(config, exc)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        result = _read(config, conn, source_id)
        after = db_path.stat()
        if idle and (wal.exists() or journal.exists() or before.st_ino != after.st_ino
                     or before.st_mtime_ns != after.st_mtime_ns):
            return _failure(config, sqlite3.OperationalError("database is locked"))
        return result
    except (sqlite3.Error, OSError) as exc:
        return _failure(config, exc)
    finally:
        conn.close()


def _failure(config, exc: Exception) -> dict[str, Any]:
    text = str(exc)
    if isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text):
        return _base(
            config,
            "busy",
            _action(
                config, "retry_later", "The workspace is busy with another operation. Try again shortly.", "status"
            ),
            detail=text,
        )
    return _base(
        config,
        "inaccessible",
        _action(
            config,
            "check_access",
            f"The workspace database cannot be read ({text}). Check the path, permissions and that the file is intact.",
        ),
        detail=text,
    )


def _read(config, conn: sqlite3.Connection, source_id: int | None) -> dict[str, Any]:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    version = (
        conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        if "schema_migrations" in tables
        else None
    )
    if version is None or version < SCHEMA_VERSION:
        return _base(
            config,
            "upgrade_required",
            _action(
                config,
                "upgrade_workspace",
                "This workspace was created by an older version and must be upgraded before use. "
                "Back it up first; preview with --dry-run.",
                "database",
                "migrate",
                "--dry-run",
            ),
            schema_version=version,
        )
    if version > SCHEMA_VERSION:
        return _failure(config, RuntimeError(f"workspace schema {version} is newer than this program"))

    sources = [
        {
            "id": r["id"],
            "name": r["display_name"],
            "path": r["last_mount_path"],
            "fingerprint": r["source_fingerprint"],
            "connected": _exists(r["last_mount_path"]),
        }
        for r in conn.execute(
            "SELECT id,display_name,last_mount_path,source_fingerprint FROM source_roots ORDER BY id"
        )
    ]
    selected = None
    if source_id is not None:
        selected = next((s for s in sources if s["id"] == source_id), None)
        if selected is None:
            return _base(
                config,
                "unknown_source",
                _action(
                    config,
                    "choose_source",
                    f"Source {source_id} does not exist. Choose one of the listed sources.",
                    "status",
                    "--source",
                    "<id>",
                ),
                sources=_public(sources),
            )
    elif len(sources) == 1:
        selected = sources[0]  # status scope only; never a movement target

    snapshot = attempt = None
    if selected:
        snapshot = _one(
            conn,
            """SELECT id,completed_at,files_seen,bytes_seen FROM scan_runs WHERE id=COALESCE(
                 (SELECT latest_complete_scan_run_id FROM source_roots WHERE id=?),
                 (SELECT MAX(id) FROM scan_runs WHERE source_root_fingerprint=? AND status='COMPLETE'))""",
            (selected["id"], selected["fingerprint"]),
        )
        attempt = _one(
            conn,
            "SELECT id,status,started_at,completed_at,errors_seen FROM scan_runs "
            "WHERE source_root_fingerprint=? ORDER BY id DESC LIMIT 1",
            (selected["fingerprint"],),
        )

    active, interrupted = _jobs(conn, selected)
    if attempt:
        status = attempt["status"]
        attempt["health"] = (
            "ok"
            if status == "COMPLETE"
            else ("active" if active else "interrupted")
            if status == "RUNNING"
            else "interrupted"
            if status == "INTERRUPTED"
            else "failed"
        )
    review = _review(conn, snapshot, selected)
    transfers = conn.execute(
        f"SELECT COUNT(*) FROM move_transactions WHERE COALESCE(status,'') NOT IN ({','.join('?' * len(_SETTLED_TRANSFER))})",
        _SETTLED_TRANSFER,
    ).fetchone()[0]

    result = _base(
        config,
        "ok" if sources else "empty",
        {},
        sources=_public(sources),
        source=_public([selected])[0] if selected else None,
        latest_snapshot=snapshot,
        latest_attempt=attempt,
        active_jobs=active,
        interrupted_jobs=interrupted,
        review=review,
        unresolved_transfers=transfers,
    )
    result["warnings"] = _warnings(selected, snapshot, attempt, transfers)
    result["action"] = _recommend(config, result, selected, sources)
    return result


def _public(sources: list[dict]) -> list[dict]:
    return [{k: v for k, v in s.items() if k != "fingerprint"} for s in sources]


def _exists(path: str) -> bool:
    try:
        return bool(path) and Path(path).exists()
    except OSError:
        return False


def _one(conn, sql: str, params: tuple) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def _jobs(conn, selected: dict | None) -> tuple[list[dict], list[dict]]:
    this_host = platform.node()
    active: list[dict] = []
    interrupted: list[dict] = []
    seen_types: set[str] = set()
    for row in conn.execute(
        "SELECT id,job_type,status,host,process_id,scope_json,updated_at FROM jobs "
        "WHERE parent_job_id IS NULL ORDER BY id DESC LIMIT ?",
        (_JOB_WINDOW,),
    ):
        try:
            scope_root = json.loads(row["scope_json"] or "{}").get("source_root")
        except (ValueError, AttributeError):
            scope_root = None
        if selected and scope_root and scope_root != selected["path"]:
            continue
        job = {k: row[k] for k in ("id", "job_type", "status", "updated_at")}
        status = row["status"]
        if status in ACTIVE_STATES or status == "PENDING":
            # Status is read-only, so a dead worker's RUNNING row is reported, not reaped.
            if status in ACTIVE_STATES and _worker_process_alive(
                row["process_id"], row["host"], this_host
            ) is False:
                job["status"] = "INTERRUPTED"
                interrupted.append(job)
            else:
                active.append(job)
            seen_types.add(row["job_type"])
        elif row["job_type"] not in seen_types:
            seen_types.add(row["job_type"])  # newest job of its type decides; older ones are history
            if status in _RESUMABLE:
                interrupted.append(job)
    return active, interrupted


def _review(conn, snapshot: dict | None, selected: dict | None) -> dict[str, int]:
    ready, stale = conn.execute(
        """SELECT COUNT(*) FILTER(WHERE d.stale=0 AND e.scan_run_id=COALESCE(:run,e.scan_run_id)),
                  COUNT(*) FILTER(WHERE d.stale=1 OR (:source IS NOT NULL AND e.scan_run_id IS NOT :run))
           FROM review_decisions d JOIN review_sessions s ON s.id=d.review_session_id
           JOIN filesystem_entries e ON d.target_type='ENTRY' AND e.id=d.target_id
           JOIN scan_runs r ON r.id=e.scan_run_id
           WHERE d.current=1 AND s.status='OPEN' AND d.decision='APPROVE_FOR_REVIEW'
           AND (:source IS NULL OR e.source_root_id=:source OR
                (e.source_root_id IS NULL AND r.source_root_fingerprint=:fingerprint))""",
        {"run": snapshot["id"] if snapshot else None,
         "source": selected["id"] if selected else None,
         "fingerprint": selected["fingerprint"] if selected else None},
    ).fetchone()
    groups = 0
    if snapshot:
        groups = conn.execute(
            """SELECT COUNT(DISTINCT m.group_id) FROM exact_duplicate_members m
               JOIN filesystem_entries e ON e.id=m.entry_id WHERE e.scan_run_id=?""",
            (snapshot["id"],),
        ).fetchone()[0]
    return {"ready": ready or 0, "stale_approvals": stale or 0, "duplicate_groups": groups}


def _warnings(selected, snapshot, attempt, transfers) -> list[dict]:
    out = []
    if transfers:
        out.append({"code": "unresolved_transfers", "message": f"{transfers} transfer(s) did not finish cleanly."})
    if selected and not selected["connected"]:
        out.append({"code": "source_disconnected", "message": f"{selected['path']} is not currently reachable."})
    if attempt and attempt["health"] in ("failed", "interrupted") and snapshot:
        out.append(
            {
                "code": "latest_attempt_incomplete",
                "message": f"The latest scan ended as {attempt['status']}; results come from the older snapshot #{snapshot['id']}.",
            }
        )
    return out


def _recommend(config, r: dict, selected: dict | None, sources: list[dict]) -> dict:
    """First match wins: transfer, active, interrupted, stale approvals, basket, choice, groups, scan."""
    sid = selected["id"] if selected else None
    review = r["review"]
    attempt = r["latest_attempt"]
    if r["unresolved_transfers"]:
        return _action(
            config,
            "resolve_transfer",
            "A transfer did not finish cleanly. Inspect its receipt and restore or re-verify before anything else.",
        )
    if r["active_jobs"]:
        return _action(
            config, "wait_for_active_work", "Work is already running. Wait for it to finish.", "status",
            *(("--source", str(sid)) if sid else ()), source_id=sid,
        )
    if r["interrupted_jobs"]:
        job = r["interrupted_jobs"][0]
        return _action(
            config, "resume_interrupted_work", f"Job {job['id']} ({job['job_type']}) was interrupted. Resume it.",
            "jobs", "resume", str(job["id"]), source_id=sid,
        )
    if attempt and attempt["health"] == "interrupted" and selected:
        return _action(
            config, "resume_interrupted_work", "The last scan was interrupted. Scanning again resumes it.",
            "scan", selected["path"], source_id=sid,
        )
    if review["stale_approvals"]:
        return _action(
            config, "refresh_stale_approvals",
            f"{review['stale_approvals']} approval(s) are out of date after a rescan. Re-review them.",
            "review", "list",
        )
    if review["ready"]:
        return _action(
            config, "review_basket", f"{review['ready']} file(s) are selected for review. Check the approved file list.",
            "review", "list",
        )
    if selected is None and len(sources) > 1:
        return _action(
            config, "choose_source", "Several sources are available. Choose one; nothing is picked for you.",
            "status", "--source", "<id>",
        )
    if selected is None:
        return _action(
            config, "start_first_scan", "Scan a folder to find duplicates.", "duplicates", "<folder>"
        )
    if r["latest_snapshot"] is None:
        if not selected["connected"]:
            return _action(
                config, "reconnect_source", f"Reconnect {selected['path']}, then scan it.", "scan", selected["path"], source_id=sid
            )
        return _action(config, "start_first_scan", "Scan this source to find duplicates.", "duplicates", selected["path"], source_id=sid)
    if review["duplicate_groups"]:
        return _action(
            config, "review_duplicates", f"{review['duplicate_groups']} duplicate group(s) are ready to review.",
            "dashboard", source_id=sid,
        )
    return _action(
        config, "nothing_to_do", "No duplicate groups in the latest snapshot. Nothing has been moved.", source_id=sid
    )


def format_status(result: dict[str, Any]) -> str:
    ws = result["workspace"]
    lines = [f"Workspace: {ws['path']}", f"State: {result['state']}"]
    if result.get("detail"):
        lines.append(f"Detail: {result['detail']}")
    for s in result["sources"]:
        mark = "*" if result["source"] and s["id"] == result["source"]["id"] else " "
        lines.append(f" {mark} source {s['id']}: {s['name']} ({s['path']}) {'connected' if s['connected'] else 'NOT CONNECTED'}")
    snap, att = result["latest_snapshot"], result["latest_attempt"]
    if snap:
        lines.append(f"Latest snapshot: #{snap['id']} completed {snap['completed_at']}, {snap['files_seen']} files")
    if att:
        lines.append(f"Latest attempt: #{att['id']} {att['status']} ({att['health']})")
    for j in result["active_jobs"]:
        lines.append(f"Active: job {j['id']} {j['job_type']} {j['status']}")
    for j in result["interrupted_jobs"]:
        lines.append(f"Interrupted: job {j['id']} {j['job_type']}")
    rv = result["review"]
    lines.append(
        f"Review: {rv['duplicate_groups']} duplicate groups, {rv['ready']} selected, {rv['stale_approvals']} stale approvals"
    )
    for w in result["warnings"]:
        lines.append(f"Warning: {w['message']}")
    a = result["action"]
    lines.append(f"Next: {a['message']}")
    if a["command"]:
        lines.append(f"  {a['command']}")
    return "\n".join(lines)
