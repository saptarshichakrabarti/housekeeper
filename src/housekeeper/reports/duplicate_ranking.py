"""A disposable, generation-stamped ranking of exact-duplicate groups (PR 3).

The workspace-wide duplicates report ranks every group by redundant bytes on each request: an
aggregate over every member row (~800 ms at a million paths) to return 500 rows. This stores that
ranking once per publication and serves fixed pages from an index (~0.2 ms).

**Never an authority.** A ranking is a presentation cache. Move preflight, manifests and review all
re-read live verified links; nothing here may authorize a movement.

Validity. A ranking is trusted only while its ``validity_key`` equals the current one: the sorted
current scan runs plus the group-publication generation (bumped in the same transaction as every
group publication). Any mismatch rebuilds it. The previous generation is deleted only after the new
one is complete and its pointer swapped, in one transaction, so an interrupted build leaves the old
generation intact. A non-writable database object falls back to the live aggregate.
"""

from __future__ import annotations

from typing import Any

SCOPE_CURRENT = "current"
GENERATION_SETTING = "duplicate_groups_generation"

# The live aggregate: one physical identity counts once; entries without a device/inode count as
# individual (unknown) identities and are reported separately.
_AGGREGATE = """SELECT g.id,g.full_hash,g.size_bytes,COUNT(*) member_count,
        COUNT(DISTINCT CASE WHEN e.device_id IS NOT NULL AND e.inode_or_file_id IS NOT NULL
              THEN e.device_id || ':' || e.inode_or_file_id ELSE 'entry:' || e.id END) physical,
        SUM(CASE WHEN e.device_id IS NULL OR e.inode_or_file_id IS NULL THEN 1 ELSE 0 END) unknown_identities
    FROM exact_duplicate_groups g JOIN exact_duplicate_members m ON m.group_id=g.id
         JOIN current_entries e ON e.id=m.entry_id
    WHERE g.verified=1 GROUP BY g.id HAVING COUNT(*)>=2"""

#: The keyset predicate shared by the stored page and the live page: strictly after the composite
#: cursor in ``redundant_bytes DESC, full_hash ASC, group_id ASC`` order. ``{id_col}`` is the id
#: column's name in the queried relation (``group_id`` in the ranking table, ``id`` live).
_AFTER_PREDICATE = (
    "(redundant_bytes<? OR (redundant_bytes=? AND (full_hash>? OR (full_hash=? AND {id_col}>?))))"
)


def bump_generation(conn) -> None:
    """Record that duplicate groups were (re)published. Call inside the publishing transaction."""
    conn.execute(
        """INSERT INTO workspace_settings(setting_key,setting_value) VALUES(?, '1')
           ON CONFLICT(setting_key) DO UPDATE SET
             setting_value=CAST(CAST(setting_value AS INTEGER)+1 AS TEXT),updated_at=CURRENT_TIMESTAMP""",
        (GENERATION_SETTING,),
    )


def validity_key(database) -> str:
    runs = sorted(
        int(r["latest_complete_scan_run_id"])
        for r in database.fetch_all(
            "SELECT latest_complete_scan_run_id FROM source_roots WHERE latest_complete_scan_run_id IS NOT NULL"
        )
    )
    row = database.fetch_one(
        "SELECT setting_value FROM workspace_settings WHERE setting_key=?", (GENERATION_SETTING,)
    )
    return f"runs={','.join(map(str, runs))};publication={row['setting_value'] if row else 0}"


def current_state(database, scope_key: str = SCOPE_CURRENT) -> dict[str, Any] | None:
    """The valid ranking for this scope, or ``None`` if absent or out of date."""
    row = database.fetch_one(
        "SELECT * FROM duplicate_ranking_state WHERE scope_key=?", (scope_key,)
    )
    if row is None or row["validity_key"] != validity_key(database):
        return None
    return dict(row)


def build_ranking(database, scope_key: str = SCOPE_CURRENT) -> dict[str, Any]:
    """Build the next generation and swap the pointer, atomically. Returns the new state."""
    conn = database.connect()
    conn.commit()
    key = validity_key(database)
    previous = conn.execute(
        "SELECT generation FROM duplicate_ranking_state WHERE scope_key=?", (scope_key,)
    ).fetchone()
    generation = (int(previous[0]) if previous else 0) + 1
    try:
        conn.execute(
            f"""INSERT INTO duplicate_ranking(scope_key,generation,group_id,full_hash,size_bytes,
                    member_count,physical,unknown_identities,redundant_bytes)
                SELECT ?,?,id,full_hash,size_bytes,member_count,physical,unknown_identities,
                       size_bytes*(physical-1)
                FROM ({_AGGREGATE})""",
            (scope_key, generation),
        )
        totals = conn.execute(
            """SELECT COUNT(*),COALESCE(SUM(redundant_bytes),0) FROM duplicate_ranking
               WHERE scope_key=? AND generation=?""",
            (scope_key, generation),
        ).fetchone()
        conn.execute(
            """INSERT INTO duplicate_ranking_state(scope_key,generation,validity_key,built_at,
                   total_groups,total_redundant_bytes) VALUES(?,?,?,CURRENT_TIMESTAMP,?,?)
               ON CONFLICT(scope_key) DO UPDATE SET generation=excluded.generation,
                 validity_key=excluded.validity_key,built_at=excluded.built_at,
                 total_groups=excluded.total_groups,
                 total_redundant_bytes=excluded.total_redundant_bytes""",
            (scope_key, generation, key, int(totals[0]), int(totals[1])),
        )
        conn.execute(
            "DELETE FROM duplicate_ranking WHERE scope_key=? AND generation<>?", (scope_key, generation)
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    state = current_state(database, scope_key)
    assert state is not None
    return state


def page(
    database,
    state: dict[str, Any],
    limit: int = 500,
    after: tuple[int, str, int] | None = None,
) -> list[dict[str, Any]]:
    """Rows in rank order. ``after`` is the composite cursor ``(redundant_bytes, full_hash, group_id)``
    of the last row already seen: the next page seeks past it in the covering index."""
    sql = """SELECT group_id id,full_hash,size_bytes,member_count,physical,unknown_identities,redundant_bytes
             FROM duplicate_ranking INDEXED BY idx_duplicate_ranking_order
             WHERE scope_key=? AND generation=?"""
    params: list[Any] = [state["scope_key"], state["generation"]]
    if after is not None:
        # redundant_bytes DESC, full_hash ASC, group_id ASC: strictly after the cursor.
        sql += " AND " + _AFTER_PREDICATE.format(id_col="group_id")
        params += [after[0], after[0], after[1], after[1], after[2]]
    sql += " ORDER BY redundant_bytes DESC,full_hash,group_id LIMIT ?"
    params.append(limit)
    return [dict(r) for r in database.fetch_all(sql, tuple(params))]


def live_page(
    database,
    limit: int = 500,
    after: tuple[int, str, int] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """One page of the live aggregate, in the same rank order and cursor shape as :func:`page`.

    For a database that cannot persist a ranking — a read-only view. The aggregate is recomputed per
    page, but ``total_groups`` and ``total_redundant_bytes`` are taken over the whole aggregate in a
    CROSS JOIN that the cursor never filters, so every page of one snapshot reports the same totals.

    Returns ``(rows, totals)``; ``rows`` match :func:`page`'s shape (``id``, not ``group_id``), and
    ``totals`` is ``{"total_groups", "total_redundant_bytes"}``.
    """
    after_clause = "1"
    params: list[Any] = []
    if after is not None:
        after_clause = _AFTER_PREDICATE.format(id_col="id")
        params += [after[0], after[0], after[1], after[1], after[2]]
    sql = f"""WITH ranked AS (
            SELECT id,full_hash,size_bytes,member_count,physical,unknown_identities,
                   size_bytes*(physical-1) redundant_bytes
            FROM ({_AGGREGATE})),
          totals AS (SELECT COUNT(*) tg,COALESCE(SUM(redundant_bytes),0) tb FROM ranked)
       SELECT ranked.id,ranked.full_hash,ranked.size_bytes,ranked.member_count,ranked.physical,
              ranked.unknown_identities,ranked.redundant_bytes,totals.tg,totals.tb
       FROM ranked,totals WHERE {after_clause}
       ORDER BY redundant_bytes DESC,full_hash,id LIMIT ?"""
    params.append(limit)
    raw = database.fetch_all(sql, tuple(params))
    if raw:
        totals = {"total_groups": int(raw[0]["tg"]), "total_redundant_bytes": int(raw[0]["tb"])}
    else:
        # A page past the final cursor still owes the caller the whole ranking's totals.
        row = database.fetch_one(
            f"SELECT COUNT(*) tg,COALESCE(SUM(size_bytes*(physical-1)),0) tb FROM ({_AGGREGATE})"
        )
        totals = {"total_groups": int(row["tg"]), "total_redundant_bytes": int(row["tb"])}
    keep = ("id", "full_hash", "size_bytes", "member_count", "physical", "unknown_identities", "redundant_bytes")
    rows = [{k: r[k] for k in keep} for r in raw]
    return rows, totals


def cursor_of(row: dict[str, Any]) -> tuple[int, str, int]:
    return (int(row["redundant_bytes"]), str(row["full_hash"]), int(row["id"]))
