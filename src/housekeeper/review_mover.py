import json
import os
import uuid
from pathlib import Path

from .database import Database
from .hashing import compute_full_hash, verify_file_against_manifest
from .manifests import validate_manifest_against_database, validate_manifest_schema
from .models import ManifestEntry
from .path_utils import is_within, normalize_absolute_path, safe_destination_path
from .transfer_lock import transfer_lock
from .verified_transfer import (
    file_identity,
    regular_file,
    require_transfer_support,
    verified_transfer,
)


def validate_review_root(review_root: Path, source_root: Path) -> None:
    review_root, source_root = review_root.resolve(), source_root.resolve()
    if is_within(review_root, source_root) or is_within(source_root, review_root):
        raise ValueError("review root and source root must not contain one another")


def _preflight(approved, review_root, database):
    """Treat all approvals as one removal set, including overlapping source roots."""
    identities = set()
    originals = {}
    groups = {}
    keepers = {}
    destinations = set()
    if review_root.resolve() != review_root:
        raise ValueError("review root must not pass through a symlink")
    for e in approved:
        row = database.fetch_one(
            """SELECT e.source_root,l.content_object_id,c.primary_reason_code,c.canonical_entry_id,
                      m.group_id,g.canonical_entry_id AS keeper
               FROM current_entries e JOIN entry_content_links l ON l.entry_id=e.id
               JOIN classifications c ON c.entry_id=e.id
               LEFT JOIN exact_duplicate_members m ON m.entry_id=e.id
               LEFT JOIN exact_duplicate_groups g ON g.id=m.group_id WHERE e.id=?""",
            (e.entry_id,),
        )
        if row is None:
            raise ValueError("inventory changed, export a fresh manifest")
        validate_review_root(review_root, Path(row["source_root"]))
        dest = safe_destination_path(review_root, Path(e.relative_path))
        if dest.resolve() != dest or dest in destinations:
            raise ValueError(f"unsafe or repeated review destination: {dest}")
        destinations.add(dest)
        info = regular_file(Path(e.source_path))
        key = (info.st_dev, info.st_ino)
        if info.st_nlink != 1 or key in identities:
            raise ValueError("refusing a hard-linked or repeated source")
        identities.add(key)
        originals[e.entry_id] = (info, row["content_object_id"])
        if row["keeper"] == e.entry_id:
            raise ValueError("refusing to move the canonical copy")
        # Only known non-duplicate rules may stage a unique file.
        unique_cleanup = row["primary_reason_code"] in {
            "OFFICE_TEMPORARY_LOCK_FILE",
            "PYTHON_BYTECODE_CACHE",
            "VIRTUAL_ENVIRONMENT",
            "NODE_MODULES",
        }
        cid = row["content_object_id"]
        if cid in groups:
            continue
        if (
            row["group_id"]
            or row["canonical_entry_id"]
            or not unique_cleanup
            or database.fetch_one(
                """SELECT 1 FROM entry_content_links l JOIN current_entries e ON e.id=l.entry_id
               WHERE l.content_object_id=? AND l.entry_id<>? AND l.link_status='VERIFIED' LIMIT 1""",
                (cid, e.entry_id),
            )
        ):
            groups[cid] = e
    for cid, example in groups.items():
        candidates = database.iter_rows(
            """SELECT e.absolute_path FROM entry_content_links l JOIN current_entries e ON e.id=l.entry_id
               WHERE l.content_object_id=? AND l.link_status='VERIFIED' AND l.hash_verified=1
                 AND l.size_verified=1 AND e.entry_type='file' AND e.scan_status='OK'""",
            (cid,),
        )
        for candidate in candidates:
            path = Path(candidate["absolute_path"])
            try:
                info = regular_file(path)
                if (info.st_dev, info.st_ino) in identities:
                    continue
                h = compute_full_hash(path, example.expected_hash_algorithm, 8_388_608)
                if (
                    h.stable
                    and h.digest == example.expected_hash
                    and file_identity(regular_file(path)) == file_identity(info)
                ):
                    keepers[cid] = (path, file_identity(info))
                    break
            except (OSError, ValueError):
                continue
        else:
            raise ValueError("refusing to move the last verified copy of a content object")
    return originals, keepers


def move_approved_entries(
    entries: list[ManifestEntry],
    review_root: Path,
    database: Database,
    dry_run=False,
    yes=False,
    manifest_path: Path | None = None,
) -> Path:
    # Dry runs write PLANNED rows too, so every call excludes other transfers (re-entrant for plans).
    with transfer_lock(database.path.parent):
        return _move_approved_entries(entries, review_root, database, dry_run, yes, manifest_path)


def _move_approved_entries(entries, review_root, database, dry_run, yes, manifest_path) -> Path:
    approved = [e for e in entries if e.approved]
    if approved and not dry_run and not yes:
        raise ValueError("refusing to move without --yes; use --dry-run first")
    errors = validate_manifest_schema(entries) + validate_manifest_against_database(
        approved, database
    )
    if errors:
        raise ValueError("; ".join(errors))
    if manifest_path is not None:
        _verify_exported_snapshot(database, manifest_path)
    review_root = normalize_absolute_path(review_root)
    originals, keepers = _preflight(approved, review_root, database)
    tx = database.path.parent / "manifests" / f"transaction-{uuid.uuid4().hex}.jsonl"
    tx.parent.mkdir(parents=True, exist_ok=True)
    conn = database.connect()
    with tx.open("x", encoding="utf-8") as out:
        for e in approved:
            dest = safe_destination_path(review_root, Path(e.relative_path))
            src = Path(e.source_path)
            result = {
                "entry_id": e.entry_id,
                "source_path": str(src),
                "destination_path": str(dest),
                "expected_size": e.size_bytes,
                "expected_hash": e.expected_hash,
                "expected_hash_algorithm": e.expected_hash_algorithm,
            }
            row_id = conn.execute(
                """INSERT INTO move_transactions(transaction_run_id,source_entry_id,source_path,
                   destination_path,expected_size,expected_hash,expected_hash_algorithm,status)
                   VALUES(?,?,?,?,?,?,?,'PLANNED')""",
                (
                    tx.stem,
                    e.entry_id,
                    str(src),
                    str(dest),
                    e.size_bytes,
                    e.expected_hash,
                    e.expected_hash_algorithm,
                ),
            ).lastrowid
            conn.commit()

            original, cid = originals[e.entry_id]

            def before_remove(e=e, cid=cid, row_id=row_id):
                row = database.fetch_one(
                    """SELECT l.content_object_id FROM current_entries e
                       JOIN entry_content_links l ON l.entry_id=e.id
                       JOIN classifications c ON c.entry_id=e.id
                       WHERE e.id=? AND c.classification=? AND l.link_status='VERIFIED'
                         AND l.hash_verified=1 AND l.size_verified=1
                         AND NOT EXISTS (SELECT 1 FROM exact_duplicate_groups g
                                         WHERE g.content_object_id=l.content_object_id
                                         AND g.canonical_entry_id=e.id)""",
                    (e.entry_id, e.classification),
                )
                if row is None or row["content_object_id"] != cid:
                    raise ValueError("inventory changed during move")
                conn.execute(
                    """UPDATE move_transactions SET status='PREPARED',pre_move_hash=expected_hash,
                       post_move_hash=expected_hash WHERE id=?""",
                    (row_id,),
                )
                conn.commit()
                keeper = keepers.get(cid)
                if keeper and file_identity(regular_file(keeper[0])) != keeper[1]:
                    raise ValueError("verified keeper changed during move")

            try:
                require_transfer_support()
                if os.path.lexists(dest):
                    raise FileExistsError(str(dest))
                if dry_run:
                    verify_file_against_manifest(
                        src, e.size_bytes, e.expected_hash, e.expected_hash_algorithm
                    )
                    result["status"] = "DRY_RUN"
                else:
                    warning = verified_transfer(
                        src,
                        dest,
                        e.expected_hash_algorithm,
                        e.expected_hash,
                        original,
                        before_remove,
                    )
                    if warning:
                        result["warning"] = warning
                    result.update(
                        status="MOVED",
                        pre_move_hash=e.expected_hash,
                        post_move_hash=e.expected_hash,
                    )
            except (OSError, ValueError) as exc:
                result.update(status="FAILED", error=str(exc))
            out.write(json.dumps(result) + "\n")
            out.flush()
            os.fsync(out.fileno())
            conn.execute(
                "UPDATE move_transactions SET status=?,error=?,completed_at=CURRENT_TIMESTAMP WHERE id=?",
                (result["status"], result.get("error") or result.get("warning"), row_id),
            )
            conn.commit()
    return tx


def _verify_exported_snapshot(database: Database, manifest_path: Path) -> None:
    """Decision manifests are executable only when their exported snapshot still matches."""
    if not manifest_path.is_file() or manifest_path.suffix.lower() not in {".jsonl", ".json"}:
        return  # Legacy CSV manifests remain supported through the normal hash preflight.
    records = [
        json.loads(line)
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    session_ids = {
        record.get("review_session_id") for record in records if record.get("review_session_id")
    }
    if not session_ids:
        return
    if len(session_ids) != 1:
        raise ValueError("manifest contains more than one review session")
    digest = __import__("hashlib").sha256(manifest_path.read_bytes()).hexdigest()
    for row in database.iter_rows("SELECT snapshot_json FROM review_snapshots"):
        payload = json.loads(row["snapshot_json"])
        if payload.get("session_id") in session_ids and payload.get("manifest_hash") == digest:
            return
    raise ValueError("decision manifest is not backed by a matching immutable review snapshot")
