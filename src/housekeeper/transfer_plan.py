"""Bind a reviewed session to one verified, single-use transfer plan.

``prepare_plan`` writes a private snapshot + plan record under ``<workspace>/plans``; ``execute_plan``
revalidates everything the plan bound, claims it once, then delegates to the existing mover.
The plan ID alone is never authority: the locally stored record, the registered snapshot digest and
the live database must all still agree.
"""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from .database import Database
from .manifests import (
    export_decision_manifest,
    load_manifest,
    validate_manifest_against_database,
    validate_manifest_schema,
)
from .path_utils import is_within, normalize_absolute_path, safe_destination_path
from .review.decisions import session_payload, validate_session
from .review_mover import _preflight, move_approved_entries
from .transfer_lock import transfer_lock
from .verified_transfer import require_transfer_support

OPERATION = "move_to_review"
_LIMITS = [
    "Extended attributes and ACLs are copied only where the platform supports them.",
    "Support for no-follow publication is checked now but is only proven per file at transfer time.",
    "Moves are per file; a batch is not atomic and a failure leaves a per-file receipt.",
]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _plans_dir(database: Database) -> Path:
    d = database.path.parent / "plans"
    d.mkdir(mode=0o700, exist_ok=True)
    if d.is_symlink() or not d.is_dir() or d.stat().st_mode & 0o077:
        raise ValueError("plans must be a private directory in the workspace")
    return d


def _plan_id(body: dict) -> str:
    return _sha(json.dumps(body, sort_keys=True).encode())


def _workspace(database: Database) -> dict:
    info = database.path.stat()
    return {"root": str(database.path.parent.resolve()), "db_dev": info.st_dev, "db_ino": info.st_ino}


def _session_revision(database: Database, session_id: int) -> str:
    s = database.fetch_one("SELECT status,policy_version FROM review_sessions WHERE id=?", (session_id,))
    if s is None:
        raise ValueError("unknown review session")
    rows = database.fetch_all(
        "SELECT id,target_type,target_id,decision,stale,current FROM review_decisions WHERE review_session_id=? ORDER BY id",
        (session_id,),
    )
    return _sha(json.dumps([dict(s), [dict(r) for r in rows]], sort_keys=True).encode())


def _volume(path: Path) -> tuple[int, int, Path]:
    """(device, free bytes, nearest existing ancestor) for a destination that may not exist yet."""
    probe = path
    while not probe.exists():
        probe = probe.parent
    return os.stat(probe).st_dev, shutil.disk_usage(probe).free, probe


def _bound_state(database: Database, entries, review_root: Path) -> dict:
    """Everything about the live world a plan depends on, in comparable JSON form."""
    originals, keepers = _preflight(entries, review_root, database)
    runs = database.fetch_all(
        f"SELECT DISTINCT scan_run_id,source_root FROM current_entries WHERE id IN ({','.join('?' * len(entries))}) ORDER BY 1,2",
        tuple(e.entry_id for e in entries),
    )
    return {
        "source_runs": [dict(r) for r in runs],
        "source_files": {str(e.entry_id): list(_ident(originals[e.entry_id][0])) for e in entries},
        "keepers": {str(cid): [str(p), list(i)] for cid, (p, i) in sorted(keepers.items())},
    }


def _ident(info) -> tuple:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_nlink)


def _check_destination(database: Database, entries, review_root: Path) -> dict:
    require_transfer_support()
    if is_within(review_root, database.path.parent) or is_within(database.path.parent, review_root):
        raise ValueError("review root must not overlap the housekeeper workspace")
    if review_root.exists() and not review_root.is_dir():
        raise ValueError("review root exists and is not a directory")
    if review_root.resolve() != review_root:
        raise ValueError("review root must not pass through a symlink")
    dests = [safe_destination_path(review_root, Path(e.relative_path)) for e in entries]
    if len(set(dests)) != len(dests):
        raise ValueError("duplicate destination paths")
    for d in dests:
        if os.path.lexists(d):
            raise ValueError(f"destination already exists: {d}")
    total = sum(e.size_bytes for e in entries)
    dev, free, _ = _volume(review_root)
    if free < total:
        raise ValueError(f"insufficient free space: need {total} bytes, have {free}")
    return {"device": dev, "free_bytes": free, "selected_bytes": total}


def _approved(database: Database, session_id: int) -> set[int]:
    rows = database.fetch_all(
        "SELECT target_id FROM review_decisions WHERE review_session_id=? AND current=1 "
        "AND target_type='ENTRY' AND decision='APPROVE_FOR_REVIEW' AND stale=0",
        (session_id,),
    )
    return {r["target_id"] for r in rows}


def _register_snapshot(database: Database, session_id: int, revision: str, digest: str, nonce: str) -> int:
    """Insert the snapshot and point the session at it in ONE transaction, after re-checking the
    session revision under the write lock (export_snapshot commits twice, so it is not used here)."""
    conn = database.connect()
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _session_revision(database, session_id) != revision:
            raise ValueError("review session changed during preparation")
        payload = {**session_payload(database, session_id), "manifest_hash": digest, "format": "jsonl", "plan_nonce": nonce}
        cur = conn.execute(
            "INSERT INTO review_snapshots(review_session_id,snapshot_json,manifest_hash) VALUES(?,?,?)",
            (session_id, json.dumps(payload, sort_keys=True, default=str), _sha(json.dumps(payload, sort_keys=True, default=str).encode())),
        )
        conn.execute(
            "UPDATE review_sessions SET analysis_snapshot_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (str(cur.lastrowid), session_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    assert cur.lastrowid is not None
    return cur.lastrowid


def _drop_snapshot(database: Database, snapshot_id: int) -> None:
    conn = database.connect()
    conn.execute("UPDATE review_sessions SET analysis_snapshot_id=NULL WHERE analysis_snapshot_id=?", (str(snapshot_id),))
    conn.execute("DELETE FROM review_snapshots WHERE id=?", (snapshot_id,))
    conn.commit()


def sweep_orphans(database: Database) -> dict[str, int]:
    """Remove prepare leftovers that no plan record references. Caller must hold the transfer lock.

    Claimed (executed or executing) plans are kept: their snapshot is audit evidence.
    """
    plans = _plans_dir(database)
    live = {p.stem.removeprefix("plan-") for p in [*plans.glob("plan-*.json"), *plans.glob("plan-*.claimed")]}
    removed = {"files": 0, "snapshots": 0}
    for p in [*plans.glob("plan-*.manifest.jsonl"), *plans.glob("plan-*.tmp")]:
        match = re.fullmatch(r"plan-([0-9a-f]{32})\.(?:manifest\.jsonl|tmp)", p.name)
        if match and match[1] not in live and p.is_file() and not p.is_symlink():
            p.unlink(missing_ok=True)
            removed["files"] += 1
    for r in database.fetch_all("SELECT id,snapshot_json FROM review_snapshots WHERE snapshot_json LIKE '%plan_nonce%'"):
        nonce = json.loads(r["snapshot_json"]).get("plan_nonce")
        if isinstance(nonce, str) and re.fullmatch("[0-9a-f]{32}", nonce) and nonce not in live:
            _drop_snapshot(database, r["id"])
            removed["snapshots"] += 1
    return removed


def prepare_plan(database: Database, session_id: int, review_root: Path) -> dict[str, Any]:
    with transfer_lock(database.path.parent):
        return _prepare_plan(database, session_id, review_root)


def _prepare_plan(database: Database, session_id: int, review_root: Path) -> dict[str, Any]:
    errors = validate_session(database, session_id)
    if errors:
        raise ValueError("review session is not ready: " + "; ".join(errors))
    review_root = normalize_absolute_path(Path(review_root))
    revision = _session_revision(database, session_id)
    approved_ids = _approved(database, session_id)
    if not approved_ids:
        raise ValueError("no approved, current decisions to transfer")
    plans = _plans_dir(database)
    nonce = uuid.uuid4().hex
    manifest_path = plans / f"plan-{nonce}.manifest.jsonl"
    plan_path = plans / f"plan-{nonce}.json"
    tmp_path = plans / f"plan-{nonce}.tmp"
    snapshot_id = None
    try:
        export_decision_manifest(database, session_id, manifest_path)
        os.chmod(manifest_path, 0o600)
        data = manifest_path.read_bytes()
        entries = load_manifest(manifest_path)
        approved = [e for e in entries if e.approved]
        if {e.entry_id for e in approved} != approved_ids:
            raise ValueError("approved decisions do not match current inventory; rescan and re-review")
        problems = validate_manifest_schema(entries) + validate_manifest_against_database(approved, database)
        if problems:
            raise ValueError("; ".join(problems))
        capacity = _check_destination(database, approved, review_root)
        state = _bound_state(database, approved, review_root)
        digest = _sha(data)
        policy = database.fetch_one("SELECT policy_version FROM review_sessions WHERE id=?", (session_id,))
        if policy is None:
            raise ValueError("missing review session")
        snapshot_id = _register_snapshot(database, session_id, revision, digest, nonce)
        body = {
            "nonce": nonce,
            "operation": OPERATION,
            "workspace": _workspace(database),
            "session_id": session_id,
            "session_revision": revision,
            "policy_version": policy["policy_version"],
            "snapshot_id": snapshot_id,
            "manifest_file": manifest_path.name,
            "manifest_digest": digest,
            "review_root": str(review_root),
            "volume_device": capacity["device"],
            "entries": [e.to_dict() for e in sorted(approved, key=lambda e: e.entry_id)],
            "state": state,
        }
        plan_id = _plan_id(body)
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"plan_id": plan_id, "body": body}, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, plan_path)  # plan becomes visible only when complete
    except BaseException:
        for p in (manifest_path, plan_path, tmp_path):
            p.unlink(missing_ok=True)
        if snapshot_id is not None:
            _drop_snapshot(database, snapshot_id)
        raise
    return {
        "plan_id": plan_id,
        "operation": OPERATION,
        "session_id": session_id,
        "snapshot_id": snapshot_id,
        "snapshot_digest": digest,
        "source_roots": sorted({r["source_root"] for r in state["source_runs"]}),
        "review_root": str(review_root),
        "file_count": len(approved),
        "selected_bytes": capacity["selected_bytes"],
        "free_bytes": capacity["free_bytes"],
        "files": [
            {
                "entry_id": e.entry_id,
                "source_path": e.source_path,
                "destination_path": str(safe_destination_path(review_root, Path(e.relative_path))),
                "size_bytes": e.size_bytes,
                "hash": e.expected_hash,
                "hash_algorithm": e.expected_hash_algorithm,
            }
            for e in sorted(approved, key=lambda e: e.entry_id)
        ],
        "retained_paths": sorted(p for p, _ in state["keepers"].values()),
        "exclusions": sorted(r["entry_id"] for r in database.fetch_all(
            "SELECT target_id AS entry_id FROM review_decisions WHERE review_session_id=? AND current=1 "
            "AND target_type='ENTRY' AND decision<>'APPROVE_FOR_REVIEW'", (session_id,))),
        "limitations": _LIMITS,
        "dry_run_performed": False,
    }


def _load(database: Database, plan_id: str) -> tuple[Path, dict]:
    if len(plan_id) != 64 or any(c not in "0123456789abcdef" for c in plan_id):
        raise ValueError("malformed plan id")
    plans = _plans_dir(database)
    for path in plans.glob("plan-*.json"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        if record.get("plan_id") == plan_id:
            if _plan_id(record["body"]) != plan_id:
                raise ValueError("plan record was altered")
            return path, record["body"]
    raise ValueError("unknown, expired or already executed plan")


def _final_check(database: Database, body: dict) -> None:
    """Last look immediately before the single-use claim: decisions and policy revision unchanged."""
    s = database.fetch_one("SELECT policy_version FROM review_sessions WHERE id=?", (body["session_id"],))
    if s is None or s["policy_version"] != body["policy_version"]:
        raise ValueError("stale plan: review policy changed")
    if _session_revision(database, body["session_id"]) != body["session_revision"]:
        raise ValueError("stale plan: review decisions changed")
    if validate_session(database, body["session_id"]):
        raise ValueError("stale plan: review session no longer valid")


def execute_plan(database: Database, plan_id: str, yes: bool = False) -> Path:
    with transfer_lock(database.path.parent):
        path, body = _load(database, plan_id)
        if body["operation"] != OPERATION or body["workspace"] != _workspace(database):
            raise ValueError("plan belongs to a different workspace or operation")
        manifest_path = path.parent / body["manifest_file"]
        if _sha(manifest_path.read_bytes()) != body["manifest_digest"]:
            raise ValueError("plan snapshot bytes changed")
        if not any(
            (p := json.loads(r["snapshot_json"])).get("session_id") == body["session_id"]
            and p.get("manifest_hash") == body["manifest_digest"]
            and p.get("plan_nonce") == body["nonce"]
            for r in database.fetch_all("SELECT snapshot_json FROM review_snapshots WHERE id=?", (body["snapshot_id"],))
        ):
            raise ValueError("plan snapshot is not registered")
        if _session_revision(database, body["session_id"]) != body["session_revision"]:
            raise ValueError("stale plan: review decisions changed")
        if validate_session(database, body["session_id"]):
            raise ValueError("stale plan: review session no longer valid")
        entries = load_manifest(manifest_path)
        if _sha(manifest_path.read_bytes()) != body["manifest_digest"]:
            raise ValueError("plan snapshot bytes changed")
        approved = [e for e in entries if e.approved]
        if sorted((e.to_dict() for e in approved), key=lambda d: d["entry_id"]) != body["entries"]:
            raise ValueError("plan entries do not match the bound snapshot")
        review_root = Path(body["review_root"])
        problems = validate_manifest_schema(entries) + validate_manifest_against_database(approved, database)
        if problems:
            raise ValueError("stale plan: " + "; ".join(problems))
        cap = _check_destination(database, approved, review_root)
        if cap["device"] != body["volume_device"]:
            raise ValueError("stale plan: destination volume changed")
        if json.loads(json.dumps(_bound_state(database, approved, review_root))) != body["state"]:
            raise ValueError("stale plan: source files, scan runs or retained copies changed")
        if not yes:
            return move_approved_entries(entries, review_root, database, dry_run=True, manifest_path=manifest_path)
        _final_check(database, body)
        claimed = path.with_suffix(".claimed")
        os.rename(path, claimed)  # single use: a second execute cannot find the plan
        return move_approved_entries(entries, review_root, database, yes=True, manifest_path=manifest_path)
