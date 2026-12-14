"""My drives: saved sources and their latest complete snapshots, from stored data only.

Nothing here touches a source's original path, so browsing a disconnected drive is safe and
never remounts, probes or reconnects anything. ``connection`` is therefore never "connected":
it is ``not_checked`` normally, or ``identity_uncertain`` when stored evidence is ambiguous
(several saved sources claim the same mount path). Reconnecting is a separate, explicit action
that must revalidate identity; approvals are never carried over by path alone.
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import Any

MAX_NAME = 120


def check_saved_source(database, root: Path) -> str:
    """Check a user-selected directory before allowing an interactive rescan."""
    from .core.scan_identity import discover_source_identity

    root = root.resolve(strict=True)
    matches = database.fetch_all(
        "SELECT filesystem_uuid,device_metadata_json FROM source_roots WHERE last_mount_path=?",
        (str(root),),
    )
    if not matches:
        return "new"
    if len(matches) != 1:
        raise ValueError("Several drives used this path. Choose a different mount point or workspace.")
    saved = matches[0]
    previous = json.loads(saved["device_metadata_json"])
    uuid, _, current = discover_source_identity(root)
    same_volume = (saved["filesystem_uuid"] == uuid if saved["filesystem_uuid"]
                   else previous.get("device_id") == current.get("device_id"))
    inode = previous.get("root_inode")
    if not same_volume or not inode or inode != current.get("root_inode"):
        raise ValueError("The saved drive or folder identity has changed. Reconnect the original "
                         "or scan the replacement in a separate workspace.")
    return "matched"


def drive_library(database) -> list[dict[str, Any]]:
    rows = database.fetch_all(
        "SELECT id,display_name,source_fingerprint,filesystem_uuid,volume_label,last_seen_at,"
        "first_seen_at,last_mount_path,latest_complete_scan_run_id FROM source_roots ORDER BY id"
    )
    mounts: dict[str, int] = {}
    for r in rows:
        mounts[r["last_mount_path"]] = mounts.get(r["last_mount_path"], 0) + 1
    out = []
    for r in rows:
        snap = database.fetch_one(
            "SELECT id,completed_at,files_seen,bytes_seen,errors_seen FROM scan_runs "
            "WHERE id=COALESCE(?,(SELECT MAX(id) FROM scan_runs "
            "WHERE source_root_fingerprint=? AND status='COMPLETE'))",
            (r["latest_complete_scan_run_id"], r["source_fingerprint"]),
        )
        attempt = database.fetch_one(
            "SELECT id,status,started_at,completed_at,errors_seen FROM scan_runs "
            "WHERE source_root_fingerprint=? ORDER BY id DESC LIMIT 1",
            (r["source_fingerprint"],),
        )
        uncertain = mounts[r["last_mount_path"]] > 1
        out.append(
            {
                "id": r["id"],
                "name": r["display_name"],
                "kind": "drive" if r["filesystem_uuid"] else "folder",
                "volume_label": r["volume_label"],
                "path_hint": r["last_mount_path"],
                "connection": "identity_uncertain" if uncertain else "not_checked",
                "needs_resolution": uncertain,
                "last_seen": r["last_seen_at"],
                "last_indexed": snap["completed_at"] if snap else None,
                "snapshot_id": snap["id"] if snap else None,
                "files": snap["files_seen"] if snap else 0,
                "bytes": snap["bytes_seen"] if snap else 0,
                "latest_attempt": dict(attempt) if attempt else None,
                "errors": (attempt["errors_seen"] or 0) if attempt else 0,
                "historical": True,  # evidence is from the stored snapshot, not the live disk
            }
        )
    return out


def rename_source(database, source_id: int, name: str) -> str:
    """Set the friendly name only. Identity, path hint and snapshots are untouched."""
    clean = " ".join(str(name).split())
    if not clean:
        raise ValueError("Name cannot be empty.")
    if len(clean) > MAX_NAME:
        raise ValueError(f"Name is longer than {MAX_NAME} characters.")
    if any(unicodedata.category(ch).startswith("C") for ch in clean):
        raise ValueError("Name cannot contain control characters.")
    with database.transaction() as c:
        if c.execute("UPDATE source_roots SET display_name=? WHERE id=?", (clean, source_id)).rowcount != 1:
            raise KeyError(source_id)
    return clean
