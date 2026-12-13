"""Set-based publication of exact-duplicate groups (PR 3).

The reference loop (``exact_duplicates._group_verified_reference``) walked groups in Python: one
member query per group, one delete and one ``executemany`` per group, and two relationship upserts
per member. This module builds the scoped member relation **once** in a disk-backed TEMP table,
selects each group's keeper with a window function, and publishes groups, members and relationships
with set statements inside **one transaction**, so a cancelled run leaves the previous publication
whole instead of half rewritten.

Invariants kept from the reference path:
  * a group is a content object; group IDs are stable because groups are upserted on
    ``content_object_id`` and never deleted-and-reinserted;
  * keeper = valid user override, else shortest absolute path, then lowercased path, then entry ID;
  * membership is the in-scope VERIFIED, hash-verified current files with two or more copies;
  * groups this scope no longer stands behind are retired, except those carrying a user override;
  * ``review_decisions`` on a group are marked stale whenever that group's membership or keeper
    changes or the group is retired (the reference marked *every* decision stale on every run).

Relationship edges are rewritten only for groups whose published state changed (or whose edges are
missing), never wholesale, so a scoped refresh cannot erase another source's edges.

Incremental publication (PR 2). ``affected_content_ids`` restricts the *refreshed* content objects to
an explicit dirty set — the content whose current membership a rescan could have changed — instead of
every content object the scope reaches. It is the whole value of the incremental path: a group whose
content is not in the dirty set keeps its previous members. The dirty set is passed verbatim (it must
include *vacated* content objects that have no current member left, so their now-empty group is retired),
so it bypasses the current-entry predicate ``scope.content_object_id_sql`` applies. Membership for the
content it does touch is still rederived against the complete current inventory, so a skipped-peer bug
cannot be reintroduced through this door.

The remap. The real scanner allocates a fresh ``filesystem_entries`` row per run, so a group that this
run leaves unrefreshed still points its members, keeper and per-entry edges at the *previous* run's ids.
``remap_run_id`` carries the ``prior_entry_id → entry_id`` map the change record recorded for every
unchanged file; it is staged into an indexed TEMP table and the unrefreshed, unretired groups are
repointed onto the current ids in bulk — inside the same transaction, never one group at a time, and
only for ids the map actually contains (an audit group whose content left the inventory is untouched,
as a full pass would also leave it). ``incremental_analysis.plan_exact_remap`` only produces a plan when
the previous publication is proven complete and current as of the run just before this one, so the remap
cannot leave a stale membership behind.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

from ..database import Database
from ..jobs import check_cancelled, update_job
from ..relationships import mark_graph_cache_stale
from ..reports.duplicate_ranking import bump_generation
from .scope import AnalyserScope, current_inventory_runs

_TEMP_TABLES = (
    "dup_override", "dup_affected", "dup_members", "dup_changed", "dup_removed", "dup_rewrite",
    "dup_remap",
)

#: The verified-evidence predicate shared by membership, candidate reuse and retirement. A link is
#: trustworthy only when it is VERIFIED and both its hash and its size were checked against the file.
_VERIFIED = "l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1"


def publish_groups(
    database: Database,
    scope: AnalyserScope,
    job_id: int | None,
    *,
    affected_content_ids: Iterable[int] | None = None,
    remap_run_id: int | None = None,
) -> dict[str, int]:
    conn = database.connect()
    conn.commit()  # a clean slate: the pragma below and the single publication transaction
    # The writer keeps TEMP in memory for speed; a million-member relation must spill to disk.
    conn.execute("PRAGMA temp_store=FILE")
    try:
        return _publish(database, scope, job_id, affected_content_ids, remap_run_id)
    except BaseException:
        conn.rollback()
        raise
    finally:
        for name in _TEMP_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS temp.{name}")
        conn.execute("PRAGMA temp_store=MEMORY")


def _publish(
    database: Database,
    scope: AnalyserScope,
    job_id: int | None,
    affected_content_ids: Iterable[int] | None = None,
    remap_run_id: int | None = None,
) -> dict[str, int]:
    conn = database.connect()
    # Membership is always the *complete current inventory*, never the request scope. A duplicate
    # group means "two or more copies that exist right now"; a subset scope (one drive of several)
    # must not rewrite a workspace-wide group with only its own members and silently drop the peers
    # on the other drives. The scope only chooses which content objects to refresh — its members are
    # then rederived against every current verified peer.
    current_runs = sorted(current_inventory_runs(database))
    if not current_runs:
        return {"groups": 0, "members": 0, "rewritten": 0, "retired": 0, "remapped": 0, "considered": 0}
    run_list = ",".join(str(r) for r in current_runs)  # ids from the schema, never user input
    for name in _TEMP_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS temp.{name}")

    # The remap (PR 2 incremental publication). The real scanner allocates a fresh entries row per run,
    # so an unchanged file's id moves every scan and the previous publication's member/keeper/edge rows
    # point at the prior run. ``remap_run_id`` carries the ``prior_entry_id → entry_id`` correspondence
    # the change record already recorded for every UNCHANGED file; staging it into an indexed TEMP table
    # lets the groups this run does not refresh be reconciled onto current ids in bulk below, inside this
    # one transaction, instead of being rebuilt. ``None`` (full/scoped pass) skips all of this.
    remapping = remap_run_id is not None
    if remap_run_id is not None:
        conn.execute("CREATE TEMP TABLE dup_remap(old_id INTEGER PRIMARY KEY, new_id INTEGER NOT NULL)")
        conn.execute(
            """INSERT OR IGNORE INTO temp.dup_remap
               SELECT json_extract(ch.evidence_json,'$.prior_entry_id'),ch.entry_id
               FROM scan_entry_changes ch
               WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
                 AND json_extract(ch.evidence_json,'$.prior_entry_id') IS NOT NULL
                 AND json_extract(ch.evidence_json,'$.prior_entry_id')<>ch.entry_id""",
            (int(remap_run_id),),
        )
        # Reconcile user overrides onto the current run's entries *before* keeper selection reads them,
        # so a refreshed override group (its content is always in the dirty set) re-applies the user's
        # choice against a current member instead of silently dropping it to shortest-path.
        conn.execute(
            """UPDATE canonical_overrides
               SET canonical_entry_id=(SELECT r.new_id FROM temp.dup_remap r
                                       WHERE r.old_id=canonical_overrides.canonical_entry_id)
               WHERE canonical_entry_id IN (SELECT old_id FROM temp.dup_remap)"""
        )

    # The set of content objects this run refreshes. An explicit incremental dirty set is staged into a
    # (disk-spillable) TEMP table and used verbatim, so vacated content with no current member is still
    # reached and its group retired; otherwise the whole scope's current content objects are refreshed.
    affected_sql: str
    affected_params: tuple[object, ...]
    if affected_content_ids is not None:
        affected = sorted({int(cid) for cid in affected_content_ids})
        conn.execute("CREATE TEMP TABLE dup_affected(cid INTEGER PRIMARY KEY)")
        conn.execute(
            "INSERT OR IGNORE INTO temp.dup_affected SELECT value FROM json_each(?)",
            (json.dumps(affected),),
        )
        affected_sql, affected_params = "SELECT cid FROM temp.dup_affected", ()
    else:
        affected_sql, affected_params = scope.content_object_id_sql()
    # How many content objects this run even looked at — the denominator the incremental path shrinks.
    considered = int(
        conn.execute(f"SELECT COUNT(*) FROM ({affected_sql})", affected_params).fetchone()[0]
    )

    conn.execute("CREATE TEMP TABLE dup_override(cid INTEGER PRIMARY KEY, eid INTEGER NOT NULL)")
    conn.execute(
        """INSERT INTO temp.dup_override
           SELECT g.content_object_id,o.canonical_entry_id FROM canonical_overrides o
           JOIN exact_duplicate_groups g ON g.id=o.duplicate_group_id
           WHERE g.content_object_id IS NOT NULL"""
    )
    # The member relation, once, over the current inventory, restricted to the content objects this
    # scope is responsible for refreshing. Index (content_id, entry_id); paths are touched only here,
    # to rank keepers, and never again.
    conn.execute(
        f"""CREATE TEMP TABLE dup_members AS
            SELECT cid,eid,n,rk FROM (
              SELECT l.content_object_id cid,e.id eid,
                     COUNT(*) OVER (PARTITION BY l.content_object_id) n,
                     ROW_NUMBER() OVER (PARTITION BY l.content_object_id ORDER BY
                       CASE WHEN ov.eid=e.id THEN 0 ELSE 1 END,
                       length(e.absolute_path),lower(e.absolute_path),e.id) rk
              FROM filesystem_entries e
              JOIN entry_content_links l ON l.entry_id=e.id
              LEFT JOIN temp.dup_override ov ON ov.cid=l.content_object_id
              WHERE {_VERIFIED} AND e.entry_type='file'
                AND e.scan_run_id IN ({run_list})
                AND l.content_object_id IN ({affected_sql}))
            WHERE n>1""",
        affected_params,
    )
    conn.execute("CREATE UNIQUE INDEX temp.dup_members_key ON dup_members(cid,eid)")
    conn.execute("CREATE INDEX temp.dup_members_rank ON dup_members(cid) WHERE rk=1")
    members = int(conn.execute("SELECT COUNT(*) FROM temp.dup_members").fetchone()[0])
    group_total = int(conn.execute("SELECT COUNT(*) FROM temp.dup_members WHERE rk=1").fetchone()[0])
    if job_id:
        update_job(database, job_id, processed_count=0, total_estimate=group_total, current_item="grouping duplicates")
        check_cancelled(database, job_id)  # nothing is written yet: a stop here changes nothing

    # Existing groups whose published membership or keeper differs from what this run found.
    conn.execute("CREATE TEMP TABLE dup_changed(gid INTEGER PRIMARY KEY)")
    conn.execute(
        """INSERT INTO temp.dup_changed
           SELECT g.id FROM exact_duplicate_groups g
           JOIN temp.dup_members k ON k.cid=g.content_object_id AND k.rk=1
           WHERE g.canonical_entry_id IS NOT k.eid
              OR (SELECT COUNT(*) FROM exact_duplicate_members m WHERE m.group_id=g.id)<>k.n
              OR EXISTS (SELECT 1 FROM temp.dup_members d WHERE d.cid=k.cid AND NOT EXISTS
                         (SELECT 1 FROM exact_duplicate_members m
                          WHERE m.group_id=g.id AND m.entry_id=d.eid))"""
    )

    # Groups this run no longer stands behind:
    #   * content not duplicated anywhere in the *current* inventory — garbage collection;
    #   * content this scope owns but that no longer has two current copies.
    # A group whose content lies outside this scope and is still duplicated in the current inventory
    # is another concern's and is left untouched; a group carrying a user override is always kept.
    conn.execute("CREATE TEMP TABLE dup_removed(gid INTEGER PRIMARY KEY)")
    conn.execute(
        f"""INSERT INTO temp.dup_removed
            SELECT g.id FROM exact_duplicate_groups g
            WHERE g.id NOT IN (SELECT duplicate_group_id FROM canonical_overrides)
              AND (g.content_object_id IS NULL
                   OR g.content_object_id NOT IN (
                        -- Duplicated *anywhere ever*, history included: a group whose content is no
                        -- longer in the current inventory but existed in a past snapshot is kept as
                        -- an audit trail (its current_* view is empty), not garbage-collected.
                        SELECT l.content_object_id FROM entry_content_links l
                        JOIN filesystem_entries e ON e.id=l.entry_id
                        WHERE {_VERIFIED} AND e.entry_type='file'
                        GROUP BY l.content_object_id HAVING COUNT(*)>1)
                   OR (g.content_object_id IN ({affected_sql})
                       AND g.content_object_id NOT IN (SELECT cid FROM temp.dup_members)))""",
        affected_params,
    )

    conn.execute(
        """UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP
           WHERE target_type='DUPLICATE_GROUP' AND current=1 AND stale=0
             AND (target_id IN (SELECT gid FROM temp.dup_changed)
                  OR target_id IN (SELECT gid FROM temp.dup_removed))"""
    )

    # Upsert groups in digest order, so group IDs are allocated independent of thread scheduling.
    conn.execute(
        """INSERT INTO exact_duplicate_groups(content_object_id,full_hash,size_bytes,member_count,
               canonical_entry_id,canonical_selection_reason,verified)
           SELECT k.cid,co.full_hash,co.size_bytes,k.n,k.eid,
                  CASE WHEN ov.eid=k.eid THEN 'user canonical override'
                       ELSE 'verified content identity; shortest path' END,1
           FROM temp.dup_members k JOIN content_objects co ON co.id=k.cid
           LEFT JOIN temp.dup_override ov ON ov.cid=k.cid
           WHERE k.rk=1 ORDER BY co.full_hash,co.size_bytes
           ON CONFLICT(content_object_id) WHERE content_object_id IS NOT NULL
           DO UPDATE SET member_count=excluded.member_count,
             canonical_entry_id=excluded.canonical_entry_id,
             canonical_selection_reason=excluded.canonical_selection_reason,verified=1"""
    )

    # Groups whose member and edge rows must be written: changed ones, brand-new ones, and any whose
    # own edge went missing (so a damaged relationship table heals, as the reference path did).
    conn.execute("CREATE TEMP TABLE dup_rewrite(gid INTEGER PRIMARY KEY)")
    conn.execute(
        """INSERT INTO temp.dup_rewrite
           SELECT g.id FROM exact_duplicate_groups g JOIN temp.dup_members k ON k.cid=g.content_object_id AND k.rk=1
           WHERE g.id IN (SELECT gid FROM temp.dup_changed)
              OR NOT EXISTS (SELECT 1 FROM exact_duplicate_members m WHERE m.group_id=g.id)
              OR NOT EXISTS (SELECT 1 FROM relationships r WHERE r.source_type='DUPLICATE_GROUP'
                             AND r.source_id=g.id AND r.relationship_type='EXACT_DUPLICATE_MEMBER'
                             AND r.target_type='CONTENT_OBJECT' AND r.relationship_version='2')"""
    )
    rewritten = int(conn.execute("SELECT COUNT(*) FROM temp.dup_rewrite").fetchone()[0])

    conn.execute(
        "DELETE FROM exact_duplicate_members WHERE group_id IN (SELECT gid FROM temp.dup_rewrite)"
    )
    conn.execute(
        """INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable)
           SELECT g.id,d.eid,d.rk=1,1 FROM temp.dup_members d
           JOIN exact_duplicate_groups g ON g.content_object_id=d.cid
           WHERE g.id IN (SELECT gid FROM temp.dup_rewrite)"""
    )
    conn.execute(
        """DELETE FROM relationships WHERE relationship_type='EXACT_DUPLICATE_MEMBER'
           AND source_type='DUPLICATE_GROUP'
           AND (source_id IN (SELECT gid FROM temp.dup_rewrite)
                OR source_id IN (SELECT gid FROM temp.dup_removed))"""
    )
    # Evidence strings match json.dumps(..., sort_keys=True) byte for byte.
    conn.execute(
        """INSERT INTO relationships(source_type,source_id,target_type,target_id,relationship_type,
               confidence,evidence_json,relationship_version)
           SELECT 'DUPLICATE_GROUP',g.id,'CONTENT_OBJECT',g.content_object_id,'EXACT_DUPLICATE_MEMBER',1.0,
                  printf('{"member_count": %d, "size_bytes": %d}',g.member_count,g.size_bytes),'2'
           FROM exact_duplicate_groups g WHERE g.id IN (SELECT gid FROM temp.dup_rewrite)
           ON CONFLICT(source_type,source_id,target_type,target_id,relationship_type,relationship_version)
           DO UPDATE SET confidence=excluded.confidence,evidence_json=excluded.evidence_json"""
    )
    conn.execute(
        """INSERT INTO relationships(source_type,source_id,target_type,target_id,relationship_type,
               confidence,evidence_json,relationship_version)
           SELECT 'DUPLICATE_GROUP',g.id,'ENTRY',d.eid,'EXACT_DUPLICATE_MEMBER',1.0,
                  printf('{"canonical": %s}',CASE WHEN d.rk=1 THEN 'true' ELSE 'false' END),'2'
           FROM temp.dup_members d JOIN exact_duplicate_groups g ON g.content_object_id=d.cid
           WHERE g.id IN (SELECT gid FROM temp.dup_rewrite)
           ON CONFLICT(source_type,source_id,target_type,target_id,relationship_type,relationship_version)
           DO UPDATE SET confidence=excluded.confidence,evidence_json=excluded.evidence_json"""
    )
    # Reconcile the groups this run did *not* refresh or retire onto the current run's entry ids. Their
    # logical membership and keeper are unchanged — only the ids moved — so the member rows, the keeper
    # and the per-entry edges are repointed through the remap, and review decisions on them are left
    # valid (parity with the full publisher, which also leaves an unchanged group's decisions alone).
    # Members outside the map (an audit group whose content left the inventory) are untouched, exactly
    # as a full pass leaves them. ``excluded`` are the refreshed and retired groups already handled.
    remapped = 0
    if remapping:
        excluded = (
            "group_id NOT IN (SELECT gid FROM temp.dup_rewrite) "
            "AND group_id NOT IN (SELECT gid FROM temp.dup_removed)"
        )
        cur = conn.execute(
            f"""UPDATE exact_duplicate_members
                SET entry_id=(SELECT r.new_id FROM temp.dup_remap r WHERE r.old_id=exact_duplicate_members.entry_id)
                WHERE {excluded} AND entry_id IN (SELECT old_id FROM temp.dup_remap)"""
        )
        remapped = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.execute(
            """UPDATE exact_duplicate_groups
               SET canonical_entry_id=(SELECT r.new_id FROM temp.dup_remap r
                                       WHERE r.old_id=exact_duplicate_groups.canonical_entry_id)
               WHERE id NOT IN (SELECT gid FROM temp.dup_rewrite)
                 AND id NOT IN (SELECT gid FROM temp.dup_removed)
                 AND canonical_entry_id IN (SELECT old_id FROM temp.dup_remap)"""
        )
        conn.execute(
            """UPDATE relationships
               SET target_id=(SELECT r.new_id FROM temp.dup_remap r WHERE r.old_id=relationships.target_id)
               WHERE relationship_type='EXACT_DUPLICATE_MEMBER' AND target_type='ENTRY'
                 AND source_type='DUPLICATE_GROUP'
                 AND source_id NOT IN (SELECT gid FROM temp.dup_rewrite)
                 AND source_id NOT IN (SELECT gid FROM temp.dup_removed)
                 AND target_id IN (SELECT old_id FROM temp.dup_remap)"""
        )
    removed = int(conn.execute("SELECT COUNT(*) FROM temp.dup_removed").fetchone()[0])
    conn.execute("DELETE FROM exact_duplicate_groups WHERE id IN (SELECT gid FROM temp.dup_removed)")
    if rewritten or removed or remapped:
        mark_graph_cache_stale()
    bump_generation(conn)  # same transaction as the publication it describes
    if job_id:
        update_job(database, job_id, processed_count=group_total, current_item="grouping duplicates")
    conn.commit()
    return {
        "groups": group_total,
        "members": members,
        "rewritten": rewritten,
        "retired": removed,
        "remapped": remapped,
        "considered": considered,
    }
