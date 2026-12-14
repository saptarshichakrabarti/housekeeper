import json
from pathlib import Path

from .constants import LEGACY_HASH_ALGORITHM
from .hashing import compute_full_hash
from .transfer_lock import transfer_lock
from .verified_transfer import regular_file, require_transfer_support, verified_transfer


def _algorithm(record: dict) -> str:
    """The function that produced this record's ``expected_hash``.

    Transactions written before the field existed used SHA-256, so re-hashing them under today's
    default would report every intact review copy as HASH_MISMATCH — a false alarm on exactly the
    files a restore is meant to rescue.
    """
    return str(record.get("expected_hash_algorithm") or LEGACY_HASH_ALGORITHM)


def verify_transaction(manifest: Path) -> list[dict]:
    """Re-hash every moved file at its destination to confirm the review copy is intact.

    Operates on a transaction manifest (as written by ``move-to-review``), never a review
    manifest.  Each moved record is verified independently and never modified.
    """
    results = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("status") != "MOVED":
            record["verify_status"] = "SKIPPED"
        else:
            destination = Path(record["destination_path"])
            if not destination.is_file():
                record["verify_status"] = "MISSING_DESTINATION"
            elif compute_full_hash(destination, _algorithm(record), 8_388_608).digest != record.get(
                "expected_hash"
            ):
                record["verify_status"] = "HASH_MISMATCH"
            else:
                record["verify_status"] = "VERIFIED"
        results.append(record)
    return results


def restore_transaction(manifest: Path, dry_run=False, yes=False, database=None):
    if dry_run:  # read-only preview: no exclusion needed
        return _restore_transaction(manifest, dry_run, yes, database)
    # Transaction manifests live in <workspace>/manifests; without a database infer the workspace.
    workspace = database.path.parent if database is not None else Path(manifest).resolve().parent.parent
    with transfer_lock(workspace):
        return _restore_transaction(manifest, dry_run, yes, database)


def _restore_transaction(manifest: Path, dry_run, yes, database):
    results = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r.get("status") != "MOVED":
            continue
        src, dst = Path(r["destination_path"]), Path(r["source_path"])
        algorithm = _algorithm(r)
        if src.is_symlink() or src.parent.resolve() != src.absolute().parent:
            r["restore_status"] = "UNSAFE_SOURCE"
        elif not src.is_file():
            r["restore_status"] = "MISSING_REVIEW_COPY"
        elif src.stat().st_nlink != 1:
            r["restore_status"] = "UNSAFE_SOURCE"
        elif compute_full_hash(src, algorithm, 8_388_608).digest != r["expected_hash"]:
            r["restore_status"] = "HASH_MISMATCH"
        elif dst.is_symlink() or dst.parent.resolve() != dst.absolute().parent:
            r["restore_status"] = "UNSAFE_DESTINATION"
        elif dst.exists():
            r["restore_status"] = (
                "DESTINATION_EXISTS"
                if not dst.is_file()
                or compute_full_hash(dst, algorithm, 8_388_608).digest != r["expected_hash"]
                else "ALREADY_SATISFIED"
            )
        elif not dry_run and not yes:
            r["restore_status"] = "CONFIRMATION_REQUIRED"
        else:
            try:
                require_transfer_support()
                if dry_run:
                    r["restore_status"] = "DRY_RUN"
                else:
                    warning = verified_transfer(
                        src, dst, algorithm, r["expected_hash"], regular_file(src), lambda: None
                    )
                    if warning:
                        r["restore_warning"] = warning
                    r["restore_status"] = "RESTORED"
            except (OSError, ValueError) as exc:
                r.update(restore_status="FAILED", restore_error=str(exc))
        if database is not None and not dry_run and yes:
            database.connect().execute(
                """UPDATE move_transactions SET restore_status=?,
                   restored_at=CASE WHEN ?='RESTORED' THEN CURRENT_TIMESTAMP ELSE restored_at END
                   WHERE transaction_run_id=? AND source_path=? AND destination_path=? AND expected_hash=?""",
                (
                    r["restore_status"],
                    r["restore_status"],
                    manifest.stem,
                    str(dst),
                    str(src),
                    r["expected_hash"],
                ),
            )
            database.connect().commit()
        results.append(r)
    return results
