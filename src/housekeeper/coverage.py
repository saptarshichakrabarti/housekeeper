"""Cross-source coverage: is this source's content verified on another current source?

Buckets: verified elsewhere / no verified match found / unknown. The three claims are kept apart:

* ``covered``  — a verified content link (hash + size verified, sizes agree with the stat'd size)
  exists on BOTH sides, the other file is in that source's current snapshot, and it is a different
  source. Wording is "verified present elsewhere in the selected indexes", never "safe to delete".
* ``unique``   — the file is verified but no verified match was found in the selected indexes. Key
  kept for API compatibility; it is *not* proof of uniqueness, because a target can be incomplete.
* ``unknown``  — this file has no verified hash (or could not be read). Never treated as covered or
  unique.

Covered files are further split by storage evidence: a match on another volume is independent
storage evidence; a match on the same volume (same filesystem UUID) is a second path to the same
disk; when either volume identity is missing the evidence is "volume unknown" and is not counted as
independent. Each source file is counted once however many targets match it. Read-only.
"""

from __future__ import annotations

BUCKETS = ("covered", "unique", "unknown")
EVIDENCE = ("independent", "same_volume", "volume_unknown")

_VERIFIED_LINK = "{a}.link_status='VERIFIED' AND {a}.hash_verified=1 AND {a}.size_verified=1"

# One row per source file; `known` = verified identity on this side, then three match flags.
_MATCH = (
    "SELECT 1 FROM entry_content_links l2 "
    "JOIN current_entries o ON o.id=l2.entry_id "
    "JOIN source_roots so ON so.id=o.source_root_id "
    "WHERE l2.content_object_id=l.content_object_id AND "
    + _VERIFIED_LINK.format(a="l2")
    + " AND o.entry_type='file' AND o.read_error IS NULL AND o.size_bytes=c.size_bytes"
    " AND o.source_root_id<>e.source_root_id{against}"
)

_BASE = (
    """SELECT e.id, e.relative_path, e.size_bytes,
         (c.id IS NOT NULL AND e.read_error IS NULL) AS known,
         EXISTS("""
    + _MATCH
    + """ AND so.filesystem_uuid IS NOT NULL AND so.filesystem_uuid<>:uuid) AS independent,
         EXISTS("""
    + _MATCH
    + """ AND so.filesystem_uuid=:uuid) AS same_volume,
         EXISTS("""
    + _MATCH
    + """) AS any_match
       FROM current_entries e
       LEFT JOIN entry_content_links l ON l.entry_id=e.id AND """
    + _VERIFIED_LINK.format(a="l")
    + """
       LEFT JOIN content_objects c ON c.id=l.content_object_id
            AND c.verification_status='VERIFIED' AND c.size_bytes=e.size_bytes
       WHERE e.source_root_id=:source AND e.entry_type='file'"""
)


def source_roots(database) -> list[dict]:
    """Sources with a current snapshot — the only ones coverage can be computed for or against."""
    return [
        {"id": int(row["id"]), "name": str(row["display_name"]), "path": str(row["last_mount_path"])}
        for row in database.fetch_all(
            "SELECT id,display_name,last_mount_path FROM source_roots "
            "WHERE latest_complete_scan_run_id IS NOT NULL ORDER BY id"
        )
    ]


def resolve_selection(
    database, source_root_id: int, against: list[int] | None = None
) -> tuple[int, list[int] | None, list[int]]:
    """Validate ids. Returns (source, targets, rejected).

    ``targets`` is None for "every other current source", otherwise the de-duplicated explicit list
    with the source itself and sources lacking a current snapshot removed (those are ``rejected``).
    Raises ValueError when the source itself has no current snapshot.
    """
    valid = {item["id"] for item in source_roots(database)}
    source = int(source_root_id)
    if source not in valid:
        raise ValueError(f"source {source} has no completed scan")
    if not against:
        return source, None, []
    requested = list(dict.fromkeys(int(value) for value in against))
    targets = [value for value in requested if value in valid and value != source]
    rejected = [value for value in requested if value not in valid]
    return source, targets, rejected


def _params(source: int, uuid: str | None, targets: list[int] | None) -> tuple[str, dict]:
    """Named parameters: the ``against`` placeholders appear in several subqueries at different
    positions, so positional binding silently drifts."""
    params: dict = {"source": source, "uuid": uuid}
    if targets is None:
        return "", params
    if not targets:
        return " AND 0", params  # explicit selection that left nothing to compare against
    names = [f"against{index}" for index in range(len(targets))]
    params.update(zip(names, targets, strict=True))
    return " AND o.source_root_id IN (" + ",".join(f":{name}" for name in names) + ")", params


def source_info(database, source_root_id: int) -> dict:
    """Snapshot facts shown beside a comparison: date, scope, errors, files, logical bytes."""
    row = database.fetch_all(
        """SELECT sr.id, sr.display_name, sr.last_mount_path, sr.filesystem_uuid, sr.volume_label,
                  r.id AS run_id, r.completed_at, r.errors_seen
           FROM source_roots sr LEFT JOIN scan_runs r ON r.id=sr.latest_complete_scan_run_id
           WHERE sr.id=:id""",
        {"id": int(source_root_id)},
    )
    if not row:
        return {}
    row = row[0]
    stats = database.fetch_all(
        """SELECT COUNT(*) n, COALESCE(SUM(e.size_bytes),0) b,
                  COALESCE(SUM(CASE WHEN c.id IS NULL OR e.read_error IS NOT NULL THEN 1 ELSE 0 END),0) u
           FROM current_entries e
           LEFT JOIN entry_content_links l ON l.entry_id=e.id AND """
        + _VERIFIED_LINK.format(a="l")
        + """
           LEFT JOIN content_objects c ON c.id=l.content_object_id
                AND c.verification_status='VERIFIED' AND c.size_bytes=e.size_bytes
           WHERE e.source_root_id=:id AND e.entry_type='file'""",
        {"id": int(source_root_id)},
    )[0]
    return {
        "id": int(row["id"]),
        "name": str(row["display_name"]),
        "path": str(row["last_mount_path"]),
        "filesystem_uuid": row["filesystem_uuid"],
        "volume_label": row["volume_label"],
        "scan_run_id": row["run_id"],
        "snapshot_at": row["completed_at"],
        "errors": int(row["errors_seen"] or 0),
        "files": int(stats["n"]),
        "bytes": int(stats["b"]),
        "unverified_files": int(stats["u"]),
    }


def coverage(database, source_root_id: int, against: list[int] | None = None, limit: int = 100) -> dict:
    """Bucket counts and bytes for one source, plus its largest files with no verified match."""
    source, targets, rejected = resolve_selection(database, source_root_id, against)
    info = source_info(database, source)
    clause, params = _params(source, info["filesystem_uuid"], targets)
    base = _BASE.format(against=clause)
    # ponytail: three subqueries per file; fine to millions of rows with the link indexes, batch if not.
    rows = database.fetch_all(
        f"""SELECT known, independent, same_volume, any_match, COUNT(*) n,
                   COALESCE(SUM(size_bytes),0) b
            FROM ({base}) GROUP BY known, independent, same_volume, any_match""",
        params,
    )
    buckets = {bucket: {"count": 0, "bytes": 0} for bucket in BUCKETS}
    evidence = {kind: {"count": 0, "bytes": 0} for kind in EVIDENCE}
    for row in rows:
        n, b = int(row["n"]), int(row["b"])
        if not row["known"]:
            bucket = "unknown"
        elif row["any_match"]:
            bucket = "covered"
            kind = (
                "independent"
                if row["independent"]
                else "same_volume"
                if row["same_volume"]
                else "volume_unknown"
            )
            evidence[kind]["count"] += n
            evidence[kind]["bytes"] += b
        else:
            bucket = "unique"
        buckets[bucket]["count"] += n
        buckets[bucket]["bytes"] += b
    unique_files = [
        {"relative_path": str(row["relative_path"]), "size_bytes": int(row["size_bytes"] or 0)}
        for row in database.fetch_all(
            f"""SELECT relative_path,size_bytes FROM ({base})
                WHERE known=1 AND any_match=0 ORDER BY size_bytes DESC LIMIT :limit""",
            {**params, "limit": int(limit)},
        )
    ]
    compared = [item["id"] for item in source_roots(database) if item["id"] != source]
    if targets is not None:
        compared = targets
    target_info = [source_info(database, target) for target in compared]
    caveats = _caveats(info, target_info, rejected, buckets)
    by_target = []
    for target in compared:
        if len(compared) == 1:
            matched = buckets["covered"]["count"]
        else:  # per-target counts overlap by design; the headline numbers above never double count
            matched = coverage(database, source, [target], limit=0)["buckets"]["covered"]["count"]
        by_target.append({"id": target, "name": next(t["name"] for t in target_info if t["id"] == target),
                          "matched_files": matched})
    total = sum(bucket["count"] for bucket in buckets.values())
    return {
        "source_root_id": source,
        "name": info["name"],
        "path": info["path"],
        "info": info,
        "against": list(targets or []),
        "targets": target_info,
        "by_target": by_target,
        "rejected_against": rejected,
        "total_files": total,
        "buckets": buckets,
        "evidence": evidence,
        "caveats": caveats,
        "unique_files": unique_files,
        "summary": (
            f"{buckets['covered']['count']:,} of {total:,} files verified elsewhere · "
            f"{buckets['unique']['count']:,} no verified match found (only copy here in the selected "
            f"indexes) · {buckets['unknown']['count']:,} unknown (no verified hash)"
        ),
    }


def _caveats(info: dict, targets: list[dict], rejected: list[int], buckets: dict) -> list[str]:
    notes: list[str] = []
    if not targets:
        notes.append("Nothing to compare against: no other source with a completed scan is selected.")
    if rejected:
        notes.append(
            "Ignored sources without a completed scan: " + ", ".join(str(item) for item in rejected) + "."
        )
    for target in targets:
        if target["errors"]:
            notes.append(f"{target['name']}: its scan had {target['errors']:,} errors, so it may be incomplete.")
        if target["unverified_files"]:
            notes.append(
                f"{target['name']}: {target['unverified_files']:,} files have no verified hash and "
                "cannot confirm or rule out a match."
            )
    if info.get("errors"):
        notes.append(f"{info['name']}: its scan had {info['errors']:,} errors, so it may be incomplete.")
    if buckets["unique"]["count"]:
        notes.append(
            "'No verified match found' is not proof of uniqueness: it only means the selected "
            "indexes hold no verified copy."
        )
    return notes
