"""Exact duplicate analysis using a size → verified-content funnel without large lists."""

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..config import AppConfig
from ..core.identity import ensure_content_identity, stream_identity_candidates
from ..database import Database
from ..jobs import check_cancelled, checkpoint, update_job
from ..relationships import invalidate_relationships, upsert_relationship
from .scope import AnalyserScope, resolve_scope

if TYPE_CHECKING:
    from .provisional import ProvisionalReporter

ANALYSER_NAME = "exact_duplicates"
ANALYSER_VERSION = "3"


def _ensure_candidate_links(
    database: Database,
    config: AppConfig,
    scope: AnalyserScope,
    job_id: int | None = None,
    *,
    allow_sampling: bool = False,
    reporter: "ProvisionalReporter | None" = None,
) -> dict[str, Any]:
    """Hash only sizes with more than one occurrence when no verified link exists yet.

    ``allow_sampling`` (standalone exact search only) lets the optional, off-by-default sample
    planner spare large files whose size cohort is provably distinct; see ``sample_elimination``.

    ``reporter`` (standalone exact search only), when given, observes verified links as they are
    committed and emits provisional progress on stderr. It reads only; it never changes the hashing
    or the results. It is finished *before* the sample-elimination scratch rows are cleared so a
    cohort spared by sampling still reads as resolved in its final poll.

    The size funnel is scoped. Unscoped, a file and its own snapshot from the previous scan share a
    size, so every re-scanned file entered the funnel and the "hash only duplicate candidates"
    optimisation degenerated towards hashing the entire drive, every run.
    """
    from .sample_elimination import clear_eliminations, eliminate_by_sample, scope_key

    sampling: dict[str, Any] | None = None
    if allow_sampling:
        sampling = eliminate_by_sample(database, config, scope, job_id)
    skip = ""
    skip_params: tuple = ()
    if sampling and sampling["files_eliminated"]:
        skip = "AND e.id NOT IN (SELECT entry_id FROM sample_eliminated WHERE scope_key=?)"
        skip_params = (scope_key(scope),)
    where, params = scope.entry_query()
    # Group sizes once, including already linked peers. On a rescan a single
    # new file may be the second occurrence of an already verified size.
    # Filter by the same scope inside the size aggregation without building an
    # inventory-sized ID list. The inner join must also see already linked files.
    links = (
        "LEFT JOIN entry_content_links l ON l.entry_id=e.id"
        if scope.only_unique or scope.only_duplicate_candidates or scope.content_object_ids
        else ""
    )
    stream = stream_identity_candidates(
        database,
        f"""SELECT e.id,e.device_id,e.inode_or_file_id FROM filesystem_entries e
            LEFT JOIN entry_content_links l ON l.entry_id=e.id
                AND l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1
            {scope.evidence_joins()}
            WHERE l.entry_id IS NULL AND {where} {skip} AND e.size_bytes IN
              (SELECT e.size_bytes FROM filesystem_entries e {links} {scope.evidence_joins()}
               WHERE {where} GROUP BY e.size_bytes HAVING COUNT(*)>1)""",
        (*params, *skip_params, *params),
        job_id=job_id,
        phase="hashing candidates",
    )
    if reporter is not None:
        reporter.start()
    try:
        result: dict[str, Any] = dict(
            ensure_content_identity(
                database,
                config,
                # sqlite3.Row is a mapping at runtime (the service reads it by key); typeshed does
                # not model that, so the stream is cast to the documented contract rather than
                # materialised to dicts.
                cast("Iterable[Mapping[str, Any]]", stream),
                job_id,
                scan_run_id=scope.single_run_id,
                record_errors=True,
                progress_phase="hashing candidates",
            )
        )
        # Flush the final provisional poll while the sample-eliminated rows still exist, so a cohort
        # spared by sampling reads as fully resolved rather than stranded as pending.
        if reporter is not None:
            reporter.finish()
    finally:
        if sampling and sampling["files_eliminated"]:
            clear_eliminations(database, scope)
        if reporter is not None:
            reporter.close()
    if sampling is not None:
        result["sampling"] = sampling
    return result


def _member_query(scope: AnalyserScope) -> tuple[str, tuple]:
    """Seek to one content ID and apply scope directly to its few member rows.

    CROSS JOIN fixes the join order even before the first ANALYZE. Otherwise
    SQLite may visit every entry of the scan for each individual content ID.
    """
    where, params = scope.entry_query()
    return (
        f"""SELECT e.id,e.absolute_path FROM entry_content_links l
            CROSS JOIN filesystem_entries e ON e.id=l.entry_id {scope.evidence_joins()}
            WHERE l.content_object_id=? AND l.link_status='VERIFIED' AND l.hash_verified=1
            AND l.size_verified=1 AND {where} ORDER BY length(e.absolute_path),lower(e.absolute_path),e.id""",
        params,
    )


def run_exact_duplicate_analysis(
    database: Database,
    config: AppConfig,
    job_id: int | None = None,
    scope: AnalyserScope | None = None,
) -> None:
    """Create duplicate groups directly from verified content-object links."""
    scope = resolve_scope(database, scope)
    _ensure_candidate_links(database, config, scope, job_id)
    _group_verified(database, scope, job_id, config)


#: ``HOUSEKEEPER_GROUP_BUILDER=reference`` selects the per-group Python loop (diagnostics, parity).
GROUP_BUILDER_ENV = "HOUSEKEEPER_GROUP_BUILDER"


def _is_unfiltered_single_run(scope: AnalyserScope) -> bool:
    """Whether ``scope`` is exactly one scan run with no further narrowing facet.

    The incremental remap derives its dirty set and its guards over the whole current inventory, so it
    is only safe when the request is a plain single-run scope. Any additional facet (a subtree, a source
    root, a mime/extension/size/time/classification filter, a uniqueness filter, a content-id list, or an
    all-history request) means the publisher must honour the scope's own entry predicate and the fast
    path must stand down. New facets added to :class:`AnalyserScope` fail closed: unless listed here as
    an allowed empty/false default, their truthiness here keeps the fast path off until reviewed.
    """
    if scope.single_run_id is None or scope.include_history:
        return False
    return not any(
        (
            scope.under,
            scope.source_id is not None,
            scope.detected_mime,
            scope.extensions,
            scope.size_min is not None,
            scope.size_max is not None,
            scope.older_than,
            scope.newer_than,
            scope.classification,
            scope.only_unique,
            scope.only_duplicate_candidates,
            scope.content_object_ids,
        )
    )


def _group_verified(
    database: Database,
    scope: AnalyserScope,
    job_id: int | None,
    config: AppConfig | None = None,
):
    """Publish exact groups set-based in one transaction; the reference loop stays selectable.

    When the delta fast path is live for an *unfiltered* single-run scope, only the content objects a
    rescan could have touched are refreshed; every other group is reconciled onto the current run's entry
    ids with the publisher's bulk ``prior_entry_id → entry_id`` remap. Any doubt (no config, a multi-run,
    content-scoped, or otherwise filtered request, no plan) publishes the whole scope with no remap,
    exactly as before.

    The fast path demands an unfiltered scope because the remap plan's dirty set and its completeness and
    currency guards are derived over the whole current inventory, not the request's subtree/extension/etc.
    filter. Passing that dirty set to :func:`publish_groups` as ``affected_content_ids`` bypasses the
    scope's own entry predicate, so a filtered scope would otherwise be silently widened to the whole
    inventory — republishing (and remapping) groups the caller never asked to touch.
    """
    if os.environ.get(GROUP_BUILDER_ENV) == "reference":
        return _group_verified_reference(database, scope, job_id)
    from .duplicate_publication import publish_groups

    affected: frozenset[int] | None = None
    remap_run_id: int | None = None
    if config is not None and _is_unfiltered_single_run(scope):
        from .incremental_analysis import plan_exact_remap

        plan = plan_exact_remap(database, config, scope.single_run_id)
        if plan is not None:
            affected = plan.content_ids
            remap_run_id = plan.run_id
    publish_groups(database, scope, job_id, affected_content_ids=affected, remap_run_id=remap_run_id)
    return None


def _group_verified_reference(database: Database, scope: AnalyserScope, job_id: int | None):
    entry_sql, scope_params = scope.entry_id_sql()
    conn = database.connect()
    conn.execute(
        "UPDATE review_decisions SET stale=1,updated_at=CURRENT_TIMESTAMP WHERE target_type='DUPLICATE_GROUP' AND current=1"
    )
    invalidate_relationships(database, relationship_type="EXACT_DUPLICATE_MEMBER")
    # A group's identity is the content object it groups, so groups are upserted in place below
    # rather than deleted and reinserted. Deleting them reallocated ids, which violated the
    # canonical_overrides foreign key — one recorded override broke every later run, permanently —
    # and threw away 181k delete/insert pairs' worth of work per run for no change. Stable ids also
    # mean a user's canonical choice stays attached, so it is honoured here.
    overrides = {
        int(row["content_object_id"]): int(row["canonical_entry_id"])
        for row in database.fetch_all(
            """SELECT g.content_object_id,o.canonical_entry_id FROM canonical_overrides o
               JOIN exact_duplicate_groups g ON g.id=o.duplicate_group_id
               WHERE g.content_object_id IS NOT NULL"""
        )
    }
    if job_id:
        # Revises the same job's total_estimate for this second phase (candidate hashing above has
        # a different, larger denominator) — update_job supports changing it mid-run.
        group_total = database.fetch_one(
            f"""SELECT COUNT(*) AS n FROM (
                 SELECT co.id FROM content_objects co JOIN entry_content_links l ON l.content_object_id=co.id
                 JOIN filesystem_entries e ON e.id=l.entry_id
                 WHERE l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1 AND e.entry_type='file'
                 AND e.id IN ({entry_sql})
                 GROUP BY co.id,co.full_hash,co.size_bytes HAVING COUNT(*)>1)""",
            scope_params,
        )
        update_job(
            database,
            job_id,
            processed_count=0,
            total_estimate=int(group_total["n"]) if group_total else 0,
            current_item="grouping duplicates",
        )
    # Two copies means two copies *in the same snapshot*. Counting across scans made a re-scanned
    # unique file a duplicate of its own previous self — the G2 violation this scoping exists for.
    #
    # Ordered by digest, not by co.id: content-object ids are allocated as hash results arrive from
    # a thread pool, so ordering by id made the traversal depend on thread scheduling. Identical
    # bytes must always produce identical grouping and canonical choices.
    groups = database.iter_rows(
        f"""SELECT co.id AS content_id,co.full_hash,co.size_bytes,COUNT(*) AS member_count
           FROM content_objects co JOIN entry_content_links l ON l.content_object_id=co.id
           JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1 AND e.entry_type='file'
           AND e.id IN ({entry_sql})
           GROUP BY co.id,co.full_hash,co.size_bytes HAVING COUNT(*)>1
           ORDER BY co.full_hash,co.size_bytes""",
        scope_params,
    )
    member_sql, member_params = _member_query(scope)
    completed = 0
    for group in groups:
        if job_id:
            check_cancelled(database, job_id)
        members = database.fetch_all(member_sql, (group["content_id"], *member_params))
        if len(members) < 2:
            continue
        content_id = int(group["content_id"])
        overridden = overrides.get(content_id)
        canonical = next((m for m in members if int(m["id"]) == overridden), members[0])
        reason = (
            "user canonical override"
            if overridden is not None and int(canonical["id"]) == overridden
            else "verified content identity; shortest path"
        )
        row = conn.execute(
            """INSERT INTO exact_duplicate_groups(content_object_id,full_hash,size_bytes,member_count,canonical_entry_id,canonical_selection_reason,verified)
               VALUES(?,?,?,?,?,?,1)
               ON CONFLICT(content_object_id) WHERE content_object_id IS NOT NULL
               DO UPDATE SET member_count=excluded.member_count,
                 canonical_entry_id=excluded.canonical_entry_id,
                 canonical_selection_reason=excluded.canonical_selection_reason,verified=1
               RETURNING id""",
            (
                content_id,
                group["full_hash"],
                group["size_bytes"],
                len(members),
                canonical["id"],
                reason,
            ),
        ).fetchone()
        assert row is not None
        group_id = int(row[0])
        conn.execute("DELETE FROM exact_duplicate_members WHERE group_id=?", (group_id,))
        conn.executemany(
            "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) VALUES(?,?,?,1)",
            [(group_id, member["id"], int(member["id"] == canonical["id"])) for member in members],
        )
        upsert_relationship(
            database,
            "DUPLICATE_GROUP",
            group_id,
            "CONTENT_OBJECT",
            int(group["content_id"]),
            "EXACT_DUPLICATE_MEMBER",
            1.0,
            {"member_count": len(members), "size_bytes": int(group["size_bytes"])},
            "2",
        )
        for member in members:
            upsert_relationship(
                database,
                "DUPLICATE_GROUP",
                group_id,
                "ENTRY",
                int(member["id"]),
                "EXACT_DUPLICATE_MEMBER",
                1.0,
                {"canonical": int(member["id"]) == int(canonical["id"])},
                "2",
            )
        completed += 1
        checkpoint(
            database,
            job_id,
            processed_count=completed,
            state={"phase": "groups", "last_content_object_id": int(group["content_id"])},
        )
    # Retire groups this run no longer stands behind, in two set-based passes:
    #   * content that is not duplicated anywhere, by any measure — pure garbage collection;
    #   * content this scope owns but no longer sees two copies of, which is how a group created
    #     by an older unscoped run (a file paired with its own prior snapshot) gets cleaned up.
    # Groups whose content lies entirely outside this scope belong to another source and are left
    # alone, and a group carrying a user's canonical override is always kept — silently discarding
    # a recorded decision is worse than keeping the row that explains it.
    content_sql, content_params = scope.content_object_id_sql()
    duplicated_globally = """SELECT l.content_object_id FROM entry_content_links l
        JOIN filesystem_entries e ON e.id=l.entry_id
        WHERE l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1 AND e.entry_type='file'
        GROUP BY l.content_object_id HAVING COUNT(*)>1"""
    duplicated_in_scope = f"""SELECT l.content_object_id FROM entry_content_links l
        JOIN filesystem_entries e ON e.id=l.entry_id
        WHERE l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1 AND e.entry_type='file'
        AND e.id IN ({entry_sql})
        GROUP BY l.content_object_id HAVING COUNT(*)>1"""
    conn.execute(
        f"""DELETE FROM exact_duplicate_groups
            WHERE id NOT IN (SELECT duplicate_group_id FROM canonical_overrides)
              AND (content_object_id IS NULL
                   OR content_object_id NOT IN ({duplicated_globally})
                   OR (content_object_id IN ({content_sql})
                       AND content_object_id NOT IN ({duplicated_in_scope})))""",
        (*content_params, *scope_params),
    )
    from ..reports.duplicate_ranking import bump_generation

    bump_generation(conn)
    conn.commit()


def find_duplicates(
    database: Database,
    config: AppConfig,
    source: Path,
    *,
    report: bool = True,
    verify: bool = False,
    progressive: bool = False,
) -> dict:
    """Scan and hash only size collisions on this drive. No parsing or review actions.

    ``progressive`` opts in to provisional progress on stderr (see ``analysers.provisional``). It is
    read-only observation layered over the same candidate hashing; the stdout summary, the HTML
    report, and the stored workspace state are all identical whether or not it is on.
    """
    from ..config import config_fingerprint
    from ..jobs import tracked_job
    from ..reports.contexts import build_duplicates_context
    from ..reports.generator import render_template
    from ..scanner import DriveScanner

    source = source.absolute()
    if not source.is_dir():
        raise NotADirectoryError(source)
    fingerprint = config_fingerprint(config)
    scope = {"source_root": str(source), "verify": verify}
    with tracked_job(database, "FIND_DUPLICATES", scope, fingerprint) as pipeline:
        scanner = DriveScanner(database, config)
        # ``force_rehash=verify`` is also what keeps an explicit verification honest: a forced re-hash
        # can never reuse an unchanged inventory (``reuse_unchanged_inventory`` stands down on
        # ``force_rehash``), so ``--verify`` always re-reads and re-hashes the tree rather than
        # silently resolving to a prior run's stored digests. A non-verify search may reuse an
        # unchanged inventory, which only ever points ``run_id`` at the still-current prior run — the
        # candidate hashing and grouping below then run freshly over it, so results are never stale.
        scanned = scanner.scan(source, resume=not verify, force_rehash=verify, parent_job_id=pipeline)
        run_id = scanner.last_run_id
        assert run_id is not None
        with tracked_job(
            database, "EXACT_DUPLICATES", {"scan_run": run_id}, fingerprint, parent_job_id=pipeline
        ) as job:
            reporter = None
            if progressive:
                from .provisional import ProvisionalReporter

                reporter = ProvisionalReporter(database, run_id)
            hashed = _ensure_candidate_links(
                database,
                config,
                AnalyserScope.for_run(run_id),
                job,
                allow_sampling=not verify,
                reporter=reporter,
            )
            update_job(database, job, error_count=hashed["errors"])
        context = build_duplicates_context(database, config, scan_run_id=run_id, members=report)
        errors = scanned["errors"] + hashed["errors"]
        update_job(database, pipeline, error_count=errors)
        summary: dict = {
            "scan_run_id": run_id,
            "source_root": str(source),
            "files": scanned["files"],
            "files_hashed": hashed["hashed"],
            "bytes_hashed": hashed["bytes"],
            "hard_links_reused": hashed["reused"],
            "errors": errors,
            "sampling": hashed.get("sampling"),
            "duplicate_groups": context["total_groups"],
            "redundant_bytes": context["total_redundant_bytes"],
        }
        if report:
            target = (
                config.workspace
                / config.data["workspace"]["reports_dir"]
                / f"duplicates-{run_id}.html"
            )
            context.update(standalone=True, errors=errors, verify=verify)
            summary["report"] = str(render_template("exact_duplicates.html.j2", context, target))
        return summary
