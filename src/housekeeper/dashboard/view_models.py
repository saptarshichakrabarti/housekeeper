"""Typed data passed from dashboard services into Jinja templates."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Metric:
    label: str
    value: int
    kind: str = "count"
    href: str | None = None
    description: str = ""


@dataclass(frozen=True)
class Chart:
    title: str
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class NavBadges:
    """Cheap, current, verified badges for the primary navigation bar.

    Values are ``None`` whenever the underlying metric is absent, stale, or cannot be verified
    without a full-table aggregate.
    """

    reclaimable_bytes: int | None = None
    pending_review: int | None = None
    active_runs: int = 0


@dataclass(frozen=True)
class OverviewViewModel:
    integrity: str
    reclaimable_bytes: int
    metrics: tuple[Metric, ...]
    charts: tuple[Chart, ...]
    refreshed_at: str | None = None
    # True when a scan or analysis job finished after the summaries were last materialized, so the
    # numbers below predate the current state of the drive and a "Refresh now" would change them.
    stale: bool = False
    # Cheap workflow state flags used to render the overview's numbered journey and next action.
    active_runs: int = 0
    duplicate_groups: int = 0
    review_candidates: int = 0
    has_completed_scan: bool = False
    has_analysis: bool = False
    has_any_decisions: bool = False
    has_approved_decisions: bool = False


@dataclass(frozen=True)
class PipelineSource:
    """Honest, per-source scan state for the pipeline control panel.

    Every field is drawn from durable tables (``source_roots``, ``scan_runs``,
    ``scan_directory_work``) with bounded, indexed queries. Nothing here authorizes movement;
    it only reports what has been observed and where the last durable checkpoint sits.
    """

    source_root_id: int | None
    display_name: str
    mount_path: str
    #: Number of COMPLETE scan runs recorded for this source (a COUNT), surfaced to the UI as the
    #: "completed run #" rather than an opaque generation token.
    generation: int
    latest_run_id: int | None
    latest_status: str | None
    #: The newest run has not reached COMPLETE, so its inventory is provisional.
    provisional: bool
    #: A durable COMPLETE scan exists (the authoritative inventory analysis acts on).
    complete: bool
    last_checkpoint_at: str | None
    completed_at: str | None
    #: Bytes observed by the newest run so far (processed, not a known total).
    bytes_scanned: int
    #: Directories still owed by an in-flight/interrupted run (PENDING/LEASED) — the honest
    #: "work remaining" measure, since no durable byte total exists until a run completes.
    outstanding_directories: int
    #: Directories a run could not read (FAILED) — coverage gaps, never inferred as deletions.
    unreadable_directories: int
    #: A prior complete generation exists whose verified evidence a rescan reuses.
    reuses_prior_evidence: bool
    #: Bytes of this source's files with no verified content link yet, drawn from the ``sources``
    #: materialized summary and only when that summary's run_id matches this source's current
    #: complete run. ``None`` means the evidence is missing or from a different run (provisional).
    unverified_bytes: int | None
    #: Files whose verified content link was carried forward unchanged from a prior scan — pure
    #: scanner evidence from the ``sources`` summary, never inferred from the generation count.
    #: ``None`` when the summary is absent or run-mismatched (unknown).
    reused_files: int | None
    #: A resumable top-level job for a safe, source-scoped retry (or ``None``). Never offered when a
    #: later successful job for the same source has superseded the stopped one.
    retry_job_id: int | None
    retry_label: str | None


@dataclass(frozen=True)
class PipelineStatus:
    """Workspace-wide pipeline state backing the Inventory / Exact copies / Compare / Deep cards."""

    sources: tuple[PipelineSource, ...]
    #: At least one source has a durable COMPLETE scan, so analysis actions have real evidence.
    has_complete_scan: bool
    #: Logical bytes = every file's size counted once per path (what the drive reports).
    logical_bytes: int
    #: Guaranteed-recoverable bytes: distinct inodes beyond the keeper across current duplicate
    #: groups (hard-link honest). This is the only honest "physical savings" figure we have.
    reclaimable_bytes: int
    #: Current exact-duplicate groups.
    duplicate_groups: int
    #: Distinct physical copies implicated in duplication (one per inode across all current groups).
    independent_copies: int
    #: Total path memberships across those groups (paths, not inodes). The gap to
    #: ``independent_copies`` is exactly the hard-link aliasing in the corpus.
    duplicate_paths: int
    #: Summaries predate the latest finished job, so the byte figures above are provisional.
    stale: bool


@dataclass(frozen=True)
class ReviewRow:
    entry_id: int
    name: str
    relative_path: str
    source_root: str
    top_level_directory: str
    size_bytes: int
    modified_at: float | None
    classification: str | None
    confidence: float | None
    decision: str | None
    reason_codes: str
    notes: str
    stale: bool
    duplicate_member: bool
    project_member: bool
    image_group_id: int | None
