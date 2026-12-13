"""Read-only dashboard queries, intentionally separate from HTTP rendering."""

from __future__ import annotations

import json
import time

from .filters import ReviewFilter
from .view_models import (
    Chart,
    Metric,
    NavBadges,
    OverviewViewModel,
    PipelineSource,
    PipelineStatus,
    ReviewRow,
)

# Job states a dashboard-startable pipeline can be re-submitted from. Mirrors the runner's own
# RESUMABLE set at the state level; kept here so the service does not import the runner.
_RETRYABLE_STATES = ("PAUSED", "CANCELLED", "FAILED", "INTERRUPTED")
_RETRYABLE_JOB_TYPES = ("QUICKSTART", "ANALYSE_ALL", "CLASSIFICATION", "REPORT_GENERATION", "SCAN")

# The only job types the dashboard's scoped retry endpoint accepts: a stopped top-level scan of a
# single source. Analyse/classify/report jobs are not source-scoped and are never resumed this way.
_RETRYABLE_SCAN_TYPES = ("SCAN", "QUICKSTART")


def _scope_source_root(raw: object) -> str | None:
    """The ``source_root`` of a job's scope, or ``None`` if the scope JSON is malformed.

    Tolerant by design: a non-text column, JSON that does not parse, a non-object top level, or a
    missing/blank/non-string ``source_root`` all collapse to ``None`` rather than raising.
    """
    if not isinstance(raw, (str, bytes)):
        return None
    try:
        scope = json.loads(raw)
    except (TypeError, ValueError):
        return None
    path = scope.get("source_root") if isinstance(scope, dict) else None
    return path if isinstance(path, str) and path else None

# In-process safety net on top of the materialized summaries: even a burst of concurrent loads
# recomputes the view model at most once every TTL. The summaries themselves only change on a
# scan/analyse or an explicit "Refresh now", so this is generous.
OVERVIEW_TTL_SECONDS = 45.0

# Materialized chart key -> the title the overview template keys its bar rendering off of.
_CHART_TITLES = {
    "file_types": "File types",
    "classification_bytes": "Classification bytes",
    "top_level": "Top-level directories",
    "scan_history": "Scan history",
    "analyser_completion": "analyser completion",
}


class DashboardService:
    def __init__(self, database):
        self.database = database
        self._overview_cache: tuple[float, OverviewViewModel] | None = None

    def invalidate_overview(self) -> None:
        """Drop the cached overview so the next load reflects a fresh refresh immediately."""
        self._overview_cache = None

    def overview(self) -> OverviewViewModel:
        cached = self._overview_cache
        if cached is not None and time.monotonic() - cached[0] < OVERVIEW_TTL_SECONDS:
            return cached[1]
        model = self._build_overview()
        self._overview_cache = (time.monotonic(), model)
        return model

    def _summary(self, key: str) -> tuple[dict, str | None]:
        """A materialized summary's parsed value and its refreshed_at, or ({}, None) if absent."""
        row = self.database.fetch_one(
            "SELECT value_json,refreshed_at FROM materialized_summaries WHERE summary_key=?", (key,)
        )
        if not row:
            return {}, None
        return json.loads(row["value_json"]), row["refreshed_at"]

    def _latest_completed_job_at(self) -> str | None:
        """Latest completion timestamp via 1-row indexed probes on idx_jobs_status."""
        timestamps: list[str] = []
        for status in ("COMPLETED", "COMPLETED_WITH_ERRORS"):
            row = self.database.fetch_one(
                "SELECT completed_at FROM jobs WHERE status=? AND completed_at IS NOT NULL "
                "ORDER BY updated_at DESC, id DESC LIMIT 1",
                (status,),
            )
            if row and row["completed_at"] is not None:
                timestamps.append(str(row["completed_at"]))
        return max(timestamps) if timestamps else None

    def _active_top_level_runs(self) -> int:
        """Count active top-level jobs via indexed probe over active states only."""
        row = self.database.fetch_one(
            "SELECT COUNT(*) n FROM jobs WHERE parent_job_id IS NULL "
            "AND status IN ('PENDING','RUNNING','PAUSING','CANCELLING')"
        )
        return int((row["n"] if row else 0) or 0)

    def nav_badges(self) -> NavBadges:
        """Cheap, current, verified counts for navigation badges.

        Reads only the pre-materialized ``overview`` and ``classifications`` summary rows (never
        ``charts`` and never full-table aggregates) plus tiny indexed probes on ``jobs`` and
        ``review_decisions``. Any count that is missing, stale, or unverifiable without a full
        join is omitted (``None``) rather than guessed.
        """
        rows = self.database.fetch_all(
            "SELECT summary_key,value_json,refreshed_at FROM materialized_summaries "
            "WHERE summary_key IN ('overview','classifications')"
        )
        summaries = {str(row["summary_key"]): (json.loads(row["value_json"]), row["refreshed_at"]) for row in rows}
        overview, overview_refreshed = summaries.get("overview", ({}, None))
        classifications, class_refreshed = summaries.get("classifications", ({}, None))

        latest_completed = self._latest_completed_job_at()
        active_runs = self._active_top_level_runs()

        def is_fresh(refreshed_at: str | None) -> bool:
            if refreshed_at is None:
                return False
            if latest_completed is None:
                return True
            return str(latest_completed) <= str(refreshed_at)

        reclaimable_bytes: int | None = None
        if is_fresh(overview_refreshed) and "reclaimable_bytes" in overview:
            value = int(overview["reclaimable_bytes"])
            if value > 0:
                reclaimable_bytes = value

        pending_review: int | None = None
        if is_fresh(class_refreshed):
            review_candidates = sum(
                int(count)
                for classification, count in classifications.items()
                if classification.startswith("REVIEW_")
            )
            if review_candidates > 0:
                # Only verifiable without a full join when no entry decisions have been recorded yet.
                has_entry_decisions = bool(
                    self.database.fetch_one(
                        "SELECT 1 FROM review_decisions WHERE target_type='ENTRY' AND current=1 LIMIT 1"
                    )
                )
                if not has_entry_decisions:
                    pending_review = review_candidates

        return NavBadges(
            reclaimable_bytes=reclaimable_bytes,
            pending_review=pending_review,
            active_runs=active_runs,
        )

    def _build_overview(self) -> OverviewViewModel:
        # Served entirely from materialized_summaries + one tiny live jobs count — no full-table
        # scan runs on a normal page load regardless of inventory size. The summaries are refreshed
        # at the end of every scan/analyse and on demand via "Refresh now".
        overview, refreshed_at = self._summary("overview")
        classifications, _ = self._summary("classifications")
        charts_data, _ = self._summary("charts")
        # Active-run count stays live: it is volatile and cheap (indexed, tiny jobs table), and a
        # materialized value would lie about a job started seconds ago.
        active_runs = self._active_top_level_runs()
        logical_bytes = int(overview.get("logical_bytes", 0))
        unique_bytes = int(overview.get("unique_content_bytes", 0))
        # Prefer the hard-link-honest reclaimable materialized by the analyser (distinct inodes
        # beyond the keeper). Fall back to the old logical-minus-unique estimate only for a summary
        # written before that key existed, so an un-refreshed database still shows a number.
        reclaimable_bytes = int(
            overview.get("reclaimable_bytes", max(0, logical_bytes - unique_bytes))
        )
        review_candidates = sum(
            int(count)
            for classification, count in classifications.items()
            if classification.startswith("REVIEW_")
        )
        metrics = (
            Metric(
                "Sources",
                int(overview.get("sources", 0)),
                description="Indexed storage roots",
            ),
            Metric(
                "Entries",
                int(overview.get("entries", 0)),
                href="/review",
                description="Files and folders indexed",
            ),
            Metric(
                "Content objects",
                int(overview.get("content_objects", 0)),
                href="/graph",
                description="Distinct hashed payloads",
            ),
            Metric(
                "Logical bytes",
                logical_bytes,
                kind="bytes",
                href="/review",
                description="Total indexed file size",
            ),
            Metric(
                "Unique bytes",
                unique_bytes,
                kind="bytes",
                href="/graph",
                description="Size after exact deduplication",
            ),
            Metric(
                "Duplicate groups",
                int(overview.get("duplicate_groups", 0)),
                href="/duplicates",
                description="Exact-match file sets",
            ),
            Metric(
                "Review candidates",
                review_candidates,
                href="/review",
                description="Items suggested for review",
            ),
            Metric(
                "Protected",
                int(classifications.get("PROTECTED", 0)),
                href="/review?protected=true",
                description="Excluded from movement",
            ),
            Metric(
                "Kept",
                int(classifications.get("KEEP", 0)),
                href="/review?classification=KEEP",
                description="Items classified to retain",
            ),
            Metric(
                "Analysis errors",
                int(classifications.get("ERROR", 0)),
                href="/review?classification=ERROR",
                description="Items needing attention",
            ),
            Metric(
                "Artifacts",
                int(overview.get("analysis_artifacts", 0)),
                href="/activity?view=stages",
                description="Stored analysis results",
            ),
            Metric(
                "Active runs",
                active_runs,
                href="/activity?view=runs",
                description="Top-level operations queued or in progress",
            ),
        )
        charts = tuple(
            Chart(
                _CHART_TITLES[key],
                tuple(charts_data[key]["columns"]),
                tuple(tuple(row) for row in charts_data[key]["rows"]),
            )
            for key in _CHART_TITLES
            if key in charts_data
        )
        integrity = "not checked" if refreshed_at else "not yet computed"
        duplicate_groups = int(overview.get("duplicate_groups", 0))
        has_completed_scan = (
            int(overview.get("entries", 0)) > 0
            or bool(self.database.fetch_one("SELECT 1 FROM scan_runs WHERE status='COMPLETE' LIMIT 1"))
        )
        has_analysis = has_completed_scan and (
            int(overview.get("content_objects", 0)) > 0
            or duplicate_groups > 0
            or int(overview.get("analysis_artifacts", 0)) > 0
            or sum(int(count) for count in classifications.values()) > 0
        )
        has_any_decisions = has_completed_scan and bool(
            self.database.fetch_one(
                "SELECT 1 FROM review_decisions d "
                "JOIN review_sessions s ON s.id=d.review_session_id "
                "WHERE s.status='OPEN' AND d.current=1 AND d.stale=0 "
                "AND (d.target_type<>'ENTRY' OR EXISTS(SELECT 1 FROM current_entries e WHERE e.id=d.target_id)) "
                "LIMIT 1"
            )
        )
        has_approved_decisions = has_completed_scan and bool(
            self.database.fetch_one(
                "SELECT 1 FROM review_decisions d "
                "JOIN review_sessions s ON s.id=d.review_session_id "
                "WHERE s.status='OPEN' AND d.current=1 AND d.stale=0 "
                "AND d.decision='APPROVE_FOR_REVIEW' "
                "AND (d.target_type<>'ENTRY' OR EXISTS(SELECT 1 FROM current_entries e WHERE e.id=d.target_id)) "
                "LIMIT 1"
            )
        )
        return OverviewViewModel(
            integrity,
            reclaimable_bytes,
            metrics,
            charts,
            refreshed_at,
            self._summaries_are_stale(refreshed_at),
            active_runs=active_runs,
            duplicate_groups=duplicate_groups,
            review_candidates=review_candidates,
            has_completed_scan=has_completed_scan,
            has_analysis=has_analysis,
            has_any_decisions=has_any_decisions,
            has_approved_decisions=has_approved_decisions,
        )

    def _summaries_are_stale(self, refreshed_at: str | None) -> bool:
        """Has any job completed since the summaries were last materialized?

        A scan records a durable ``SCAN`` job that settles COMPLETED alongside every analysis job,
        so the tiny jobs table captures both without touching the inventory — the overview stays a
        summaries-plus-jobs read. Both timestamps are SQLite CURRENT_TIMESTAMP text (UTC, lexically
        ordered), so a string compare is exact; an error-tolerant job still mutated state and counts.
        A summary never computed but with completed work behind it is stale by definition.
        """
        latest = self._latest_completed_job_at()
        if latest is None:
            return False
        return refreshed_at is None or latest > str(refreshed_at)

    def validate_scan_retry(self, job_id: int) -> bool:
        """Whether ``job_id`` is a stopped, un-superseded top-level scan/quickstart of a source.

        This is the server-side gate for ``/control/retry`` and mirrors the retry offer built in
        ``pipeline_status`` exactly, so the endpoint accepts only what the control panel would have
        offered. A job qualifies when all of the following hold:

        * it exists and is top-level (``parent_job_id IS NULL``);
        * its status is one of the resumable states;
        * its type is ``SCAN`` or ``QUICKSTART`` — analyse/classify/report jobs are not source
          scoped and are rejected here even though the runner could otherwise resume them;
        * its scope JSON parses to an object naming a non-empty ``source_root``; and
        * no later successful top-level job for that same source exists.

        The supersession check is uncapped on purpose: a stale stopped scan stays rejected even if
        hundreds of unrelated jobs have since run, which a ``LIMIT``-bounded scan could miss.
        A malformed scope on either the candidate or any later job collapses to "no source" and is
        simply skipped, never raised.
        """
        row = self.database.fetch_one(
            "SELECT id,job_type,status,scope_json FROM jobs WHERE id=? AND parent_job_id IS NULL",
            (job_id,),
        )
        if row is None:
            return False
        if str(row["status"]) not in _RETRYABLE_STATES:
            return False
        if str(row["job_type"]) not in _RETRYABLE_SCAN_TYPES:
            return False
        source = _scope_source_root(row["scope_json"])
        if source is None:
            return False
        for later in self.database.fetch_all(
            "SELECT scope_json FROM jobs WHERE parent_job_id IS NULL AND id>? "
            "AND status IN ('COMPLETED','COMPLETED_WITH_ERRORS')",
            (int(row["id"]),),
        ):
            if _scope_source_root(later["scope_json"]) == source:
                return False
        return True

    def pipeline_status(self) -> PipelineStatus:
        """Per-source scan state plus workspace byte figures for the pipeline control panel.

        Deliberately cheap: ``source_roots`` and ``scan_runs`` are small operational tables, the
        per-source newest-run lookup is a single indexed probe, and the outstanding/unreadable
        directory counts hit ``idx_scan_directory_work_state``. The byte figures come from the
        already-materialized ``overview`` summary — no full-table aggregate runs on render.
        """
        overview, refreshed_at = self._summary("overview")
        source_evidence, _ = self._summary("sources")
        logical_bytes = int(overview.get("logical_bytes", 0))
        reclaimable_bytes = int(overview.get("reclaimable_bytes", 0))
        duplicate_groups = int(overview.get("duplicate_groups", 0))
        independent_copies = int(overview.get("independent_copies", 0))
        duplicate_paths = int(overview.get("duplicate_paths", 0))

        # Newest successful top-level job id per source path. A stopped job can only be retried if it
        # is newer than this, so a later COMPLETED run can never be undone by resuming a stale one.
        superseded_at: dict[str, int] = {}
        for job in self.database.fetch_all(
            "SELECT id,scope_json FROM jobs WHERE parent_job_id IS NULL "
            "AND status IN ('COMPLETED','COMPLETED_WITH_ERRORS') ORDER BY id DESC LIMIT 200"
        ):
            path = _scope_source_root(job["scope_json"])
            if path is not None and path not in superseded_at:
                superseded_at[path] = int(job["id"])

        # Resumable top-level jobs, newest first, mapped by source path so a source can offer a
        # safe scoped retry. Bounded; the jobs table is small and this is one indexed scan. A job is
        # only offered when no later successful job for the same source has superseded it.
        retry_by_path: dict[str, tuple[int, str]] = {}
        state_placeholders = ",".join("?" * len(_RETRYABLE_STATES))
        type_placeholders = ",".join("?" * len(_RETRYABLE_JOB_TYPES))
        for job in self.database.fetch_all(
            "SELECT id,job_type,scope_json FROM jobs "
            f"WHERE parent_job_id IS NULL AND status IN ({state_placeholders}) "
            f"AND job_type IN ({type_placeholders}) ORDER BY id DESC LIMIT 200",
            (*_RETRYABLE_STATES, *_RETRYABLE_JOB_TYPES),
        ):
            path = _scope_source_root(job["scope_json"])
            if path is None or path in retry_by_path:
                continue
            job_id = int(job["id"])
            if job_id <= superseded_at.get(path, 0):
                continue
            retry_by_path[path] = (job_id, str(job["job_type"]))

        sources: list[PipelineSource] = []
        has_complete_scan = False
        for root in self.database.fetch_all(
            "SELECT id,display_name,last_mount_path,source_fingerprint,"
            "latest_complete_scan_run_id FROM source_roots ORDER BY display_name LIMIT 500"
        ):
            fingerprint = str(root["source_fingerprint"])
            generation = int(
                (
                    self.database.fetch_one(
                        "SELECT COUNT(*) n FROM scan_runs "
                        "WHERE source_root_fingerprint=? AND status='COMPLETE'",
                        (fingerprint,),
                    )
                    or {"n": 0}
                )["n"]
                or 0
            )
            latest = self.database.fetch_one(
                "SELECT id,status,bytes_seen,last_checkpoint_at,completed_at "
                "FROM scan_runs WHERE source_root_fingerprint=? ORDER BY id DESC LIMIT 1",
                (fingerprint,),
            )
            complete_run_id = root["latest_complete_scan_run_id"]
            completed_at: str | None = None
            if complete_run_id is not None:
                done = self.database.fetch_one(
                    "SELECT completed_at FROM scan_runs WHERE id=?", (complete_run_id,)
                )
                completed_at = str(done["completed_at"]) if done and done["completed_at"] else None
            latest_status = str(latest["status"]) if latest else None
            provisional = latest is not None and latest_status != "COMPLETE"
            complete = complete_run_id is not None
            has_complete_scan = has_complete_scan or complete
            outstanding = 0
            unreadable = 0
            if provisional and latest is not None:
                work = {
                    str(row["state"]): int(row["n"])
                    for row in self.database.fetch_all(
                        "SELECT state,COUNT(*) n FROM scan_directory_work "
                        "WHERE scan_run_id=? GROUP BY state",
                        (int(latest["id"]),),
                    )
                }
                outstanding = work.get("PENDING", 0) + work.get("LEASED", 0)
                unreadable = work.get("FAILED", 0)
            mount_path = str(root["last_mount_path"])
            retry = retry_by_path.get(mount_path)
            # Per-source verification evidence, trusted only when the summary was built from this
            # source's current complete run. A missing entry, a missing run_id, or a run_id that
            # does not match the source's current complete run leaves both figures unknown (None)
            # rather than reporting stale or mismatched numbers.
            evidence = source_evidence.get(mount_path)
            unverified_bytes: int | None = None
            reused_files: int | None = None
            if (
                isinstance(evidence, dict)
                and complete_run_id is not None
                and evidence.get("run_id") == int(complete_run_id)
            ):
                unverified_bytes = int(evidence.get("unverified_bytes", 0))
                reused_files = int(evidence.get("reused_files", 0))
            sources.append(
                PipelineSource(
                    source_root_id=int(root["id"]),
                    display_name=str(root["display_name"]),
                    mount_path=mount_path,
                    generation=generation,
                    latest_run_id=int(latest["id"]) if latest else None,
                    latest_status=latest_status,
                    provisional=provisional,
                    complete=complete,
                    last_checkpoint_at=(
                        str(latest["last_checkpoint_at"])
                        if latest and latest["last_checkpoint_at"]
                        else None
                    ),
                    completed_at=completed_at,
                    bytes_scanned=int(latest["bytes_seen"] or 0) if latest else 0,
                    outstanding_directories=outstanding,
                    unreadable_directories=unreadable,
                    reuses_prior_evidence=reused_files is not None and reused_files > 0,
                    unverified_bytes=unverified_bytes,
                    reused_files=reused_files,
                    retry_job_id=retry[0] if retry else None,
                    retry_label=retry[1] if retry else None,
                )
            )

        return PipelineStatus(
            sources=tuple(sources),
            has_complete_scan=has_complete_scan,
            logical_bytes=logical_bytes,
            reclaimable_bytes=reclaimable_bytes,
            duplicate_groups=duplicate_groups,
            independent_copies=independent_copies,
            duplicate_paths=duplicate_paths,
            stale=self._summaries_are_stale(refreshed_at),
        )

    def review_rows(self, filters: ReviewFilter, limit: int, after_id: int) -> list[ReviewRow]:
        where, params = filters.where_clause()
        rows = self.database.fetch_all(
            f"""SELECT e.id,e.name,e.relative_path,e.source_root,e.size_bytes,e.modified_at,c.classification,c.confidence,
                COALESCE(d.decision,'') decision,COALESCE(c.reason_codes_json,'[]') reason_codes,COALESCE(d.user_note,'') notes,COALESCE(d.stale,0) stale,
                EXISTS(SELECT 1 FROM current_exact_duplicate_members dm WHERE dm.entry_id=e.id) duplicate_member,
                EXISTS(SELECT 1 FROM current_projects p WHERE p.root_entry_id=e.id) project_member,
                (SELECT rg.id FROM current_exact_duplicate_members edm
                 JOIN entry_content_links ecl ON ecl.entry_id=edm.entry_id
                 JOIN current_relationship_group_members rgm ON rgm.content_object_id=ecl.content_object_id
                 JOIN current_relationship_groups rg ON rg.id=rgm.group_id AND rg.group_type='IMAGE_SIMILARITY'
                 WHERE edm.entry_id=e.id ORDER BY rg.id LIMIT 1) image_group_id
                FROM current_entries e LEFT JOIN classifications c ON c.entry_id=e.id
                LEFT JOIN review_decisions d ON d.target_type='ENTRY' AND d.target_id=e.id AND d.current=1
                WHERE {where} AND e.id>? ORDER BY e.id LIMIT ?""",
            (*params, after_id, limit),
        )
        return [
            ReviewRow(
                entry_id=int(row["id"]),
                name=str(row["name"]),
                relative_path=str(row["relative_path"]),
                source_root=str(row["source_root"]),
                top_level_directory=str(row["relative_path"]).split("/", 1)[0],
                size_bytes=int(row["size_bytes"] or 0),
                modified_at=row["modified_at"],
                classification=row["classification"],
                confidence=row["confidence"],
                decision=str(row["decision"]) or None,
                reason_codes=str(row["reason_codes"]),
                notes=str(row["notes"]),
                stale=bool(row["stale"]),
                duplicate_member=bool(row["duplicate_member"]),
                project_member=bool(row["project_member"]),
                image_group_id=(int(row["image_group_id"]) if row["image_group_id"] else None),
            )
            for row in rows
        ]
