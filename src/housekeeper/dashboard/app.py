"""Local, bounded dashboard.  It can record review decisions but never moves data."""

import base64
import binascii
import hashlib
import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from ..config import DEFAULTS, AppConfig
from ..constants import LEGACY_HASH_ALGORITHM
from ..core.progress import eta_seconds, format_duration, seconds_since, throughput
from ..review.wizard import MAX_GROUPS_PER_REQUEST


def create_app(
    database,
    read_only: bool = False,
    contact_sheet_dir: Path | None = None,
    config: AppConfig | None = None,
):
    try:
        from fastapi import FastAPI, Form, Header, HTTPException, Query
        from fastapi import Path as ApiPath
        from fastapi.responses import FileResponse, HTMLResponse
        from fastapi.staticfiles import StaticFiles
    except ImportError as exc:
        raise RuntimeError(
            "Install the dashboard extra: pip install 'housekeeper[dashboard]'"
        ) from exc
    from jinja2 import Environment, FileSystemLoader, select_autoescape
    from markupsafe import Markup

    from ..graph.builder import build_projection
    from ..review.decisions import record_decision
    from .filters import (
        ReviewFilter,
        classification_label,
        decision_label,
        filesizeformat,
        job_type_label,
        reason_labels,
        relativetime,
        thousands,
    )
    from .services import DashboardService

    csrf_token = secrets.token_urlsafe(24)
    # dashboard.page_size / maximum_page_size were duplicated as literals in every endpoint's
    # Query(...) default, so editing them did nothing. Resolved once, here, where the endpoints are
    # defined. CSRF validation below is unconditional and has no switch.
    dashboard = config.section("dashboard") if config else DEFAULTS["dashboard"]
    page_size = int(dashboard["page_size"])
    maximum_page_size = int(dashboard["maximum_page_size"])
    graph_settings = config.section("graph") if config else DEFAULTS["graph"]
    hard_nodes = int(graph_settings["hard_max_nodes"])
    hard_edges = int(graph_settings["hard_max_edges"])

    static_dir = Path(__file__).with_name("static")
    templates = Environment(
        loader=FileSystemLoader(Path(__file__).with_name("templates")),
        autoescape=select_autoescape(["html", "xml"]),
    )
    templates.filters.update(
        filesizeformat=filesizeformat,
        thousands=thousands,
        relativetime=relativetime,
        classification_label=classification_label,
        decision_label=decision_label,
        reason_labels=reason_labels,
    )
    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            if runner is not None:
                import asyncio

                await asyncio.to_thread(runner.shutdown)

    app = FastAPI(title="housekeeper", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
    # Every read-only surface (the service and all GET endpoints) goes through the per-thread
    # read-only connection pool; only the writer connection (`database`) records decisions, runs
    # control operations, and reconciles jobs. WAL lets the many readers run without serializing
    # against each other or the background runner's writes.
    reader = database.reader()
    service = DashboardService(reader)
    runner = None
    if config is not None and not read_only:
        from .runner import OperationRunner

        runner = OperationRunner(config)

    def maybe_reconcile() -> None:
        """Settle orphaned jobs so the UI reflects reality, never a phantom running operation.

        Read-only dashboards observe without mutating, so they skip it. Everywhere else this is
        cheap (it scans only the handful of non-terminal job rows) and must never surface an error
        into a page render, so any failure is swallowed — a poll tick is not the place to crash."""
        if read_only:
            return
        try:
            from ..jobs import reconcile_stale_jobs

            reconcile_stale_jobs(database)
        except Exception:  # noqa: BLE001,S110 - reconciliation is best-effort housekeeping
            pass

    # Reap jobs stranded by a previous process (a killed CLI run, a restarted dashboard) up front,
    # so the very first page load already shows honest state instead of stale "running" rows.
    maybe_reconcile()
    def build_navigation(active_path: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Build the primary desktop/mobile navigation model with current item & group state."""
        badges = service.nav_badges()
        active_runs = max(badges.active_runs, 1) if _runner_busy() else badges.active_runs

        def mark_items(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
            out: list[dict[str, Any]] = []
            has_active = False
            for item in items:
                is_current = item.get("path") is not None and item["path"] == active_path
                if is_current:
                    has_active = True
                out.append({**item, "current": is_current})
            return out, has_active

        find_savings_items, fs_primary_active = mark_items(
            [
                {
                    "href": "/wizard",
                    "path": "wizard",
                    "label": "Guided duplicate review",
                    "description": "Preview & apply bulk duplicate rules",
                },
                {
                    "href": "/duplicates",
                    "path": "duplicates",
                    "label": "All duplicate groups",
                    "description": "Exact-content groups by reclaimable space",
                },
            ]
        )
        find_savings_advanced, fs_advanced_active = mark_items(
            [
                {
                    "href": "/advanced-duplicates",
                    "path": "advanced-duplicates",
                    "label": "Advanced duplicates",
                    "description": "Tiered similarity & content relationships",
                },
                {
                    "href": "/chunk-overlap",
                    "path": "chunk-overlap",
                    "label": "Chunk overlap",
                    "description": "Partial shared-chunk matches",
                },
            ]
        )
        explore_items, explore_active = mark_items(
            [
                {"href": "/documents", "path": "documents", "label": "Documents"},
                {"href": "/images", "path": "images", "label": "Images"},
                {"href": "/projects", "path": "projects", "label": "Projects"},
                {"href": "/events", "path": "events", "label": "Events"},
                {"href": "/derivations", "path": "derivations", "label": "Derivations"},
                {"href": "/backups", "path": "backups", "label": "Backups"},
                {"href": "/record-series", "path": "record-series", "label": "Record series"},
                {"href": "/preservation", "path": "preservation", "label": "Preservation"},
                {"href": "/treemap", "path": "treemap", "label": "Treemap"},
            ]
        )
        more_items, more_active = mark_items(
            [
                {
                    "href": "/coverage",
                    "path": "coverage",
                    "label": "Coverage",
                    "description": "Verified copies across drives",
                },
                {
                    "href": "/graph",
                    "path": "graph",
                    "label": "Graph",
                    "description": "Interactive folder & relationship map",
                },
                {
                    "href": "/learning",
                    "path": "learning",
                    "label": "Learning",
                    "description": "Active-learning suggestion models",
                },
                {
                    "href": "/manifests",
                    "path": "manifests",
                    "label": "Manifests",
                    "description": "Review sessions & CLI move manifests",
                },
            ]
        )
        more_diagnostics, _ = mark_items(
            [
                {
                    "href": "/activity?view=stages",
                    "path": None,
                    "label": "Pipeline stages",
                    "description": "Per-stage job telemetry & diagnostics",
                },
                {
                    "href": "/review?classification=ERROR",
                    "path": None,
                    "label": "Analysis errors",
                    "description": "Items flagged with analysis errors",
                },
            ]
        )

        nav_items: list[dict[str, Any]] = [
            {
                "kind": "link",
                "id": "overview",
                "label": "Overview",
                "href": "/",
                "current": active_path == "",
                "badge": None,
            },
            {
                "kind": "dropdown",
                "id": "find-savings",
                "label": "Find savings",
                "align": "start",
                "columns": 1,
                "active": fs_primary_active or fs_advanced_active,
                "items": find_savings_items,
                "advanced_label": "Advanced options",
                "advanced_items": find_savings_advanced,
                "advanced_open": fs_advanced_active,
                "badge": (
                    {
                        "kind": "bytes",
                        "value": badges.reclaimable_bytes,
                        "tone": "ok",
                        "title": "Estimated reclaimable duplicate space (cached current summary)",
                    }
                    if badges.reclaimable_bytes
                    else None
                ),
            },
            {
                "kind": "link",
                "id": "review",
                "label": "Review",
                "href": "/review",
                "current": active_path == "review",
                "badge": (
                    {
                        "kind": "count",
                        "value": badges.pending_review,
                        "tone": "neutral",
                        "title": f"{badges.pending_review:,} review candidates pending (cached current summary)",
                    }
                    if badges.pending_review
                    else None
                ),
            },
            {
                "kind": "dropdown",
                "id": "explore",
                "label": "Explore",
                "align": "start",
                "columns": 2,
                "active": explore_active,
                "items": explore_items,
                "advanced_items": [],
                "advanced_open": False,
                "badge": None,
            },
            {
                "kind": "link",
                "id": "activity",
                "label": "Activity",
                "href": "/activity",
                "current": active_path == "activity",
                "badge": (
                    {
                        "kind": "count",
                        "value": active_runs,
                        "tone": "active",
                        "title": f"{active_runs} active operation{'s' if active_runs != 1 else ''}",
                    }
                    if active_runs > 0
                    else None
                ),
            },
            {
                "kind": "dropdown",
                "id": "more",
                "label": "More",
                "align": "end",
                "columns": 1,
                "active": more_active,
                "items": more_items,
                "section_label": "Diagnostics",
                "section_items": more_diagnostics,
                "advanced_items": [],
                "advanced_open": False,
                "badge": None,
            },
        ]
        nav_cta: dict[str, Any] | None = (
            {
                "label": "Scan & analyse",
                "href": "/control",
                "current": active_path == "control",
            }
            if runner is not None
            else None
        )
        return nav_items, nav_cta

    def build_overview_journey(model) -> dict[str, Any]:
        """Derive the Overview's numbered journey and contextual next action from honest state."""
        has_run = runner is not None
        running = _runner_busy() or model.active_runs > 0
        control_href = "/control" if has_run else None

        def step(label: str, note: str, state: str, href: str | None) -> dict[str, Any]:
            return {"label": label, "note": note, "state": state, "href": href}

        if running:
            scan_state = "done" if model.has_completed_scan else "current"
            analyse_state = "current" if model.has_completed_scan else "upcoming"
            return {
                "state": "running",
                "tone": "active",
                "badge_tone": "cobalt",
                "status_label": "Operation running",
                "summary": "A scan or analysis job is active. Stay here or follow live progress in Activity.",
                "primary_action": {"kind": "link", "label": "View live activity", "href": "/activity"},
                "secondary_actions": (
                    [{"label": "Open Scan & analyse", "href": "/control"}] if has_run else []
                ),
                "cli_hint": None,
                "steps": [
                    step("Scan", "Index drives", scan_state, control_href),
                    step("Analyse", "Hash & classify", analyse_state, control_href),
                    step("Find savings", "Triage duplicates", "upcoming", "/wizard"),
                    step("Review", "Record decisions", "upcoming", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        if model.stale:
            return {
                "state": "stale",
                "tone": "warn",
                "badge_tone": "amber",
                "status_label": "Summaries out of date",
                "summary": (
                    "A scan or analysis finished after these summaries were computed. "
                    "Refresh summaries before acting on totals."
                ),
                "primary_action": (
                    {"kind": "refresh", "label": "Refresh summaries"}
                    if not read_only
                    else None
                ),
                "secondary_actions": [{"label": "View activity", "href": "/activity"}],
                "cli_hint": (
                    "Dashboard is read-only — refresh summaries from a non-read-only session or the CLI."
                    if read_only
                    else None
                ),
                "steps": [
                    step("Scan", "Index drives", "done" if model.has_completed_scan else "current", control_href),
                    step("Analyse", "Hash & classify", "done" if model.has_analysis else "upcoming", control_href),
                    step("Find savings", "Triage duplicates", "upcoming", "/wizard"),
                    step("Review", "Record decisions", "upcoming", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        if not model.has_completed_scan:
            return {
                "state": "fresh",
                "tone": "neutral",
                "badge_tone": "cobalt",
                "status_label": "Not scanned yet",
                "summary": (
                    "No drive has been indexed yet. Start with a read-only scan to build your inventory."
                ),
                "primary_action": (
                    {"kind": "link", "label": "Start a scan", "href": "/control"}
                    if has_run
                    else None
                ),
                "secondary_actions": [],
                "cli_hint": (
                    None
                    if has_run
                    else "Run `housekeeper scan <path>` from the CLI to index a drive (this dashboard cannot start operations)."
                ),
                "steps": [
                    step("Scan", "Index drives", "current", control_href),
                    step("Analyse", "Hash & classify", "upcoming", control_href),
                    step("Find savings", "Triage duplicates", "upcoming", "/wizard"),
                    step("Review", "Record decisions", "upcoming", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        if not model.has_analysis:
            return {
                "state": "scan_only",
                "tone": "warn",
                "badge_tone": "amber",
                "status_label": "Scanned · not analysed",
                "summary": (
                    "Files are indexed, but duplicate detection and classification have not run yet. "
                    "Reclaimable space and review candidates stay empty until analysis finishes."
                ),
                "primary_action": (
                    {"kind": "link", "label": "Run analysis", "href": "/control"}
                    if has_run
                    else None
                ),
                "secondary_actions": [{"label": "Browse indexed files", "href": "/review?show_all=true"}],
                "cli_hint": (
                    None
                    if has_run
                    else "Run `housekeeper analyse all` and `housekeeper classify` from the CLI to find duplicates and review candidates."
                ),
                "steps": [
                    step("Scan", "Index drives", "done", control_href),
                    step("Analyse", "Hash & classify", "current", control_href),
                    step("Find savings", "Triage duplicates", "upcoming", "/wizard"),
                    step("Review", "Record decisions", "upcoming", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        if model.has_approved_decisions:
            return {
                "state": "review",
                "tone": "ok",
                "badge_tone": "emerald",
                "status_label": "Approvals ready for CLI",
                "summary": (
                    "You have approved items recorded in a review session. "
                    "Inspect or export your manifest, then move files via the CLI."
                ),
                "primary_action": {"kind": "link", "label": "Open manifest center", "href": "/manifests"},
                "secondary_actions": [
                    {"label": "Continue review queue", "href": "/review"},
                    {"label": "Guided duplicate review", "href": "/wizard"},
                ],
                "cli_hint": (
                    "Approving items in the dashboard only records review decisions — nothing is moved or deleted here. "
                    "Run `housekeeper export-review`, `housekeeper validate-manifest`, then `housekeeper move-to-review --dry-run` in the CLI."
                ),
                "steps": [
                    step("Scan", "Index drives", "done", control_href),
                    step("Analyse", "Hash & classify", "done", control_href),
                    step("Find savings", "Triage duplicates", "done", "/wizard"),
                    step("Review", "Record decisions", "done", "/review"),
                    step("Move via CLI", "Manifest-verified", "current", "/manifests"),
                ],
            }

        if model.duplicate_groups > 0 and not model.has_any_decisions:
            return {
                "state": "results",
                "tone": "ok",
                "badge_tone": "emerald",
                "status_label": "Savings found",
                "summary": (
                    "Verified exact duplicate groups are ready to triage. "
                    "Preview a rule in Guided duplicate review or inspect individual groups first."
                ),
                "primary_action": {"kind": "link", "label": "Guided duplicate review", "href": "/wizard"},
                "secondary_actions": [
                    {"label": "All duplicate groups", "href": "/duplicates"},
                    {"label": "Review queue", "href": "/review"},
                ],
                "cli_hint": (
                    "Applying a rule or approving an item only records review decisions; "
                    "moving files always requires exporting a manifest and running the CLI."
                ),
                "steps": [
                    step("Scan", "Index drives", "done", control_href),
                    step("Analyse", "Hash & classify", "done", control_href),
                    step("Find savings", "Triage duplicates", "current", "/wizard"),
                    step("Review", "Record decisions", "upcoming", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        if model.review_candidates > 0 or model.duplicate_groups > 0:
            secondary = [{"label": "Manifest center", "href": "/manifests"}]
            if model.duplicate_groups > 0:
                secondary.append({"label": "Guided duplicate review", "href": "/wizard"})
            return {
                "state": "review",
                "tone": "ok",
                "badge_tone": "emerald",
                "status_label": "Ready to review",
                "summary": (
                    "Review candidates are queued for decisions. Keep, protect, defer, or approve items "
                    "before exporting a manifest."
                ),
                "primary_action": {"kind": "link", "label": "Open review queue", "href": "/review"},
                "secondary_actions": secondary,
                "cli_hint": (
                    "Approving an item only saves a decision in the database — "
                    "moving approved files stays a separate manifest-verified CLI step."
                ),
                "steps": [
                    step("Scan", "Index drives", "done", control_href),
                    step("Analyse", "Hash & classify", "done", control_href),
                    step("Find savings", "Triage duplicates", "done", "/wizard"),
                    step("Review", "Record decisions", "current", "/review"),
                    step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
                ],
            }

        return {
            "state": "no_results",
            "tone": "neutral",
            "badge_tone": "cobalt",
            "status_label": "Analysed · no issues",
            "summary": (
                "Analysis completed with no exact duplicate groups or review candidates currently flagged."
            ),
            "primary_action": {"kind": "link", "label": "Explore space treemap", "href": "/treemap"},
            "secondary_actions": [
                {"label": "Browse all files", "href": "/review?show_all=true"},
                *([{"label": "Run more analysers", "href": "/control"}] if has_run else []),
            ],
            "cli_hint": None,
            "steps": [
                step("Scan", "Index drives", "done", control_href),
                step("Analyse", "Hash & classify", "done", control_href),
                step("Find savings", "Triage duplicates", "done", "/wizard"),
                step("Review", "Record decisions", "done", "/review"),
                step("Move via CLI", "Manifest-verified", "upcoming", "/manifests"),
            ],
        }

    def guard(token: str | None) -> None:
        if read_only:
            raise HTTPException(403, "dashboard is read-only")
        if token != csrf_token:
            raise HTTPException(403, "CSRF validation failed")

    def page(
        title: str,
        body: str,
        *,
        scripts: str = "",
        active_path: str = "",
        breadcrumbs: list[tuple[str, str | None]] | None = None,
    ) -> HTMLResponse:
        nav_items, nav_cta = build_navigation(active_path)
        return HTMLResponse(
            templates.get_template("base.html").render(
                title=title,
                body=Markup(body),
                scripts=Markup(scripts),
                app_css_version=(static_dir / "app.css").stat().st_mtime_ns,
                theme_switch_version=(static_dir / "theme-switch.js").stat().st_mtime_ns,
                csrf_token=csrf_token,
                nav_items=nav_items,
                nav_cta=nav_cta,
                breadcrumbs=breadcrumbs or [],
                active_path=active_path,
                read_only=read_only,
                dashboard_js_version=(static_dir / "dashboard.js").stat().st_mtime_ns,
            )
        )

    def template_page(
        title: str,
        template_name: str,
        *,
        scripts: str = "",
        active_path: str = "",
        breadcrumbs: list[tuple[str, str | None]] | None = None,
        **context,
    ) -> HTMLResponse:
        body = templates.get_template(template_name).render(**context)
        return page(
            title,
            body,
            scripts=scripts,
            active_path=active_path,
            breadcrumbs=breadcrumbs,
        )

    def template_fragment(template_name: str, **context) -> HTMLResponse:
        return HTMLResponse(templates.get_template(template_name).render(**context))

    BYTE_COLUMNS = {
        "bytes",
        "size_bytes",
        "shared_chunk_bytes",
        "source_size_bytes",
        "generated_size_bytes",
        "environment_size_bytes",
        "recursive_size_bytes",
        "reclaimable_bytes",
        "bytes_seen",
    }
    TIME_COLUMNS = {"updated_at", "completed_at", "created_at", "modified_at", "started_at"}
    COUNT_COLUMNS = {
        "id",
        "files",
        "count",
        "member_count",
        "assigned",
        "training_count",
        "files_seen",
        "success_count",
        "skip_count",
        "error_count",
        "processed_count",
        "total_estimate",
    }

    def display_cell(heading: str, value: object) -> str:
        if value is None or value == "":
            return ""
        if heading in BYTE_COLUMNS or heading.endswith("_bytes"):
            return str(filesizeformat(value))
        if heading in TIME_COLUMNS or heading.endswith("_at"):
            return str(relativetime(value))
        if heading in COUNT_COLUMNS or heading.endswith("_count"):
            return escape(thousands(value))
        return escape(str(value))

    def rows_table(
        rows,
        headings: list[str],
        empty_message: str | None = None,
    ) -> str:
        header = "".join(f"<th>{escape(h)}</th>" for h in headings)
        body = "".join(
            "<tr>"
            + "".join(
                f"<td>{display_cell(h, row[h] if h in row.keys() else None)}</td>"  # noqa: SIM118 - Row keys, not values
                for h in headings
            )
            + "</tr>"
            for row in rows
        )
        if empty_message is None:
            empty_html = (
                'No results yet — run the relevant analysis from <a href="/control">Scan &amp; analyse</a>.'
                if runner is not None
                else "No results yet — analysis has not produced matching records."
            )
        else:
            empty_html = escape(empty_message)
        empty = f'<tr><td class="empty-state" colspan="99">{empty_html}</td></tr>'
        return f'<div class="table-scroll"><table><thead><tr>{header}</tr></thead><tbody>{body or empty}</tbody></table></div>'

    # Human labels for jobs that are not actively being worked. A stopped job must read as stopped.
    STOPPED_LABELS = {
        "PENDING": "queued",
        "PAUSED": "paused",
        "CANCELLED": "cancelled",
        "INTERRUPTED": "interrupted",
        "FAILED": "failed",
        "COMPLETED": "completed",
        "COMPLETED_WITH_ERRORS": "completed with errors",
    }
    DANGER_STATES = {"FAILED", "CANCELLED", "INTERRUPTED"}

    def progress_cell(row) -> str:
        """Render progress honestly for the job's status.

        Only RUNNING/PAUSING/CANCELLING show a live rate, ETA, or animated bar. Stopped jobs
        are static text (and a static valued bar when a total is known) so abandoned work never
        looks like it is still churning.
        """
        status = row["status"]
        processed = row["processed_count"] or 0
        total = row["total_estimate"]
        danger = " class='hk-progress--danger'" if status in DANGER_STATES else ""
        if status in {"RUNNING", "PAUSING", "CANCELLING"}:
            rate = throughput(processed, seconds_since(row["started_at"]))
            stopping = " · stopping…" if status in {"PAUSING", "CANCELLING"} else ""
            if total:
                pct = min(100, int(processed * 100 / total))
                eta = eta_seconds(processed, total, rate)
                eta_html = f" · ETA {format_duration(eta)}" if eta is not None else ""
                return (
                    f"<progress value='{processed}' max='{total}'></progress> "
                    f"{pct}% {processed:,}/{total:,} · {rate:,.1f}/s{eta_html}{stopping}"
                )
            current = f" · {escape(str(row['current_item']))}" if row["current_item"] else ""
            return f"<progress></progress> {processed:,} processed · {rate:,.1f}/s{current}{stopping}"
        # Stopped: no animation, no fabricated rate — a frozen, factual snapshot.
        label = STOPPED_LABELS.get(status, status.lower())
        if total:
            pct = min(100, int(processed * 100 / total))
            return (
                f"<progress{danger} value='{processed}' max='{total}'></progress> "
                f"{label} · {pct}% {processed:,}/{total:,}"
            )
        return f"{label} · {processed:,} processed"

    RESUMABLE_STATES = {"PAUSED", "CANCELLED", "FAILED", "INTERRUPTED"}

    def job_controls(row) -> str:
        """Control buttons actually supported by the job's current status.

        Pause only while a worker is running; Cancel through PAUSING/PAUSED so a job is never
        unstoppable. CANCELLING offers nothing — the worker or reaper settles it. Resume only
        on a stopped pipeline root when a runner can act.
        """
        job_id, status = int(row["id"]), row["status"]
        # outerHTML, not the default innerHTML: the endpoint answers with a whole <tr>, which
        # innerHTML nested *inside* the row it was supposed to replace — the click then left the
        # row's own status text untouched, which is exactly what "the button does nothing" looks
        # like.
        pause = (
            f"<button hx-post='/fragments/jobs/{job_id}/control?action=pause' "
            f"hx-target='closest tr' hx-swap='outerHTML'>Pause</button> "
        )
        cancel = (
            f"<button hx-post='/fragments/jobs/{job_id}/control?action=cancel' "
            f"hx-target='closest tr' hx-swap='outerHTML'>Cancel</button>"
        )
        if status in {"PENDING", "RUNNING"}:
            return pause + cancel
        if status == "PAUSED" and _is_resumable(row):
            return _resume_button(job_id) + " " + cancel
        if status in {"PAUSING", "PAUSED"}:
            return cancel
        if _is_resumable(row):
            return _resume_button(job_id)
        return ""

    def _runner_busy() -> bool:
        return runner is not None and runner.status()["state"] == "running"

    def _is_resumable(row) -> bool:
        if runner is None or row["status"] not in RESUMABLE_STATES or row["parent_job_id"]:
            return False
        # A resume is a re-submission onto the single worker, so while an operation is running there
        # is nothing a second Resume can do but be rejected as busy. The old row stays PAUSED by
        # design, so without this its button survives the resume and every further click 409s.
        if _runner_busy():
            return False
        from .runner import RESUMABLE

        return str(row["job_type"]) in RESUMABLE

    def _resume_button(job_id: int) -> str:
        return (
            f"<button hx-post='/fragments/jobs/{job_id}/control?action=resume' "
            f"hx-target='closest tr' hx-swap='outerHTML'>Resume</button>"
        )

    def stage_label(row) -> str:
        scope = json.loads(row["scope_json"] or "{}")
        return str(scope.get("quickstart") or scope.get("gui") or "")

    def duration_cell(row, medians: dict[str, float] | None = None) -> str:
        """Elapsed or completed duration. Never guesses remaining time.

        Running jobs show elapsed plus an advisory median of completed jobs of that type when
        enough history exists.
        """
        seconds = row["duration_seconds"]
        if row["started_at"] is None or seconds is None:
            return ""
        if row["status"] not in ACTIVE_JOB_STATES:
            return escape(format_duration(int(seconds)))
        typical = (medians or {}).get(str(row["job_type"]))
        advisory = f" · typically ~{escape(format_duration(int(typical)))}" if typical else ""
        return f"{escape(format_duration(int(seconds)))} elapsed{advisory}"

    def stage_medians() -> dict[str, float]:
        """Median completed duration per job type, for the advisory note on a running job.

        Computed from the jobs table on render rather than materialized at pipeline completion —
        one row per stage; a median of it is not worth caching.
        """
        from statistics import median

        rows = reader.fetch_all(
            "SELECT job_type,CAST((julianday(completed_at)-julianday(started_at))*86400 AS INTEGER) "
            "seconds FROM jobs WHERE status='COMPLETED' AND started_at IS NOT NULL "
            "AND completed_at IS NOT NULL"
        )
        by_type: dict[str, list[int]] = {}
        for row in rows:
            by_type.setdefault(str(row["job_type"]), []).append(int(row["seconds"]))
        return {name: median(values) for name, values in by_type.items() if any(values)}

    def results_cell(row) -> str:
        """Outcome counts; only non-zero parts so a clean run is not three zero columns."""
        parts = []
        if int(row["success_count"] or 0):
            parts.append(f"{escape(thousands(row['success_count']))} ok")
        if int(row["skip_count"] or 0):
            parts.append(f"{escape(thousands(row['skip_count']))} skipped")
        if int(row["error_count"] or 0):
            parts.append(
                f"<span class='count-error'>{escape(thousands(row['error_count']))} errors</span>"
            )
        return " · ".join(parts)

    def stage_name(row) -> str:
        """A readable stage name, with its pipeline-specific label when that adds information."""
        kind = str(job_type_label(row["job_type"]))
        label = stage_label(row)
        if not label or label.casefold() == kind.casefold():
            return escape(kind)
        return f"{escape(kind)} <small class='job-scope'>{escape(label)}</small>"

    def run_progress_cell(row, stages) -> str:
        """Pipeline progress is stage progress; standalone runs keep their unit progress.

        Stage durations vary too much for a percentage over child count to mean elapsed work. A
        pipeline therefore reports the factual completed/planned stage count. Its current stage has
        its own honest item progress in the Stages view.
        """
        if not stages:
            return progress_cell(row)
        completed = sum(
            stage["status"] in {"COMPLETED", "COMPLETED_WITH_ERRORS"} for stage in stages
        )
        planned = int(row["total_estimate"] or 0)
        total = max(len(stages), planned)
        noun = "stage" if total == 1 else "stages"
        return f"{completed}/{total} {noun} complete"

    def jobs_table(
        rows,
        *,
        view: str = "runs",
        medians: dict[str, float] | None = None,
        stages_by_run: dict[int, list] | None = None,
        parents: dict[int, Any] | None = None,
        show_controls: bool | None = None,
    ) -> str:
        if view == "runs":
            headings = [
                "id",
                "job_type",
                "status",
                "current_stage",
                "progress",
                "duration",
                "results",
                "updated_at",
            ]
        else:
            headings = [
                "id",
                "parent_job_id",
                "job_type",
                "status",
                "progress",
                "duration",
                "results",
                "updated_at",
            ]
        controls_enabled = view == "runs" and not read_only if show_controls is None else show_controls
        actions_column = view == "runs" or controls_enabled
        stages_by_run = stages_by_run or {}
        parents = parents or {}
        # Readable column headers, and one "results" column in place of three near-always-zero
        # success/skip/error columns — those now collapse into a single cell showing only what is
        # non-zero (see results_cell), so a clean run reads as "1,204 ok" rather than three columns.
        heading_labels = {
            "id": "ID",
            "parent_job_id": "Run",
            "job_type": "Run" if view == "runs" else "Stage",
            "status": "Status",
            "current_stage": "Current stage",
            "progress": "Progress",
            "duration": "Duration",
            "results": "Results",
            "updated_at": "Updated",
            "controls": "",
        }
        rendered_headings = [*headings, "controls"] if actions_column else headings
        header = "".join(
            f"<th>{escape(heading_labels.get(heading, heading))}</th>"
            for heading in rendered_headings
        )
        body = ""
        for row in rows:
            job_id = int(row["id"])
            stages = stages_by_run.get(job_id, [])
            cells = ""
            for heading in headings:
                if heading == "progress":
                    progress = run_progress_cell(row, stages) if view == "runs" else progress_cell(row)
                    cells += f"<td>{progress}</td>"
                elif heading == "duration":
                    cells += f"<td>{duration_cell(row, medians)}</td>"
                elif heading == "results":
                    cells += f"<td>{results_cell(row)}</td>"
                elif heading == "current_stage":
                    current = next(
                        (
                            stage
                            for stage in stages
                            if stage["status"] in {*ACTIVE_JOB_STATES, "PAUSED"}
                        ),
                        None,
                    )
                    cells += f"<td>{stage_name(current) if current else ''}</td>"
                elif heading == "parent_job_id":
                    parent_id = int(row["parent_job_id"])
                    parent = parents.get(parent_id)
                    parent_type = (
                        f" {escape(str(job_type_label(parent['job_type'])))}" if parent else ""
                    )
                    cells += (
                        f"<td><a href='/activity?view=runs&amp;run_id={parent_id}#run-{parent_id}'>"
                        f"#{parent_id}{parent_type}</a></td>"
                    )
                elif heading == "job_type":
                    cells += (
                        f"<td title='{escape(str(row[heading]))}'>"
                        f"{stage_name(row) if view == 'stages' else escape(str(job_type_label(row[heading])))}"
                        "</td>"
                    )
                else:
                    cells += f"<td>{display_cell(heading, row[heading])}</td>"
            if actions_column:
                controls = job_controls(row) if controls_enabled else ""
                if view == "runs" and stages:
                    count = len(stages)
                    noun = "stage" if count == 1 else "stages"
                    stages_link = (
                        f"<a class='table-action' href='/activity?view=stages&amp;run_id={job_id}'>"
                        f"View {count} {noun}</a>"
                    )
                    controls = f"{controls} {stages_link}".strip()
                cells += f"<td>{controls}</td>"
            row_kind = "run" if view == "runs" else "stage"
            body += f"<tr id='{row_kind}-{job_id}'>{cells}</tr>"
        running = any(row["status"] in {"PENDING", "RUNNING", "PAUSING", "CANCELLING"} for row in rows)
        completed_count = next(
            (
                row["success_count"] or row["processed_count"] or 0
                for row in rows
                if row["status"] in {"COMPLETED", "COMPLETED_WITH_ERRORS"}
            ),
            0,
        )
        if view == "stages":
            empty_message = "No pipeline stages match these filters."
        else:
            empty_message = (
                'No runs yet — start a scan or analysis from <a href="/control">Scan &amp; analyse</a>.'
                if runner is not None
                else "No runs have been recorded yet."
            )
        empty = f'<tr><td class="empty-state" colspan="99">{empty_message}</td></tr>'
        return (
            f'<div class="jobs-status" data-running="{str(running).lower()}" '
            f'data-completed-count="{int(completed_count)}">'
            f'<div class="table-scroll"><table><thead><tr>{header}</tr></thead>'
            f"<tbody>{body or empty}</tbody></table></div></div>"
        )

    def decision_manifest_records(session_id: int) -> list[dict[str, object]]:
        rows = reader.fetch_all(
            """SELECT e.id,e.absolute_path,e.relative_path,e.size_bytes,c.classification,c.confidence,c.reason_codes_json,c.explanation,s.full_hash,s.hash_algorithm,d.decision,d.stale
               FROM review_decisions d JOIN current_entries e ON d.target_type='ENTRY' AND d.target_id=e.id
               LEFT JOIN current_classifications c ON c.entry_id=e.id LEFT JOIN file_signatures s ON s.entry_id=e.id
               WHERE d.review_session_id=? AND d.current=1 ORDER BY e.relative_path""",
            (session_id,),
        )
        return [
            {
                "approved": row["decision"] == "APPROVE_FOR_REVIEW" and not row["stale"],
                "entry_id": row["id"],
                "source_path": row["absolute_path"],
                "relative_path": row["relative_path"],
                "size_bytes": row["size_bytes"],
                "expected_hash": row["full_hash"] or "",
                "expected_hash_algorithm": row["hash_algorithm"] or LEGACY_HASH_ALGORITHM,
                "classification": row["classification"] or "UNKNOWN",
                "confidence": row["confidence"] or 0,
                "reason_codes": json.loads(row["reason_codes_json"] or "[]"),
                "explanation": row["explanation"] or "",
                "canonical_surviving_path": "",
                "reviewer_notes": "",
                "decision": row["decision"],
                "stale": bool(row["stale"]),
                "review_session_id": session_id,
            }
            for row in rows
        ]

    def review_rows(
        limit: int,
        after_id: int,
        classification: str | None,
        extension: str | None = None,
        minimum_size: int | None = None,
        maximum_size: int | None = None,
        stale: bool | None = None,
    ):
        params: list[object] = [after_id]
        where = "e.id>?"
        if classification:
            where += " AND c.classification=?"
            params.append(classification)
        if extension:
            where += " AND e.suffix=?"
            params.append(extension.lower())
        if minimum_size is not None:
            where += " AND e.size_bytes>=?"
            params.append(minimum_size)
        if maximum_size is not None:
            where += " AND e.size_bytes<=?"
            params.append(maximum_size)
        if stale is not None:
            where += " AND EXISTS(SELECT 1 FROM review_decisions d WHERE d.target_type='ENTRY' AND d.target_id=e.id AND d.current=1 AND d.stale=?)"
            params.append(int(stale))
        params.append(limit)
        return reader.fetch_all(
            f"SELECT e.id,e.name,e.relative_path,e.size_bytes,e.modified_at,c.classification,c.confidence FROM current_entries e LEFT JOIN classifications c ON c.entry_id=e.id WHERE {where} ORDER BY e.id LIMIT ?",
            tuple(params),
        )

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            # StaticFiles supplies ETags; require browsers to revalidate them so
            # dashboard CSS and JavaScript cannot get out of sync after an update.
            response.headers["Cache-Control"] = "no-cache"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/", response_class=HTMLResponse)
    def overview():
        model = service.overview()
        journey = build_overview_journey(model)
        if runner is not None and config is not None and not _runner_busy():
            from ..status import workspace_status

            action = workspace_status(config)["action"]
            destinations = {
                "resolve_transfer": ("Inspect transfer records", "/manifests"),
                "resume_interrupted_work": ("Inspect interrupted work", "/activity"),
                "refresh_stale_approvals": ("Review changes", "/review"),
                "review_basket": ("Review selections", "/review"),
            }
            if action["code"] in destinations:
                label, href = destinations[action["code"]]
                journey["summary"] = action["message"]
                journey["primary_action"] = {"kind": "link", "label": label, "href": href}
        return template_page(
            "Overview",
            "overview.html",
            model=model,
            journey=journey,
            can_refresh=not read_only,
            has_run_page=runner is not None,
            active_path="",
        )

    @app.post("/refresh", response_class=HTMLResponse)
    def refresh_overview(x_csrf_token: str | None = Header(default=None)):
        # Recompute the materialized summaries on demand (the only path that runs the full-table
        # aggregates during a session). Non-read-only and CSRF-guarded via `guard`.
        guard(x_csrf_token)
        # Both branches below render the page regardless, because the summaries on screen are only
        # stale, never wrong. Raising here returned a 500, and htmx does not swap on one, so the
        # button appeared to do nothing at all.
        if not _runner_busy():
            try:
                database.refresh_materialized_summaries()
            except sqlite3.OperationalError:
                # The write lock is held by something other than our own runner (a CLI run against
                # the same workspace). Recomputing is optional work; the drive has not changed.
                pass
            service.invalidate_overview()
        model = service.overview()
        body = templates.get_template("overview.html").render(
            model=model,
            journey=build_overview_journey(model),
            can_refresh=True,
            has_run_page=runner is not None,
        )
        return HTMLResponse(body)

    @app.get("/review", response_class=HTMLResponse)
    def review(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        after_id: int = Query(0, ge=0),
        classification: str | None = None,
        extension: str | None = None,
        minimum_size: int | None = Query(None, ge=0),
        maximum_size: int | None = Query(None, ge=0),
        stale: bool | None = None,
        source_root_id: int | None = Query(None, ge=1),
        decision: str | None = None,
        reason_code: str | None = None,
        duplicate_only: bool = False,
        project_only: bool = False,
        protected: bool | None = None,
        top_level_directory: str | None = None,
        modified_after: float | None = None,
        modified_before: float | None = None,
        show_all: bool = False,
    ):
        # Actionable-by-default: an unfiltered visit lands on the items that still need a decision —
        # review candidates with none recorded — not the whole drive. An explicit classification,
        # decision, protected or stale filter means the user asked for a specific slice, so honour
        # it; `show_all=true` opts out of the default entirely.
        narrowed = any(v is not None for v in (classification, decision, protected, stale))
        actionable = not show_all and not narrowed
        filters = ReviewFilter(
            classification=classification,
            suffix=extension,
            minimum_size=minimum_size,
            maximum_size=maximum_size,
            stale=stale,
            source_root_id=source_root_id,
            decision=decision,
            reason_code=reason_code,
            duplicate_only=duplicate_only,
            project_only=project_only,
            protected=protected,
            top_level_directory=top_level_directory,
            minimum_age_timestamp=modified_after,
            maximum_age_timestamp=modified_before,
            actionable=actionable,
        )
        rows = service.review_rows(filters, limit, after_id)
        filter_values: dict[str, object] = {
            "classification": classification,
            "extension": extension,
            "minimum_size": minimum_size,
            "maximum_size": maximum_size,
            "stale": stale,
            "source_root_id": source_root_id,
            "decision": decision,
            "reason_code": reason_code,
            "duplicate_only": duplicate_only or None,
            "project_only": project_only or None,
            "protected": protected,
            "top_level_directory": top_level_directory,
            "modified_after": modified_after,
            "modified_before": modified_before,
        }
        active_params = {
            key: value for key, value in filter_values.items() if value is not None and value != ""
        }
        # Toggle between the actionable default and the whole inventory, preserving any other filters.
        show_all_url = "/review?" + urlencode({**active_params, "show_all": "true"})
        actionable_url = "/review" + (f"?{urlencode(active_params)}" if active_params else "")
        chip_labels = {
            "classification": "Classification",
            "extension": "Extension",
            "minimum_size": "Minimum size",
            "maximum_size": "Maximum size",
            "stale": "Stale",
            "source_root_id": "Source",
            "decision": "Decision",
            "reason_code": "Reason",
            "duplicate_only": "Duplicates only",
            "project_only": "Projects only",
            "protected": "Protected",
            "top_level_directory": "Top-level directory",
            "modified_after": "Modified after",
            "modified_before": "Modified before",
        }
        chips = []
        for key, value in active_params.items():
            remaining = {name: item for name, item in active_params.items() if name != key}
            chips.append(
                {
                    "label": chip_labels[key],
                    "value": value,
                    "remove_url": "/review" + (f"?{urlencode(remaining)}" if remaining else ""),
                }
            )
        next_id = rows[-1].entry_id if rows else None
        next_params = {"limit": limit, **active_params, "after_id": next_id}
        if show_all:  # keep "all files" sticky across pages; the default needs no marker
            next_params["show_all"] = "true"
        classifications = [
            str(row["classification"])
            for row in reader.fetch_all(
                "SELECT DISTINCT classification FROM current_classifications WHERE classification IS NOT NULL ORDER BY classification"
            )
        ]
        top_level_directories = [
            str(row["top_level"])
            for row in reader.fetch_all(
                "SELECT DISTINCT CASE WHEN instr(relative_path,'/')=0 THEN relative_path ELSE substr(relative_path,1,instr(relative_path,'/')-1) END top_level FROM current_entries WHERE entry_type='file' ORDER BY top_level LIMIT 500"
            )
        ]
        return template_page(
            "Review queue",
            "review.html",
            rows=rows,
            next_id=next_id,
            next_url=f"/review?{urlencode(next_params)}" if next_id else "",
            filters=filter_values,
            actionable=actionable,
            narrowed=narrowed,
            show_all_url=show_all_url,
            actionable_url=actionable_url,
            # Cheap existence probe (LIMIT 1) so an empty queue can tell "nothing scanned" apart
            # from "nothing needs review" apart from "these filters match nothing".
            any_entries=bool(reader.fetch_one("SELECT 1 FROM current_entries LIMIT 1")),
            has_active_filters=bool(chips),
            chips=chips,
            classifications=classifications,
            top_level_directories=top_level_directories,
            available_image_groups={
                row.image_group_id
                for row in rows
                if row.image_group_id is not None
                and _contact_sheet_file(row.image_group_id) is not None
            },
            has_run_page=runner is not None,
            read_only=read_only,
            active_path="review",
        )

    @app.get("/fragments/review", response_class=HTMLResponse)
    def review_fragment(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        after_id: int = Query(0, ge=0),
        classification: str | None = None,
        extension: str | None = None,
        minimum_size: int | None = Query(None, ge=0),
        maximum_size: int | None = Query(None, ge=0),
        stale: bool | None = None,
    ):
        return HTMLResponse(
            rows_table(
                review_rows(
                    limit, after_id, classification, extension, minimum_size, maximum_size, stale
                ),
                ["id", "name", "relative_path", "classification", "confidence", "size_bytes"],
            )
        )

    def open_review_sessions() -> list[dict]:
        """Sessions a decision can still be recorded against — newest first. Shared by the wizard
        and the entry drawer so both offer the same pickable set instead of a raw id field."""
        return [
            dict(row)
            for row in reader.fetch_all(
                "SELECT id,name,status FROM review_sessions WHERE status NOT IN "
                "('LOCKED','EXPORTED','ARCHIVED') ORDER BY updated_at DESC LIMIT 50"
            )
        ]

    @app.get("/fragments/entry/{entry_id}", response_class=HTMLResponse)
    def entry_detail_fragment(entry_id: Annotated[int, ApiPath(ge=1)]):
        entry = reader.fetch_one(
            """SELECT e.id,e.name,e.relative_path,e.size_bytes,s.full_hash,s.hash_status,c.classification
               FROM filesystem_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id
               LEFT JOIN classifications c ON c.entry_id=e.id WHERE e.id=?""",
            (entry_id,),
        )
        if not entry:
            raise HTTPException(404, "entry not found")
        artifacts = reader.fetch_all(
            """SELECT a.analyser_name,a.status,a.completed_at FROM entry_content_links l
               JOIN analysis_artifacts a ON a.content_object_id=l.content_object_id
               WHERE l.entry_id=? ORDER BY a.completed_at DESC""",
            (entry_id,),
        )
        return HTMLResponse(
            templates.get_template("fragments/entry_detail.html").render(
                entry=dict(entry),
                artifacts=[dict(artifact) for artifact in artifacts],
                has_run_page=runner is not None,
                sessions=open_review_sessions(),
                read_only=read_only,
            )
        )

    @app.post("/fragments/review/decision", response_class=HTMLResponse)
    def entry_decision_fragment(
        entry_id: Annotated[int, Form(ge=1)],
        session_id: Annotated[int, Form(ge=1)],
        decision: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        allowed = {
            "APPROVE_FOR_REVIEW",
            "REJECT_RECOMMENDATION",
            "DEFER",
            "MARK_KEEP",
            "MARK_PROTECTED",
            "NEEDS_MORE_ANALYSIS",
        }
        if decision not in allowed:
            raise HTTPException(422, "invalid decision")
        record_decision(
            database, session_id, "ENTRY", entry_id, decision, user_note=note, source="dashboard"
        )
        return HTMLResponse("<p>Decision recorded.</p>")

    def explorer(
        path: str,
        title: str,
        query: str,
        headings: list[str],
        limit: int,
        *,
        intro: str | None = None,
        breadcrumbs: list[tuple[str, str | None]] | None = None,
    ) -> HTMLResponse:
        rows = reader.fetch_all(query, (limit,))
        intro_html = intro if intro is not None else "<p>Bounded explorer; results are read-only.</p>"
        return page(
            title,
            f"{intro_html}{rows_table(rows, headings)}",
            active_path=path,
            breadcrumbs=breadcrumbs,
        )

    def linked_rows_table(rows, headings: list[str], id_key: str, href_prefix: str) -> str:
        """A rows_table with a trailing detail-link column.

        The href is built exclusively from ``int(row[id_key])`` so no row value can inject markup.
        """
        header = "".join(f"<th>{escape(h)}</th>" for h in [*headings, "detail"])
        body = ""
        for row in rows:
            cells = "".join(
                f"<td>{display_cell(h, row[h] if h in row.keys() else None)}</td>"  # noqa: SIM118 - Row keys, not values
                for h in headings
            )
            body += f"<tr>{cells}<td><a href='{href_prefix}/{int(row[id_key])}'>open</a></td></tr>"
        empty_message = (
            'No results yet — run the relevant analysis from <a href="/control">Scan &amp; analyse</a>.'
            if runner is not None
            else "No results yet — analysis has not produced matching records."
        )
        empty = f'<tr><td class="empty-state" colspan="99">{empty_message}</td></tr>'
        return f'<div class="table-scroll"><table><thead><tr>{header}</tr></thead><tbody>{body or empty}</tbody></table></div>'

    def directory_card(entry_id: int) -> dict | None:
        entry = reader.fetch_one(
            "SELECT id,name,relative_path,source_root_id FROM filesystem_entries WHERE id=? AND entry_type='directory'",
            (entry_id,),
        )
        if not entry:
            return None
        summary = reader.fetch_one(
            "SELECT recursive_file_count,recursive_directory_count,recursive_size_bytes,"
            "unique_full_hash_count,duplicate_file_count,earliest_modified_at,latest_modified_at "
            "FROM directory_summaries WHERE entry_id=?",
            (entry_id,),
        )
        return {**dict(entry), **(dict(summary) if summary else {})}

    @app.get("/wizard", response_class=HTMLResponse)
    def wizard_page(
        session_id: int | None = Query(None, ge=1), run_id: int | None = Query(None, ge=1)
    ):
        """Rule-based bulk duplicate review. Records decisions; never moves or deletes anything.

        ``run_id`` binds the review to one source's latest completed run; without it the legacy
        whole-inventory review is offered.
        """
        from ..review.wizard import RULES

        return template_page(
            "Guided duplicate review",
            "wizard.html",
            active_path="wizard",
            rules=RULES,
            selected_session=session_id,
            selected_run=run_id,
            sources=[
                dict(row)
                for row in reader.fetch_all(
                    "SELECT latest_complete_scan_run_id run_id,display_name name FROM source_roots "
                    "WHERE latest_complete_scan_run_id IS NOT NULL ORDER BY display_name"
                )
            ],
            read_only=read_only,
            sessions=open_review_sessions(),
        )

    @app.get("/fragments/wizard/preview", response_class=HTMLResponse)
    def wizard_preview_fragment(
        session_id: int = Query(..., ge=1),
        rule: str = Query(...),
        path_prefix: str = Query("", max_length=1024),
        after_id: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=MAX_GROUPS_PER_REQUEST),
        run_id: str = Query(""),  # the "All sources" option submits an empty string
    ):
        from ..review.wizard import preview

        if run_id and not run_id.isdecimal():
            raise HTTPException(422, "invalid run_id")
        try:
            plan = preview(
                reader, rule, path_prefix, after_id, limit, session_id, int(run_id) if run_id else None
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return template_fragment(
            "fragments/wizard_preview.html", plan=plan, applied=None, refused=None
        )

    @app.post("/fragments/wizard/apply", response_class=HTMLResponse)
    def wizard_apply_fragment(
        session_id: Annotated[int, Form()],
        rule: Annotated[str, Form()],
        fingerprint: Annotated[str, Form()],
        path_prefix: Annotated[str, Form()] = "",
        after_id: Annotated[int, Form()] = 0,
        limit: Annotated[int, Form()] = 50,
        run_id: Annotated[int | None, Form()] = None,
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        from ..review.wizard import apply_rule, preview

        try:
            applied = apply_rule(
                database,
                session_id,
                rule,
                path_prefix,
                after_id,
                limit,
                expected_fingerprint=fingerprint,
                run_id=run_id,
            )
            plan = preview(reader, rule, path_prefix, after_id, limit, session_id, run_id)
        except ValueError as exc:
            # A changed preview is the expected case here, not a server fault: re-render the current
            # plan with the reason, so the user reads the new one instead of a bare error.
            try:
                plan = preview(reader, rule, path_prefix, after_id, limit, session_id, run_id)
            except ValueError as inner:  # the run itself is no longer current
                raise HTTPException(422, str(inner)) from inner
            return template_fragment(
                "fragments/wizard_preview.html", plan=plan, applied=None, refused=str(exc)
            )
        return template_fragment("fragments/wizard_preview.html", plan=plan, applied=applied)

    @app.get("/folder-review", response_class=HTMLResponse)
    def folder_review(run_id: int | None = None, keep_folder: str = "", extra_folder: str = ""):
        from ..review.folders import folder_preview

        plan = error = None
        if run_id is not None:
            try:
                plan = folder_preview(reader, run_id, keep_folder, extra_folder)
            except ValueError as exc:
                error = str(exc)
        return template_page(
            "Compare duplicate folders", "folder_review.html", plan=plan, error=error,
            runs=reader.fetch_all("SELECT latest_complete_scan_run_id id, display_name name "
                                  "FROM source_roots WHERE latest_complete_scan_run_id IS NOT NULL"),
            sessions=open_review_sessions(), read_only=read_only, selected=run_id,
            keep_folder=keep_folder, extra_folder=extra_folder,
        )

    @app.post("/folder-review/apply", response_class=HTMLResponse)
    def folder_apply(session_id: Annotated[int, Form()], run_id: Annotated[int, Form()],
                     keep_folder: Annotated[str, Form()], extra_folder: Annotated[str, Form()],
                     fingerprint: Annotated[str, Form()],
                     x_csrf_token: str | None = Header(default=None)):
        guard(x_csrf_token)
        from ..review.folders import apply_folder

        try:
            outcome = apply_folder(database, session_id, run_id, keep_folder, extra_folder, fingerprint)
        except ValueError as exc:
            return HTMLResponse(f"<p>{escape(str(exc))}</p>")
        return HTMLResponse(f"<p>Added {outcome['approved']} files. Skipped {len(outcome['skipped'])}. "
                            f'<a href="/basket?session_id={session_id}">Check basket</a></p>')

    @app.get("/drives", response_class=HTMLResponse)
    def drives_page():
        from ..drives import drive_library

        return template_page("My drives", "drives.html", drives=drive_library(reader),
                             read_only=read_only, active_path="drives")

    @app.post("/drives/{source_id}/check", response_class=HTMLResponse)
    def check_drive(source_id: int, x_csrf_token: str | None = Header(default=None)):
        guard(x_csrf_token)
        from ..drives import check_saved_source

        source = reader.fetch_one("SELECT last_mount_path FROM source_roots WHERE id=?", (source_id,))
        if not source:
            raise HTTPException(404, "Unknown source")
        try:
            status = check_saved_source(reader, Path(source["last_mount_path"]))
        except OSError:
            return HTMLResponse("Disconnected or inaccessible. Reconnect the drive and check again.")
        except ValueError as exc:
            return HTMLResponse(escape(str(exc)))
        if status != "matched":
            return HTMLResponse("Identity uncertain. Check the mount path before rescanning.")
        return HTMLResponse("The connected folder matches the saved identity. File contents were not rechecked.")

    @app.post("/drives/{source_id}/rename", response_class=HTMLResponse)
    def rename_drive(source_id: int, name: Annotated[str, Form(max_length=128)],
                     x_csrf_token: str | None = Header(default=None)):
        guard(x_csrf_token)
        from ..drives import rename_source

        try:
            rename_source(database, source_id, name)
        except KeyError as exc:
            raise HTTPException(404, "Unknown source") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return HTMLResponse("", headers={"HX-Redirect": "/drives"})

    @app.get("/basket", response_class=HTMLResponse)
    def basket_page(session_id: int | None = Query(None, ge=1), offset: int = Query(0, ge=0)):
        from ..review.basket import basket_preview

        try:
            basket = basket_preview(reader, session_id, offset=offset)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return template_page("Review basket", "basket.html", basket=basket,
                             read_only=read_only, active_path="basket")

    @app.post("/basket/create", response_class=HTMLResponse)
    def new_basket(name: Annotated[str, Form(max_length=128)],
                   run_id: Annotated[int | None, Form(gt=0)] = None,
                   x_csrf_token: str | None = Header(default=None)):
        guard(x_csrf_token)
        from ..review.decisions import create_session

        if not name.strip():
            raise HTTPException(422, "Choose a basket name")
        if run_id is not None and not reader.fetch_one(
            "SELECT 1 FROM source_roots WHERE latest_complete_scan_run_id=?", (run_id,)
        ):
            raise HTTPException(409, "This scan is out of date. Open the latest scan.")
        try:
            session_id = create_session(database, name.strip(), base_scan_run_id=run_id)
        except sqlite3.IntegrityError as exc:
            database.connect().rollback()
            raise HTTPException(409, "Choose a different basket name") from exc
        suffix = f"&run_id={run_id}" if run_id is not None else ""
        return HTMLResponse("", headers={"HX-Redirect": f"/wizard?session_id={session_id}{suffix}"})

    @app.post("/basket/{session_id}/remove", response_class=HTMLResponse)
    def basket_remove(session_id: int, entry_id: Annotated[int, Form(gt=0)],
                      x_csrf_token: str | None = Header(default=None)):
        guard(x_csrf_token)
        from ..review.basket import remove_selection

        try:
            remove_selection(database, session_id, entry_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return HTMLResponse("", headers={"HX-Redirect": f"/basket?session_id={session_id}"})

    @app.get("/history", response_class=HTMLResponse)
    def history_page():
        from ..history import history

        return template_page("History", "history.html", history=history(database),
                             read_only=read_only, active_path="history")

    @app.get("/coverage", response_class=HTMLResponse)
    def coverage_page(limit: int = Query(20, ge=1, le=maximum_page_size),
                      source: int | None = Query(None, ge=1),
                      against: Annotated[list[int] | None, Query(max_length=100)] = None):
        """Read-only: is this drive's content present elsewhere? Never "safe to delete"."""
        from ..coverage import coverage as coverage_of
        from ..coverage import source_roots

        sources = source_roots(reader)
        valid = {item["id"] for item in sources}
        if source is not None and source not in valid:
            raise HTTPException(422, "Choose a source with a completed scan")
        if against and (source is None or source in against or set(against) - valid):
            raise HTTPException(422, "Choose other indexed sources to compare against")
        return template_page(
            "Cross-drive coverage",
            "coverage.html",
            active_path="coverage",
            sources=[
                {**item, **coverage_of(reader, item["id"], against=against, limit=limit)}
                for item in sources if source is None or item["id"] == source
            ],
            choices=sources,
            selected_source=source,
            against=against or [],
            comparable=len(sources) > 1,
        )

    _DUPLICATE_SORTS: dict[str, tuple[str, str]] = {
        "reclaimable": (
            "reclaimable_bytes DESC,full_hash ASC,id ASC",
            ("(reclaimable_bytes<? OR (reclaimable_bytes=? AND "
            "(full_hash>? OR (full_hash=? AND id>?))))"),
        ),
        "members": (
            "member_count DESC,id ASC",
            "(member_count<? OR (member_count=? AND id>?))",
        ),
        "size": (
            "size_bytes DESC,id ASC",
            "(size_bytes<? OR (size_bytes=? AND id>?))",
        ),
    }

    def _encode_duplicate_cursor(sort: str, validity: str, row: dict[str, Any]) -> str:
        if sort == "reclaimable":
            key: list[int | str] = [
                int(row["reclaimable_bytes"]),
                str(row["full_hash"]),
                int(row["id"]),
            ]
        elif sort == "members":
            key = [int(row["member_count"]), int(row["id"])]
        else:
            key = [int(row["size_bytes"]), int(row["id"])]
        raw = json.dumps(
            {"v": 1, "sort": sort, "validity": validity, "key": key},
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def _is_strict_int(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    def _decode_duplicate_cursor(
        token: str, expected_sort: str, current_validity: str
    ) -> tuple[tuple[Any, ...] | None, int | None, str | None]:
        invalid_msg = (
            "This page link is invalid or malformed. Return to the first page to continue."
        )
        if not token or len(token) > 2048:
            return None, 400, invalid_msg
        try:
            padded = token + "=" * (-len(token) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
            if base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != token:
                raise ValueError("non-canonical cursor")
            payload = json.loads(decoded.decode("utf-8"))
        except (ValueError, UnicodeError, binascii.Error):
            return None, 400, invalid_msg
        if (
            not isinstance(payload, dict)
            or set(payload.keys()) != {"v", "sort", "validity", "key"}
            or not _is_strict_int(payload["v"])
            or payload["v"] != 1
        ):
            return None, 400, invalid_msg
        cursor_sort = payload["sort"]
        cursor_validity = payload["validity"]
        raw_key = payload["key"]
        if (
            not isinstance(cursor_sort, str)
            or cursor_sort not in _DUPLICATE_SORTS
            or not isinstance(cursor_validity, str)
            or not isinstance(raw_key, list)
        ):
            return None, 400, invalid_msg
        if cursor_sort != expected_sort:
            return (
                None,
                400,
                ("This page link was created for a different sort order. "
                "Return to the first page to browse with the current sort."),
            )
        if expected_sort == "reclaimable":
            if (
                len(raw_key) != 3
                or not _is_strict_int(raw_key[0])
                or raw_key[0] < 0
                or not isinstance(raw_key[1], str)
                or len(raw_key[1]) > 256
                or not _is_strict_int(raw_key[2])
                or raw_key[2] < 1
            ):
                return None, 400, invalid_msg
            after_key: tuple[Any, ...] = (int(raw_key[0]), str(raw_key[1]), int(raw_key[2]))
        else:
            if (
                len(raw_key) != 2
                or not _is_strict_int(raw_key[0])
                or raw_key[0] < 0
                or not _is_strict_int(raw_key[1])
                or raw_key[1] < 1
            ):
                return None, 400, invalid_msg
            after_key = (int(raw_key[0]), int(raw_key[1]))
        if cursor_validity != current_validity:
            return (
                None,
                409,
                ("This page link is out of date because duplicate groups or scans have changed. "
                "Return to the first page to view the current results."),
            )
        return after_key, None, None

    @app.get("/duplicates", response_class=HTMLResponse)
    def duplicates(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        sort: str = Query("reclaimable"),
        cursor: str | None = Query(default=None),
    ):
        if sort not in _DUPLICATE_SORTS:
            raise HTTPException(422, "invalid duplicate sort")
        from ..reports import duplicate_ranking as ranking

        ranking_state = ranking.current_state(reader) if sort == "reclaimable" else None
        current_validity = (
            str(ranking_state["validity_key"])
            if ranking_state is not None
            else ranking.validity_key(reader)
        )
        first_url = f"/duplicates?{urlencode({'sort': sort, 'limit': limit})}"

        after_key: tuple[Any, ...] | None = None
        if cursor is not None:
            after_key, error_status, error_message = _decode_duplicate_cursor(
                cursor, sort, current_validity
            )
            if error_status is not None:
                response = template_page(
                    "Duplicate explorer",
                    "duplicates.html",
                    groups=[],
                    sort=sort,
                    limit=limit,
                    default_limit=page_size,
                    has_run_page=runner is not None,
                    active_path="duplicates",
                    is_paged=True,
                    first_url=first_url,
                    next_url="",
                    cursor_error=error_message,
                )
                response.status_code = error_status
                return response

        groups: list[dict[str, Any]] = []
        has_next = False
        if ranking_state is not None:
            ranking_after: tuple[int, str, int] | None = (
                (int(after_key[0]), str(after_key[1]), int(after_key[2]))
                if after_key is not None
                else None
            )
            ranked_rows = ranking.page(
                reader, ranking_state, limit=limit + 1, after=ranking_after
            )
            has_next = len(ranked_rows) > limit
            page_rows = ranked_rows[:limit]
            meta_by_id: dict[int, dict[str, Any]] = {}
            if page_rows:
                group_ids = [int(row["id"]) for row in page_rows]
                meta_rows = reader.fetch_all(
                    """SELECT g.id,
                              COALESCE(
                                MAX(CASE WHEN m.entry_id=g.canonical_entry_id THEN m.entry_id END),
                                MIN(m.entry_id)
                              ) canonical_entry_id,
                              (SELECT rg.id FROM current_exact_duplicate_members dm
                               JOIN entry_content_links ecl ON ecl.entry_id=dm.entry_id
                               JOIN current_relationship_group_members rgm
                                 ON rgm.content_object_id=ecl.content_object_id
                               JOIN current_relationship_groups rg
                                 ON rg.id=rgm.group_id AND rg.group_type='IMAGE_SIMILARITY'
                               WHERE dm.group_id=g.id ORDER BY rg.id LIMIT 1) image_group_id
                       FROM exact_duplicate_groups g
                       JOIN current_exact_duplicate_members m ON m.group_id=g.id
                       WHERE g.id IN (SELECT value FROM json_each(?))
                       GROUP BY g.id""",
                    (json.dumps(group_ids),),
                )
                meta_by_id = {int(row["id"]): dict(row) for row in meta_rows}
            for row in page_rows:
                gid = int(row["id"])
                meta = meta_by_id.get(gid, {})
                image_group_id = meta.get("image_group_id")
                groups.append(
                    {
                        "id": gid,
                        "full_hash": row["full_hash"],
                        "member_count": int(row["member_count"]),
                        "size_bytes": int(row["size_bytes"]),
                        "distinct_inode_count": int(row["physical"]),
                        "reclaimable_bytes": int(row["redundant_bytes"]),
                        "canonical_entry_id": meta.get("canonical_entry_id"),
                        "image_group_id": image_group_id,
                        "has_contact_sheet": bool(
                            image_group_id and _contact_sheet_file(int(image_group_id)) is not None
                        ),
                    }
                )
        else:
            order_sql, after_sql = _DUPLICATE_SORTS[sort]
            where_sql = "1"
            params: list[Any] = []
            if after_key is not None:
                where_sql = after_sql
                if sort == "reclaimable":
                    params.extend(
                        [after_key[0], after_key[0], after_key[1], after_key[1], after_key[2]]
                    )
                else:
                    params.extend([after_key[0], after_key[0], after_key[1]])
            params.append(limit + 1)
            rows = reader.fetch_all(
                f"""WITH ranked AS (
                        SELECT g.id,g.full_hash,g.member_count,g.size_bytes,g.distinct_inode_count,
                               g.size_bytes*(g.distinct_inode_count-1) reclaimable_bytes,
                               g.canonical_entry_id
                        FROM current_exact_duplicate_groups g
                    ),
                    paged AS (
                        SELECT id,full_hash,member_count,size_bytes,distinct_inode_count,
                               reclaimable_bytes,canonical_entry_id
                        FROM ranked
                        WHERE {where_sql}
                        ORDER BY {order_sql}
                        LIMIT ?
                    )
                    SELECT p.id,p.full_hash,p.member_count,p.size_bytes,p.distinct_inode_count,
                           p.reclaimable_bytes,p.canonical_entry_id,
                           (SELECT rg.id FROM current_exact_duplicate_members dm
                            JOIN entry_content_links ecl ON ecl.entry_id=dm.entry_id
                            JOIN current_relationship_group_members rgm
                              ON rgm.content_object_id=ecl.content_object_id
                            JOIN current_relationship_groups rg
                              ON rg.id=rgm.group_id AND rg.group_type='IMAGE_SIMILARITY'
                            WHERE dm.group_id=p.id ORDER BY rg.id LIMIT 1) image_group_id
                    FROM paged p
                    ORDER BY {order_sql}""",
                tuple(params),
            )
            has_next = len(rows) > limit
            for row in rows[:limit]:
                group = dict(row)
                image_group_id = group.get("image_group_id")
                group["has_contact_sheet"] = bool(
                    image_group_id and _contact_sheet_file(int(image_group_id)) is not None
                )
                groups.append(group)

        next_url = ""
        if has_next and groups:
            next_cursor = _encode_duplicate_cursor(sort, current_validity, groups[-1])
            next_url = (
                f"/duplicates?{urlencode({'sort': sort, 'limit': limit, 'cursor': next_cursor})}"
            )

        return template_page(
            "Duplicate explorer",
            "duplicates.html",
            groups=groups,
            sort=sort,
            limit=limit,
            default_limit=page_size,
            has_run_page=runner is not None,
            active_path="duplicates",
            is_paged=cursor is not None,
            first_url=first_url,
            next_url=next_url,
            cursor_error=None,
        )

    @app.get("/fragments/duplicates/{group_id}", response_class=HTMLResponse)
    def duplicate_detail_fragment(group_id: Annotated[int, ApiPath(ge=1)]):
        group = reader.fetch_one(
            "SELECT * FROM current_exact_duplicate_groups WHERE id=?", (group_id,)
        )
        if not group:
            raise HTTPException(404, "duplicate group not found")
        members = reader.fetch_all(
            """SELECT e.relative_path,e.modified_at,
                      CASE WHEN m.entry_id=g.canonical_entry_id THEN 1 ELSE 0 END is_canonical,
                      m.readable
               FROM current_exact_duplicate_members m
               JOIN current_exact_duplicate_groups g ON g.id=m.group_id
               JOIN current_entries e ON e.id=m.entry_id
               WHERE m.group_id=? ORDER BY is_canonical DESC,e.relative_path""",
            (group_id,),
        )
        return HTMLResponse(
            templates.get_template("fragments/duplicate_detail.html").render(
                group=dict(group), members=[dict(member) for member in members]
            )
        )

    @app.get("/advanced-duplicates", response_class=HTMLResponse)
    def advanced_duplicates(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "advanced-duplicates",
            "Advanced duplicate explorer (tiered relationships)",
            "SELECT relationship_type,evidence_tier,source_id,target_id,round(confidence,3) confidence,explanation FROM current_content_relationships WHERE status='ACTIVE' ORDER BY evidence_tier,id LIMIT ?",
            ["relationship_type", "evidence_tier", "source_id", "target_id", "confidence", "explanation"],
            limit,
            breadcrumbs=[
                ("Overview", "/"),
                ("Find savings", "/wizard"),
                ("Advanced duplicates", None),
            ],
        )

    @app.get("/chunk-overlap", response_class=HTMLResponse)
    def chunk_overlap(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "chunk-overlap",
            "Partial-content overlap explorer",
            "SELECT content_object_a_id,content_object_b_id,shared_chunk_bytes,round(overlap_a_in_b,3) overlap_a_in_b,round(overlap_b_in_a,3) overlap_b_in_a,round(weighted_jaccard,3) weighted_jaccard FROM current_content_overlap_results ORDER BY shared_chunk_bytes DESC LIMIT ?",
            ["content_object_a_id", "content_object_b_id", "shared_chunk_bytes", "overlap_a_in_b", "overlap_b_in_a", "weighted_jaccard"],
            limit,
            breadcrumbs=[
                ("Overview", "/"),
                ("Find savings", "/wizard"),
                ("Chunk overlap", None),
            ],
        )

    @app.get("/derivations", response_class=HTMLResponse)
    def derivations(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        rows = reader.fetch_all(
            "SELECT relationship_type,evidence_tier,source_id,target_id,round(confidence,3) confidence,explanation"
            " FROM current_content_relationships WHERE status='ACTIVE' AND relationship_type LIKE 'LIKELY_%' ORDER BY id LIMIT ?",
            (limit,),
        )
        table = linked_rows_table(
            rows,
            ["relationship_type", "evidence_tier", "source_id", "target_id", "confidence", "explanation"],
            "source_id",
            "/derivations",
        )
        return page(
            "Derivation-family explorer",
            "<p>Bounded explorer; results are read-only. "
            "Open a source object for its derivation timeline.</p>" + table,
            active_path="derivations",
        )

    def _representative_entry(content_object_id: int) -> dict | None:
        row = reader.fetch_one(
            "SELECT e.name,e.relative_path,e.modified_at FROM entry_content_links l "
            "JOIN current_entries e ON e.id=l.entry_id WHERE l.content_object_id=? ORDER BY e.id LIMIT 1",
            (content_object_id,),
        )
        return dict(row) if row else None

    @app.get("/derivations/{content_object_id}", response_class=HTMLResponse)
    def derivation_timeline(content_object_id: Annotated[int, ApiPath(ge=1)]):
        relationships = reader.fetch_all(
            "SELECT * FROM current_content_relationships WHERE status='ACTIVE' AND relationship_type LIKE 'LIKELY_%'"
            " AND source_type='CONTENT_OBJECT' AND (source_id=? OR target_id=?) ORDER BY id LIMIT 200",
            (content_object_id, content_object_id),
        )
        if not relationships:
            raise HTTPException(404, "no derivation relationships for that content object")
        items = []
        for relationship in relationships:
            source = _representative_entry(int(relationship["source_id"]))
            target = _representative_entry(int(relationship["target_id"]))
            evidence = json.loads(relationship["evidence_json"] or "{}")
            items.append(
                {
                    "relationship_type": relationship["relationship_type"],
                    "evidence_tier": relationship["evidence_tier"],
                    "confidence": round(float(relationship["confidence"]), 3),
                    "source": source or {"name": f"content object {relationship['source_id']}"},
                    "target": target or {"name": f"content object {relationship['target_id']}"},
                    "gap_seconds": evidence.get("modified_gap_seconds"),
                    "explanation": relationship["explanation"],
                }
            )
        # Chronological by the derived side's modified time; unknown times sort last.
        items.sort(key=lambda item: item["target"].get("modified_at") or float("inf"))
        return template_page(
            "Derivation timeline",
            "derivation_timeline.html",
            content_object_id=content_object_id,
            items=items,
            active_path="derivations",
            breadcrumbs=[
                ("Overview", "/"),
                ("Explore", None),
                ("Derivations", "/derivations"),
                (f"Content object #{content_object_id}", None),
            ],
        )

    @app.get("/events", response_class=HTMLResponse)
    def events(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "events",
            "Event & collection explorer",
            "SELECT id,cluster_type,name,round(confidence,3) confidence,summary_json FROM current_collection_clusters ORDER BY id DESC LIMIT ?",
            ["id", "cluster_type", "name", "confidence", "summary_json"],
            limit,
        )

    @app.get("/record-series", response_class=HTMLResponse)
    def record_series(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "record-series",
            "Record-series explorer",
            "SELECT s.name,COUNT(a.id) assigned FROM record_series s LEFT JOIN current_record_series_assignments a ON a.series_id=s.id AND a.target_type='ENTRY' GROUP BY s.name ORDER BY assigned DESC LIMIT ?",
            ["name", "assigned"],
            limit,
        )

    @app.get("/preservation", response_class=HTMLResponse)
    def preservation(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "preservation",
            "Preservation queue (separate from clutter review)",
            "SELECT target_id,recommended_action,format_risk,encryption_risk,integrity_risk,accessibility_risk FROM current_preservation_assessments ORDER BY id LIMIT ?",
            ["target_id", "recommended_action", "format_risk", "encryption_risk", "integrity_risk", "accessibility_risk"],
            limit,
        )

    @app.get("/learning", response_class=HTMLResponse)
    def learning(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "learning",
            "Active-learning models (suggestions only; cannot approve movement)",
            "SELECT id,model_type,model_version,training_count,active,metrics_json FROM review_learning_models ORDER BY id DESC LIMIT ?",
            ["id", "model_type", "model_version", "training_count", "active", "metrics_json"],
            limit,
        )

    @app.get("/backups", response_class=HTMLResponse)
    def backups(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        rows = reader.fetch_all(
            "SELECT id,source_type,source_id,target_type,target_id,relationship_type,round(confidence,3) confidence"
            " FROM current_relationships WHERE relationship_type LIKE '%BACKUP%' OR relationship_type='MOSTLY_CONTAINED_IN'"
            " ORDER BY confidence DESC,id LIMIT ?",
            (limit,),
        )
        table = linked_rows_table(
            rows,
            ["id", "source_type", "source_id", "target_type", "target_id", "relationship_type", "confidence"],
            "id",
            "/backups",
        )
        return page(
            "Backup comparison",
            "<p>Bounded explorer; results are read-only. "
            "Open a relationship for a side-by-side directory comparison.</p>" + table,
            active_path="backups",
        )

    @app.get("/backups/{relationship_id}", response_class=HTMLResponse)
    def backup_compare(relationship_id: Annotated[int, ApiPath(ge=1)]):
        relationship = reader.fetch_one(
            "SELECT * FROM current_relationships WHERE id=? AND source_type='DIRECTORY' AND target_type='DIRECTORY'",
            (relationship_id,),
        )
        if not relationship:
            raise HTTPException(404, "directory relationship not found")
        left = directory_card(int(relationship["source_id"]))
        right = directory_card(int(relationship["target_id"]))
        if not left or not right:
            raise HTTPException(404, "directory entries not found")
        evidence = json.loads(relationship["evidence_json"] or "{}")
        return template_page(
            "Backup compare",
            "backup_compare.html",
            relationship=dict(relationship),
            left=left,
            right=right,
            evidence=evidence,
            active_path="backups",
            breadcrumbs=[
                ("Overview", "/"),
                ("Explore", None),
                ("Backups", "/backups"),
                (f"Comparison #{relationship_id}", None),
            ],
        )

    @app.get("/documents", response_class=HTMLResponse)
    def documents(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "documents",
            "Document-version explorer",
            "SELECT content_object_id,analyser_version,status,completed_at,error_code FROM current_analysis_artifacts WHERE analyser_name='documents' ORDER BY completed_at DESC LIMIT ?",
            ["content_object_id", "analyser_version", "status", "completed_at", "error_code"],
            limit,
        )

    @app.get("/images", response_class=HTMLResponse)
    def images(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        groups = reader.fetch_all(
            "SELECT g.id,g.group_key,COUNT(m.content_object_id) member_count FROM current_relationship_groups g"
            " JOIN current_relationship_group_members m ON m.group_id=g.id"
            " WHERE g.group_type='IMAGE_SIMILARITY' GROUP BY g.id ORDER BY member_count DESC,g.id LIMIT ?",
            (limit,),
        )
        artifacts = reader.fetch_all(
            "SELECT content_object_id,analyser_version,status,completed_at,error_code FROM current_analysis_artifacts WHERE analyser_name='images' ORDER BY completed_at DESC LIMIT ?",
            (limit,),
        )
        groups_table = linked_rows_table(
            groups, ["id", "group_key", "member_count"], "id", "/images"
        )
        artifacts_table = rows_table(
            artifacts,
            ["content_object_id", "analyser_version", "status", "completed_at", "error_code"],
        )
        return page(
            "Image-similarity explorer",
            "<p>Bounded explorer; results are read-only. "
            "Open a group for its members and contact sheet.</p>"
            f"<h2>Similarity groups</h2>{groups_table}"
            f"<h2>Analysis artifacts</h2>{artifacts_table}",
            active_path="images",
        )

    def _contact_sheet_file(group_id: int) -> Path | None:
        if contact_sheet_dir is None:
            return None
        # The path is derived only from the validated integer id — never from request text.
        candidate = contact_sheet_dir / f"group_{group_id}.jpg"
        return candidate if candidate.is_file() else None

    @app.get("/images/{group_id}", response_class=HTMLResponse)
    def image_group_detail(group_id: Annotated[int, ApiPath(ge=1)]):
        group = reader.fetch_one(
            "SELECT id,group_key,evidence_json,created_at FROM current_relationship_groups"
            " WHERE id=? AND group_type='IMAGE_SIMILARITY'",
            (group_id,),
        )
        if not group:
            raise HTTPException(404, "image similarity group not found")
        members = reader.fetch_all(
            """SELECT m.content_object_id,
                      (SELECT e.relative_path FROM entry_content_links l JOIN current_entries e ON e.id=l.entry_id
                       WHERE l.content_object_id=m.content_object_id ORDER BY e.id LIMIT 1) relative_path,
                      (SELECT a.artifact_json FROM current_analysis_artifacts a
                       WHERE a.analyser_name='images' AND a.content_object_id=m.content_object_id
                       AND a.status='COMPLETED' LIMIT 1) artifact_json
               FROM current_relationship_group_members m WHERE m.group_id=? ORDER BY m.content_object_id LIMIT 200""",
            (group_id,),
        )
        detailed = []
        for member in members:
            artifact = json.loads(member["artifact_json"] or "{}")
            detailed.append(
                {
                    "content_object_id": member["content_object_id"],
                    "relative_path": member["relative_path"],
                    "format": artifact.get("format"),
                    "width": artifact.get("width"),
                    "height": artifact.get("height"),
                }
            )
        return template_page(
            "Image group",
            "image_group.html",
            group=dict(group),
            members=detailed,
            has_contact_sheet=_contact_sheet_file(group_id) is not None,
            active_path="images",
            breadcrumbs=[
                ("Overview", "/"),
                ("Explore", None),
                ("Images", "/images"),
                (f"Group #{group_id}", None),
            ],
        )

    @app.get("/contact-sheets/{group_id}.jpg")
    def contact_sheet_image(group_id: Annotated[int, ApiPath(ge=1)]):
        if not reader.fetch_one(
            "SELECT 1 FROM current_relationship_groups "
            "WHERE id=? AND group_type='IMAGE_SIMILARITY'",
            (group_id,),
        ):
            raise HTTPException(404, "image similarity group not found")
        sheet = _contact_sheet_file(group_id)
        if sheet is None:
            raise HTTPException(404, "contact sheet not rendered")
        return FileResponse(sheet, media_type="image/jpeg")

    @app.get("/projects", response_class=HTMLResponse)
    def projects(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "projects",
            "Project explorer",
            "SELECT id,name,kind,source_size_bytes,generated_size_bytes,environment_size_bytes,git_status FROM current_projects ORDER BY source_size_bytes DESC LIMIT ?",
            [
                "id",
                "name",
                "kind",
                "source_size_bytes",
                "generated_size_bytes",
                "environment_size_bytes",
                "git_status",
            ],
            limit,
        )

    def validated_run_id(value: str | None) -> int | None:
        """HTML forms submit an empty number input as ``run_id=``; treat that as no filter."""
        if value in {None, ""}:
            return None
        try:
            run_id = int(value)
        except ValueError as exc:
            raise HTTPException(422, "run_id must be a positive integer") from exc
        if run_id < 1:
            raise HTTPException(422, "run_id must be a positive integer")
        return run_id

    @app.get("/activity", response_class=HTMLResponse)
    @app.get("/jobs", response_class=HTMLResponse, include_in_schema=False)
    def activity(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        view: str = "runs",
        job_type: str | None = None,
        status: str | None = None,
        run_id: str | None = None,
    ):
        selected_run_id = validated_run_id(run_id)
        if view not in {"runs", "stages"}:
            raise HTTPException(422, "view must be runs or stages")
        query: dict[str, str | int] = {"limit": limit, "view": view}
        if job_type:
            query["job_type"] = job_type
        if status:
            query["status"] = status
        if selected_run_id is not None:
            query["run_id"] = selected_run_id
        fragment_url = f"/fragments/jobs?{escape(urlencode(query), quote=True)}"
        crumbs: list[tuple[str, str | None]] = []
        if view == "stages" and selected_run_id is not None:
            crumbs = [
                ("Overview", "/"),
                ("Activity", "/activity"),
                (f"Run #{selected_run_id} stages", None),
            ]
        elif view == "stages":
            crumbs = [("Overview", "/"), ("Activity", "/activity"), ("Stages", None)]
        elif selected_run_id is not None:
            crumbs = [("Overview", "/"), ("Activity", "/activity"), (f"Run #{selected_run_id}", None)]
        # Only a one-shot load: the fragment itself decides whether to keep polling (see below).
        return page(
            "Activity",
            f"<section hx-get='{fragment_url}' hx-trigger='load'>Loading…</section>",
            active_path="activity",
            breadcrumbs=crumbs,
        )

    ACTIVE_JOB_STATES = {"PENDING", "RUNNING", "PAUSING", "CANCELLING"}
    # One column list for every jobs query, including the duration the table renders: SQLite does the
    # subtraction, so a running job's "elapsed" and a finished job's total are the same expression.
    _JOB_COLUMNS = (
        "id,job_type,status,processed_count,total_estimate,success_count,skip_count,error_count,"
        "current_item,started_at,completed_at,updated_at,parent_job_id,scope_json,"
        # Rounded, not truncated: julianday arithmetic is floating point, so a job that took exactly
        # 150 seconds otherwise renders as 149.
        "CAST(ROUND((julianday(COALESCE(completed_at,'now'))-julianday(started_at))*86400) AS INTEGER) "
        "duration_seconds"
    )

    def _job_row(job_id: int):
        row = reader.fetch_one(f"SELECT {_JOB_COLUMNS} FROM jobs WHERE id=?", (job_id,))
        return _with_stop_requests([row])[0] if row else None

    def _with_stop_requests(rows):
        """Overlay a stop request the row does not carry yet.

        Covers file-backed requests (SQLite write lock busy) and escalation to the pipeline root
        (stage still RUNNING while the run is PAUSING). Without this, accepted stops look like
        dead buttons and a second click is discarded.
        """
        from ..jobs import stop_requested

        out = []
        for row in rows:
            pending = (
                stop_requested(database, int(row["id"]))
                if row["status"] in {"PENDING", "RUNNING"}
                else ""
            )
            out.append({**row, "status": pending} if pending else row)
        return out

    def _stages_by_run(rows) -> dict[int, list]:
        """All stages for the visible runs, fetched once rather than once per row."""
        ids = [int(row["id"]) for row in rows if not row["parent_job_id"]]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        stages = _with_stop_requests(
            reader.fetch_all(
                f"SELECT {_JOB_COLUMNS} FROM jobs "
                f"WHERE parent_job_id IN ({placeholders}) ORDER BY id",
                tuple(ids),
            )
        )
        grouped: dict[int, list] = {}
        for stage in stages:
            grouped.setdefault(int(stage["parent_job_id"]), []).append(stage)
        return grouped

    def _parent_rows(rows) -> dict[int, Any]:
        """The parent run labels needed by a flat page of stages."""
        ids = sorted({int(row["parent_job_id"]) for row in rows if row["parent_job_id"]})
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        return {
            int(row["id"]): row
            for row in reader.fetch_all(
                f"SELECT id,job_type,status FROM jobs WHERE id IN ({placeholders})", tuple(ids)
            )
        }

    def jobs_tabs(view: str) -> str:
        def tab(name: str, label: str) -> str:
            current = " aria-current='page'" if view == name else ""
            return f"<a href='/activity?view={name}'{current}>{label}</a>"

        description = (
            "One row per operation. Pipeline details are available in Stages."
            if view == "runs"
            else "Individual work within pipeline runs. Pause, cancel, and resume from Runs."
        )
        return (
            "<nav class='jobs-tabs' aria-label='Job views'>"
            f"{tab('runs', 'Runs')}{tab('stages', 'Stages')}</nav>"
            f"<p class='jobs-view-description'>{escape(description)}</p>"
        )

    def jobs_filter_form(query: dict[str, str | int]) -> str:
        view = str(query["view"])
        relationship = "parent_job_id IS NULL" if view == "runs" else "parent_job_id IS NOT NULL"
        types = reader.fetch_all(
            f"SELECT DISTINCT job_type FROM jobs WHERE {relationship} ORDER BY job_type"
        )
        from ..jobs import JOB_STATES

        def options(name: str, values, selected) -> str:
            chosen = "" if selected is None else str(selected)
            out = f"<option value=''{' selected' if not chosen else ''}>any {name}</option>"
            for value in values:
                mark = " selected" if str(value) == chosen else ""
                label = job_type_label(value) if name in {"run type", "stage type"} else value
                out += f"<option value='{escape(str(value))}'{mark}>{escape(str(label))}</option>"
            return out

        type_label = "run type" if view == "runs" else "stage type"
        run_value = escape(str(query.get("run_id", "")), quote=True)
        return (
            "<form class='jobs-filter' action='/activity' method='get'>"
            f"<input type='hidden' name='view' value='{view}'>"
            f"<input type='hidden' name='limit' value='{int(query['limit'])}'>"
            f"<label>Run ID <input type='number' name='run_id' min='1' value='{run_value}' "
            "inputmode='numeric'></label> "
            f"<label>{'Run' if view == 'runs' else 'Stage'} type <select name='job_type'>"
            + options(type_label, [row["job_type"] for row in types], query.get("job_type"))
            + "</select></label> <label>Status <select name='status'>"
            + options("status", sorted(JOB_STATES), query.get("status"))
            + "</select></label> <button type='submit'>Filter</button> "
            f"<a href='/activity?view={view}'>Clear</a></form>"
        )

    @app.get("/fragments/jobs", response_class=HTMLResponse)
    def jobs_fragment(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        view: str = "runs",
        job_type: str | None = None,
        status: str | None = None,
        run_id: str | None = None,
        pipelines_only: bool = False,
    ):
        selected_run_id = validated_run_id(run_id)
        # `pipelines_only` is accepted for old bookmarks; Runs is now the explicit/default view.
        if pipelines_only:
            view = "runs"
        if view not in {"runs", "stages"}:
            raise HTTPException(422, "view must be runs or stages")
        # The jobs fragment is polled by both the Jobs page and the overview, so it is the natural
        # heartbeat for reaping orphans: within one poll interval a dead worker's row turns honest.
        maybe_reconcile()
        clauses = ["parent_job_id IS NULL" if view == "runs" else "parent_job_id IS NOT NULL"]
        params: list[object] = []
        if job_type:
            clauses.append("job_type=?")
            params.append(job_type)
        if status:
            clauses.append("status=?")
            params.append(status)
        if selected_run_id is not None:
            clauses.append("id=?" if view == "runs" else "parent_job_id=?")
            params.append(selected_run_id)
        where = f"WHERE {' AND '.join(clauses)}"
        rows = _with_stop_requests(
            reader.fetch_all(
                f"SELECT {_JOB_COLUMNS} FROM jobs {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            )
        )
        # Self-suspending poll: keep the 3s cadence only while a job is actually active. When idle
        # the fragment re-arms on the `job-started` event alone (dispatched by the control endpoints
        # when an operation begins) so an idle dashboard issues no repeating job queries at all.
        #
        # The runner counts as active even with no active row yet. `submit` returns as soon as the
        # operation is queued onto the worker thread, and the job row is created *on* that thread, so
        # the refresh `job-started` triggers can arrive first. Judging by rows alone, that refresh saw
        # nothing running, disarmed the poll, and the run stayed invisible until a manual reload.
        active = any(row["status"] in ACTIVE_JOB_STATES for row in rows) or _runner_busy()
        trigger = "every 3s" if active else "job-started from:body"
        query: dict[str, str | int] = {"limit": limit, "view": view}
        if job_type:
            query["job_type"] = job_type
        if status:
            query["status"] = status
        if selected_run_id is not None:
            query["run_id"] = selected_run_id
        # The poll keeps the filter: a refresh that silently widened the list would be a lie.
        table = jobs_table(
            rows,
            view=view,
            medians=stage_medians() if active else None,
            stages_by_run=_stages_by_run(rows) if view == "runs" else None,
            parents=_parent_rows(rows) if view == "stages" else None,
        )
        wrapper = (
            f"<div id='jobs-fragment' "
            f"hx-get='/fragments/jobs?{escape(urlencode(query), quote=True)}' "
            f"hx-trigger='{trigger}' hx-swap='outerHTML'>"
            f"{jobs_tabs(view)}{jobs_filter_form(query)}{table}</div>"
        )
        return HTMLResponse(wrapper)

    @app.post("/fragments/jobs/{job_id}/control", response_class=HTMLResponse)
    def job_control_fragment(
        job_id: Annotated[int, ApiPath(ge=1)],
        action: str = Query(...),
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        if action not in {"pause", "cancel", "resume"}:
            raise HTTPException(422, "invalid job control")
        from ..jobs import request_cancel, request_pause

        def rendered_row(row) -> str:
            row_view = "stages" if row["parent_job_id"] else "runs"
            table = jobs_table(
                [row],
                view=row_view,
                stages_by_run=_stages_by_run([row]) if row_view == "runs" else None,
                parents=_parent_rows([row]) if row_view == "stages" else None,
                # Direct control URLs remain backwards compatible. The Stages tab itself never
                # renders these controls; all ordinary control actions live in Runs.
                show_controls=True,
            )
            return table.split("<tbody>", 1)[1].split("</tbody>", 1)[0]

        if action == "resume":
            if runner is None:
                raise HTTPException(422, "this dashboard cannot start operations")
            try:
                accepted = runner.resume(database, job_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if accepted == "busy":
                raise HTTPException(409, "an operation is already running")
            row = _job_row(job_id)
            return HTMLResponse(
                rendered_row(row),
                headers={"HX-Trigger": "job-started"},
            )
        try:
            if action == "pause":
                request_pause(database, job_id)
            else:
                request_cancel(database, job_id)
        except ValueError:
            # The job already moved past a state this action applies to (a double-click, or a
            # worker that finished first). Re-render the row's true state rather than erroring.
            pass
        # If the worker behind this job is already gone, finalize it now so the row the user gets
        # back reflects reality immediately instead of sitting in PAUSING/CANCELLING until a poll.
        maybe_reconcile()
        row = _job_row(job_id)
        if not row:
            raise HTTPException(404, "job not found")
        return HTMLResponse(rendered_row(row))

    if runner is not None:
        from urllib.parse import quote

        from .runner import REPORT_KINDS, analyse_KINDS

        @app.get("/fragments/folders", response_class=HTMLResponse)
        def folders_fragment(path: str | None = None):
            """Read-only host directory listing that powers the in-browser folder picker.

            Operational-only (defined inside the runner block): a plain browser cannot open a native
            OS folder dialog, so the "Choose folder…" button drives this instead. It lists
            directories only — it never reads file contents or writes anything.
            """
            try:
                current = Path(path).expanduser().resolve() if path else Path.home()
            except (OSError, ValueError, RuntimeError):
                current = Path.home()
            if not current.is_dir():
                current = current.parent if current.parent.is_dir() else Path(current.anchor or "/")
            error: str | None = None
            subdirs: list[Path] = []
            try:
                for entry in sorted(current.iterdir(), key=lambda p: p.name.casefold()):
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_dir():
                            subdirs.append(entry)
                    except OSError:
                        continue  # unreadable entry — skip, never crash the picker
            except OSError as exc:
                error = exc.strerror or str(exc)

            def nav(target: Path, label: str) -> str:
                return (
                    f"<a href='#' hx-get='/fragments/folders?path={quote(str(target))}' "
                    f"hx-target='#folder-browser-body' hx-swap='innerHTML'>{escape(label)}</a>"
                )

            crumbs = [
                nav(Path(*current.parts[: i + 1]), current.parts[i] or "/")
                for i in range(len(current.parts))
            ]
            breadcrumb = crumbs[0] + (" " + " / ".join(crumbs[1:]) if len(crumbs) > 1 else "")
            items = ""
            if current.parent != current:
                items += f"<li class='folder-list__up'>{nav(current.parent, 'parent folder')}</li>"
            for directory in subdirs:
                items += f"<li>{nav(directory, directory.name)}</li>"
            if not subdirs and not error:
                items += "<li class='empty-state'>No subfolders here.</li>"
            if error:
                items += f"<li class='empty-state'>Cannot open: {escape(error)}</li>"
            body = (
                "<div class='folder-browser__head'>"
                f"<nav class='folder-browser__crumbs'>{breadcrumb}</nav>"
                "<div class='controls'>"
                f"<button type='button' class='folder-use' data-path='{escape(str(current))}'>Use this folder</button> "
                "<button type='button' class='folder-close'>Cancel</button>"
                "</div></div>"
                f"<p class='folder-browser__current'>{escape(str(current))}</p>"
                f"<ul class='folder-list'>{items}</ul>"
            )
            return HTMLResponse(body)

        def control_fragment(job_started: bool = False) -> HTMLResponse:
            response = HTMLResponse(
                templates.get_template("fragments/control.html").render(
                    status=runner.status(),
                    read_only=read_only,
                    analyse_kinds=analyse_KINDS,
                    report_kinds=REPORT_KINDS,
                    pipeline=service.pipeline_status(),
                    runner_busy=_runner_busy(),
                )
            )
            if job_started:
                # Wake the (possibly suspended) jobs poll on any page that shows it.
                response.headers["HX-Trigger"] = "job-started"
            return response

        # The four named pipeline actions the dashboard exposes, each a thin, guarded wrapper over a
        # real supported flow. None of them moves or deletes anything — Inventory scans (read-only on
        # the source), and the other three are analysis passes over the already-committed inventory.
        def _require_evidence() -> None:
            """Analysis actions need a durable COMPLETE scan; refuse on incomplete evidence."""
            if not service.pipeline_status().has_complete_scan:
                raise HTTPException(
                    409, "no completed scan yet — run Inventory first (analysis needs real evidence)"
                )

        @app.get("/control", response_class=HTMLResponse)
        def control_page():
            folder_picker_version = (static_dir / "folder-picker.js").stat().st_mtime_ns
            return template_page(
                "Scan & analyse",
                "control.html",
                read_only=read_only,
                analyse_kinds=analyse_KINDS,
                report_kinds=REPORT_KINDS,
                status=runner.status(),
                scripts=f"<script defer src='/static/folder-picker.js?v={folder_picker_version}'></script>",
                active_path="control",
            )

        @app.post("/control/exact-copies", response_class=HTMLResponse)
        def control_exact_copies(x_csrf_token: str | None = Header(default=None)):
            guard(x_csrf_token)
            _require_evidence()
            if runner.submit("analyse", kind="exact-duplicates") == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/compare-drives", response_class=HTMLResponse)
        def control_compare_drives(x_csrf_token: str | None = Header(default=None)):
            guard(x_csrf_token)
            _require_evidence()
            if runner.submit("analyse", kind="directory-overlap") == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/deep-analysis", response_class=HTMLResponse)
        def control_deep_analysis(x_csrf_token: str | None = Header(default=None)):
            guard(x_csrf_token)
            _require_evidence()
            if runner.submit("analyse", kind="all") == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/retry", response_class=HTMLResponse)
        def control_retry(
            job_id: Annotated[int, Form(ge=1)],
            x_csrf_token: str | None = Header(default=None),
        ):
            """Safe, source-scoped retry of a stopped pipeline via the runner's own resume path.

            Resume is idempotent re-submission (see OperationRunner.resume); committed evidence is
            reused, nothing unrelated is touched, and nothing is moved or deleted.

            Only a stopped, un-superseded top-level scan/quickstart of a source is accepted here,
            and that is checked (``validate_scan_retry``) *before* the runner is touched. The offer
            the control panel renders is derived from the same rule, so the endpoint never resumes
            something the UI would not have offered: not an analyse/classify/report job, not a job
            a later successful scan of the same source has already superseded, and not a job whose
            scope JSON is missing, malformed, or names no source. A rejected or unknown job_id is a
            422, exactly as a malformed resume request was before.
            """
            guard(x_csrf_token)
            if not service.validate_scan_retry(job_id):
                raise HTTPException(422, "job is not a resumable source scan")
            try:
                accepted = runner.resume(database, job_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if accepted == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.get("/fragments/control", response_class=HTMLResponse)
        def control_status_fragment():
            return control_fragment()

        @app.post("/control/duplicates", response_class=HTMLResponse)
        def control_duplicates(
            path: Annotated[str, Form()],
            x_csrf_token: str | None = Header(default=None),
        ):
            from ..workspace import check_workspace

            guard(x_csrf_token)
            source = Path(path).expanduser()
            if not path.strip() or not source.is_dir():
                raise HTTPException(422, "path must be an existing directory")
            if config is None:
                raise HTTPException(403, "scanning disabled")
            check = check_workspace(config.workspace, [source])
            if check.errors:
                raise HTTPException(422, "; ".join(check.errors))
            if runner.submit("duplicates", source=str(source.resolve())) == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/inventory", response_class=HTMLResponse)
        def control_inventory(
            path: Annotated[str, Form()],
            x_csrf_token: str | None = Header(default=None),
        ):
            """Index a drive and stop — metadata only, no content hashing and no analysis.

            Deliberately distinct from ``/control/scan`` (the full quickstart pipeline): the
            Inventory button used to dispatch quickstart and so pulled in deep hashing nobody
            asked for. This runs only the scan stage.
            """
            guard(x_csrf_token)
            if not Path(path).is_dir():
                raise HTTPException(422, "path must be an existing directory")
            if runner.submit("inventory", source=path) == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/scan", response_class=HTMLResponse)
        def control_scan(
            path: Annotated[str, Form()],
            full: Annotated[str | None, Form()] = None,
            x_csrf_token: str | None = Header(default=None),
        ):
            guard(x_csrf_token)
            if not Path(path).is_dir():
                raise HTTPException(422, "path must be an existing directory")
            if runner.submit("quickstart", source=path, full=full is not None) == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/analyse", response_class=HTMLResponse)
        def control_analyse(
            kind: Annotated[str, Form()], x_csrf_token: str | None = Header(default=None)
        ):
            guard(x_csrf_token)
            if kind != "all" and kind not in analyse_KINDS:
                raise HTTPException(422, "invalid analyse kind")
            if runner.submit("analyse", kind=kind) == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/classify", response_class=HTMLResponse)
        def control_classify(x_csrf_token: str | None = Header(default=None)):
            guard(x_csrf_token)
            if runner.submit("classify") == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/report", response_class=HTMLResponse)
        def control_report(
            kind: Annotated[str, Form()], x_csrf_token: str | None = Header(default=None)
        ):
            guard(x_csrf_token)
            if kind != "all" and kind not in REPORT_KINDS:
                raise HTTPException(422, "invalid report kind")
            if runner.submit("report", kind=kind) == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

        @app.post("/control/purge", response_class=HTMLResponse)
        def control_purge(x_csrf_token: str | None = Header(default=None)):
            guard(x_csrf_token)
            if runner.submit("purge") == "busy":
                raise HTTPException(409, "an operation is already running")
            return control_fragment(job_started=True)

    @app.get("/graph", response_class=HTMLResponse)
    def graph_page():
        body = (
            "<p>Everything starts collapsed: click a source root or folder to reveal what it"
            " contains, click it again to fold it away. Hover a node to light up its"
            " neighborhood. Structured explorers remain authoritative.</p>"
            "<div class='graph-controls'>"
            "<label>View <select id='graph-projection'>"
            "<option value='explore' selected>explore (folders)</option>"
            "<option>universe</option><option>duplicate</option><option>content</option>"
            "<option>backup-lineage</option><option>project</option>"
            "<option>document-family</option><option>image-cluster</option></select></label>"
            "<label class='graph-projection-only'>Confidence "
            "<input id='graph-confidence' type='number' min='0' max='1' step='.05' value='.7'></label>"
            "<input id='graph-search' placeholder='Filter nodes'>"
            "<button id='graph-load'>Reload</button>"
            "<button id='graph-collapse-all'>Collapse all</button>"
            "<button id='graph-export'>Export PNG</button>"
            "<span id='graph-status' role='status'></span></div>"
            "<div class='graph-controls graph-forces'>"
            "<span class='graph-legend'>"
            "<span class='graph-legend__chip graph-legend__chip--folder'></span> folder "
            "<span class='graph-legend__chip graph-legend__chip--file'></span> file "
            "<span class='graph-legend__chip graph-legend__chip--dup'></span> duplicate copy"
            "</span>"
            "<label>Link distance <input id='graph-force-distance' type='range' min='30' max='220' value='80'></label>"
            "<label>Repel force <input id='graph-force-repel' type='range' min='1000' max='20000' value='4500'></label>"
            "</div>"
            "<div id='cy' role='application' aria-label='Storage relationship graph'></div>"
            "<pre id='graph-detail'></pre>"
        )
        return page(
            "Graph",
            body,
            scripts="<script defer src='/static/vendor/cytoscape.min.js'></script><script defer src='/static/app.js'></script>",
            active_path="graph",
        )

    @app.get("/manifests", response_class=HTMLResponse)
    def manifests(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return explorer(
            "manifests",
            "Manifest center",
            "SELECT id,name,status,base_scan_run_id,analysis_snapshot_id,updated_at FROM review_sessions ORDER BY updated_at DESC LIMIT ?",
            ["id", "name", "status", "base_scan_run_id", "analysis_snapshot_id", "updated_at"],
            limit,
            intro=(
                "<p>Review sessions and exportable manifests. Recording or approving decisions in the "
                '<a href="/review">Review queue</a> never moves files — export a manifest and run '
                "<code>housekeeper validate-manifest</code> then "
                "<code>housekeeper move-to-review --dry-run</code> in the CLI.</p>"
            ),
            breadcrumbs=[
                ("Overview", "/"),
                ("Review", "/review"),
                ("Manifest center", None),
            ],
        )

    @app.get("/search", response_class=HTMLResponse)
    def search(q: str = Query(..., min_length=1, max_length=500), limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        escaped_prefix = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = reader.fetch_all(
            "SELECT id,name,relative_path,size_bytes,modified_at FROM current_entries "
            "WHERE relative_path LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
            "ORDER BY relative_path LIMIT ?",
            (f"{escaped_prefix}%", f"{escaped_prefix}%", limit),
        )
        # Each result is inspectable via the shared drawer, and hitting the limit is stated plainly
        # rather than silently dropping matches.
        return template_page(
            "Search",
            "search.html",
            q=q,
            rows=[dict(row) for row in rows],
            count=len(rows),
            limit=limit,
            truncated=len(rows) == limit,
            active_path="search",
            breadcrumbs=[("Overview", "/"), (f"Search: {q}", None)],
        )

    @app.get("/api/overview")
    def api_overview():
        with database.read_connection() as conn:
            return {
                "entries": conn.execute("SELECT COUNT(*) n FROM current_entries").fetchone()[
                    "n"
                ],
                "content_objects": conn.execute(
                    "SELECT COUNT(*) n FROM current_content_objects"
                ).fetchone()["n"],
                "jobs": conn.execute(
                    "SELECT COUNT(*) n FROM jobs WHERE parent_job_id IS NULL "
                    "AND status IN ('PENDING','RUNNING','PAUSING','CANCELLING')"
                ).fetchone()["n"],
            }

    @app.get("/api/review")
    def api_review(
        limit: int = Query(page_size, ge=1, le=maximum_page_size),
        after_id: int = Query(0, ge=0),
        classification: str | None = None,
        extension: str | None = None,
        minimum_size: int | None = Query(None, ge=0),
        maximum_size: int | None = Query(None, ge=0),
        stale: bool | None = None,
    ):
        return [
            dict(row)
            for row in review_rows(
                limit, after_id, classification, extension, minimum_size, maximum_size, stale
            )
        ]

    @app.get("/api/entry/{entry_id}")
    def entry_detail(entry_id: int):
        row = reader.fetch_one(
            "SELECT e.*,s.full_hash,s.hash_status,c.classification,c.confidence,c.explanation FROM filesystem_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id LEFT JOIN classifications c ON c.entry_id=e.id WHERE e.id=?",
            (entry_id,),
        )
        if not row:
            raise HTTPException(404, "entry not found")
        return dict(row)

    @app.post("/api/review/decision")
    def api_decision(
        session_id: Annotated[int, Query(ge=1)],
        target_type: str,
        target_id: Annotated[int, Query(ge=1)],
        decision: str,
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        if decision not in {
            "APPROVE_FOR_REVIEW",
            "REJECT_RECOMMENDATION",
            "DEFER",
            "MARK_KEEP",
            "MARK_PROTECTED",
            "NEEDS_MORE_ANALYSIS",
        }:
            raise HTTPException(422, "invalid decision")
        return {
            "decision_id": record_decision(
                database, session_id, target_type, target_id, decision, source="dashboard"
            )
        }

    @app.post("/api/review/canonical")
    def canonical_override(
        session_id: Annotated[int, Query(ge=1)],
        group_id: Annotated[int, Query(ge=1)],
        entry_id: Annotated[int, Query(ge=1)],
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        from ..review.canonical import override_canonical

        override_canonical(database, session_id, group_id, entry_id)
        return {"group_id": group_id, "canonical_entry_id": entry_id}

    @app.post("/api/review/bulk-duplicate-decision")
    def bulk_duplicate_decision(
        session_id: Annotated[int, Query(ge=1)],
        group_ids: list[int],
        decision: str,
        x_csrf_token: str | None = Header(default=None),
    ):
        guard(x_csrf_token)
        if (
            not group_ids
            or len(group_ids) > 250
            or decision not in {"DEFER", "MARK_KEEP", "NEEDS_MORE_ANALYSIS"}
        ):
            raise HTTPException(422, "invalid safe bulk duplicate decision")
        return {
            "decision_ids": [
                record_decision(
                    database,
                    session_id,
                    "DUPLICATE_GROUP",
                    group_id,
                    decision,
                    source="dashboard-bulk",
                )
                for group_id in sorted(set(group_ids))
            ]
        }

    @app.post("/api/review/{session_id}/bulk")
    def bulk_rule(
        session_id: Annotated[int, ApiPath(ge=1)],
        rule: str = Query(...),
        fingerprint: str = Query(..., min_length=64, max_length=64),
        path_prefix: str = Query("", max_length=1024),
        after_id: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=MAX_GROUPS_PER_REQUEST),
        x_csrf_token: str | None = Header(default=None),
    ):
        """Apply a duplicate-resolution rule to one page of groups.

        The rule and the scope are the input; the entry list is derived here, never accepted from the
        client. ``fingerprint`` is the preview being confirmed (from the preview endpoint) and is
        required: without it an apply could land on groups that changed since anyone looked. Writes
        ordinary review decisions and nothing else.
        """
        guard(x_csrf_token)
        from ..review.wizard import apply_rule

        try:
            return apply_rule(
                database,
                session_id,
                rule,
                path_prefix,
                after_id,
                limit,
                expected_fingerprint=fingerprint,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/review/{session_id}/bulk/preview")
    def bulk_rule_preview(
        session_id: Annotated[int, ApiPath(ge=1)],
        rule: str = Query(...),
        path_prefix: str = Query("", max_length=1024),
        after_id: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=MAX_GROUPS_PER_REQUEST),
    ):
        from ..review.wizard import preview

        try:
            return preview(reader, rule, path_prefix, after_id, limit, session_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/duplicates")
    def api_duplicates(limit: int = Query(page_size, ge=1, le=maximum_page_size), after_id: int = Query(0, ge=0)):
        return [
            dict(row)
            for row in reader.fetch_all(
                "SELECT id,full_hash,member_count,size_bytes,canonical_entry_id FROM current_exact_duplicate_groups WHERE id>? ORDER BY id LIMIT ?",
                (after_id, limit),
            )
        ]

    @app.get("/api/duplicates/{group_id}")
    def duplicate_detail(group_id: Annotated[int, ApiPath(ge=1)]):
        group = reader.fetch_one(
            "SELECT * FROM current_exact_duplicate_groups WHERE id=?", (group_id,)
        )
        if not group:
            raise HTTPException(404, "duplicate group not found")
        members = reader.fetch_all(
            """SELECT e.id,e.name,e.relative_path,e.absolute_path,e.modified_at,
                      CASE WHEN m.entry_id=g.canonical_entry_id THEN 1 ELSE 0 END is_canonical,
                      m.readable
               FROM current_exact_duplicate_members m
               JOIN current_exact_duplicate_groups g ON g.id=m.group_id
               JOIN current_entries e ON e.id=m.entry_id
               WHERE m.group_id=? ORDER BY is_canonical DESC,e.relative_path""",
            (group_id,),
        )
        return {"group": dict(group), "members": [dict(member) for member in members]}

    @app.get("/api/jobs")
    def api_jobs(limit: int = Query(page_size, ge=1, le=maximum_page_size)):
        return [
            dict(row)
            for row in reader.fetch_all(
                "SELECT id,job_type,status,processed_count,total_estimate,current_item,updated_at FROM jobs ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        ]

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(
        job_id: Annotated[int, ApiPath(ge=1)], x_csrf_token: str | None = Header(default=None)
    ):
        guard(x_csrf_token)
        from ..jobs import request_cancel

        request_cancel(database, job_id)
        return {"job_id": job_id, "status": "CANCELLING"}

    @app.post("/api/jobs/{job_id}/pause")
    def pause_job(
        job_id: Annotated[int, ApiPath(ge=1)], x_csrf_token: str | None = Header(default=None)
    ):
        guard(x_csrf_token)
        from ..jobs import request_pause

        request_pause(database, job_id)
        return {"job_id": job_id, "status": "PAUSING"}

    @app.get("/api/manifests/{session_id}")
    def api_manifest(session_id: int):
        session = reader.fetch_one(
            "SELECT id,status,analysis_snapshot_id FROM review_sessions WHERE id=?", (session_id,)
        )
        if not session:
            raise HTTPException(404, "review session not found")
        return {
            "session_id": session_id,
            "status": session["status"],
            "snapshot_id": session["analysis_snapshot_id"],
            "records": decision_manifest_records(session_id),
            "movement": "CLI only",
            "dry_run_command": f"housekeeper validate-manifest workspace/manifests/session-{session_id}.jsonl && housekeeper move-to-review workspace/manifests/session-{session_id}.jsonl REVIEW_ROOT --dry-run",
        }

    @app.post("/api/manifests/{session_id}/export")
    def export_manifest(
        session_id: Annotated[int, ApiPath(ge=1)], x_csrf_token: str | None = Header(default=None)
    ):
        guard(x_csrf_token)
        from fastapi.responses import Response

        from ..review.decisions import export_snapshot, validate_session

        errors = validate_session(database, session_id)
        if errors:
            raise HTTPException(409, "; ".join(errors))
        body = "".join(
            json.dumps(record, sort_keys=True) + "\n"
            for record in decision_manifest_records(session_id)
        )
        manifest_hash = hashlib.sha256(body.encode()).hexdigest()
        export_snapshot(
            database,
            session_id,
            {"manifest_hash": manifest_hash, "format": "jsonl", "generated_by": "dashboard"},
        )
        database.connect().execute(
            "UPDATE review_sessions SET status='EXPORTED',updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (session_id,),
        )
        database.connect().commit()
        return Response(
            body,
            media_type="application/x-ndjson",
            headers={
                "Content-Disposition": f'attachment; filename="housekeeper-session-{session_id}.jsonl"'
            },
        )

    @app.get("/api/graph/projection")
    def graph(
        projection_type: str = "universe",
        root_type: str | None = None,
        root_id: int | None = Query(None, ge=1),
        depth: int = Query(1, ge=1, le=5),
        max_nodes: int | None = Query(None, ge=1, le=hard_nodes),
        max_edges: int | None = Query(None, ge=1, le=hard_edges),
        minimum_confidence: float | None = Query(None, ge=0, le=1),
        aggregation_level: str = "auto",
        include_types: tuple[str, ...] = Query(()),
        exclude_types: tuple[str, ...] = Query(()),
    ):
        try:
            return build_projection(
                database,
                projection_type,
                root_id,
                root_type,
                depth,
                max_nodes,
                max_edges,
                minimum_confidence,
                aggregation_level,
                include_types,
                exclude_types,
                config,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/graph/children")
    def graph_children(
        node: str | None = Query(None, min_length=1, max_length=64),
        limit: int = Query(150, ge=1, le=hard_nodes),
    ):
        """One level of the lazy folder explorer: roots when ``node`` is absent, else children."""
        from ..graph.explorer import build_explorer

        try:
            return build_explorer(database, node, limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/treemap/children")
    def treemap_children(
        node: str | None = Query(None, min_length=1, max_length=64),
        limit: int = Query(80, ge=1, le=hard_nodes),
    ):
        """One level of the treemap: the same lazy contract as the graph, plus size aggregates."""
        from ..graph.explorer import build_treemap

        try:
            return build_treemap(reader, node, limit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/treemap", response_class=HTMLResponse)
    def treemap_page():
        version = (static_dir / "treemap.js").stat().st_mtime_ns
        return template_page(
            "Space treemap",
            "treemap.html",
            scripts=f"<script defer src='/static/treemap.js?v={version}'></script>",
            active_path="treemap",
        )

    @app.get("/api/csrf")
    def csrf():
        return {"token": csrf_token}

    return app
