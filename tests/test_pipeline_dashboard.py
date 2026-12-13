"""Pipeline control panel: the Inventory / Exact copies / Compare drives / Deep analysis actions.

These exercise the honest per-source status model (``DashboardService.pipeline_status``) and the
guarded, non-destructive control endpoints that drive real supported flows. Nothing here moves or
deletes anything — Inventory is a read-only scan, the other three are analysis passes over the
already-committed inventory, and the retry path is the runner's idempotent resume.
"""

import json
import time

import pytest

from housekeeper.dashboard.services import DashboardService
from housekeeper.database import Database
from housekeeper.scanner import DriveScanner


def _wait_idle(runner, timeout=20):
    deadline = time.monotonic() + timeout
    while runner.status()["state"] == "running":
        if time.monotonic() > deadline:
            raise TimeoutError("operation did not finish in time")
        time.sleep(0.02)


def _scan(database, config, root):
    DriveScanner(database, config).scan(root, incremental=False)
    database.refresh_materialized_summaries()


# --------------------------------------------------------------------------- service model


def test_pipeline_status_is_empty_before_any_scan(database):
    status = DashboardService(database).pipeline_status()
    assert status.sources == ()
    assert status.has_complete_scan is False
    assert status.logical_bytes == 0


def test_pipeline_status_reports_a_complete_generation(database, config, fixture_root):
    _scan(database, config, fixture_root)
    status = DashboardService(database).pipeline_status()

    assert status.has_complete_scan is True
    assert len(status.sources) == 1
    src = status.sources[0]
    assert src.complete is True
    assert src.provisional is False
    assert src.generation >= 1
    assert src.latest_status == "COMPLETE"
    assert src.bytes_scanned > 0
    assert src.outstanding_directories == 0
    # A completed run has a durable checkpoint to point at.
    assert src.completed_at is not None
    # Logical is the honest headline byte figure; reclaimable is an estimate (not guaranteed
    # savings) and can never exceed it. unique_content_bytes is deliberately not surfaced as a
    # "physical" figure.
    assert status.logical_bytes >= status.reclaimable_bytes >= 0
    assert not hasattr(status, "physical_bytes")
    # Duplicate accounting is reported as groups/paths/independent copies, straight from overview.
    assert status.independent_copies >= 0
    assert status.duplicate_paths >= status.independent_copies
    # A completed, current scan yields matching per-source evidence (not provisional/unknown).
    assert src.unverified_bytes is not None
    assert src.reused_files is not None
    # A first scan has no carried-forward (UNCHANGED) files.
    assert src.reused_files == 0


def _rescan_incremental(database, config, root):
    DriveScanner(database, config).scan(root, incremental=True)
    database.refresh_materialized_summaries()


def _analyse_exact_copies(database, config):
    from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis

    run_exact_duplicate_analysis(database, config)
    database.refresh_materialized_summaries()


def test_rescan_increments_the_generation(database, config, fixture_root):
    _scan(database, config, fixture_root)
    _scan(database, config, fixture_root)
    src = DashboardService(database).pipeline_status().sources[0]
    assert src.generation >= 2


def test_reuses_prior_evidence_tracks_materialised_verified_reuse(database, config, fixture_root):
    # A rescan on its own carries no *verified* content forward: without an analysis pass nothing
    # was hash-verified, so there is no reused evidence to point at. The generation count alone,
    # being >= 2, must never stand in for evidence that does not exist.
    _scan(database, config, fixture_root)
    _scan(database, config, fixture_root)
    src = DashboardService(database).pipeline_status().sources[0]
    assert src.generation >= 2
    assert src.reused_files == 0
    assert src.reuses_prior_evidence is False

    # Analyse (the "Exact copies" pass hash-verifies duplicate content), then rescan: the UNCHANGED
    # files carry their verified links forward, so now there is real materialised reuse to reflect.
    _analyse_exact_copies(database, config)
    _rescan_incremental(database, config, fixture_root)
    src = DashboardService(database).pipeline_status().sources[0]
    assert src.reused_files is not None and src.reused_files > 0
    assert src.reuses_prior_evidence is True


def _insert_job(database, job_type, status, scope_json):
    database.execute(
        "INSERT INTO jobs(job_type,status,scope_json,started_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",
        (job_type, status, scope_json),
    )
    database.connect().commit()


def test_retry_is_offered_for_a_stopped_source(database, config, fixture_root):
    _scan(database, config, fixture_root)
    path = DashboardService(database).pipeline_status().sources[0].mount_path
    _insert_job(database, "QUICKSTART", "INTERRUPTED", json.dumps({"source_root": path}))

    src = DashboardService(database).pipeline_status().sources[0]
    assert src.retry_job_id is not None
    assert src.retry_label == "QUICKSTART"


def test_retry_is_withheld_when_a_later_successful_job_superseded_it(database, config, fixture_root):
    _scan(database, config, fixture_root)
    path = DashboardService(database).pipeline_status().sources[0].mount_path
    scope = json.dumps({"source_root": path})
    # A stopped run, then a newer successful run for the same source: the stale job must not be
    # offered, or resuming it would redo work a later COMPLETED job already finished.
    _insert_job(database, "QUICKSTART", "INTERRUPTED", scope)
    _insert_job(database, "QUICKSTART", "COMPLETED", scope)

    src = DashboardService(database).pipeline_status().sources[0]
    assert src.retry_job_id is None


def test_malformed_scope_json_never_crashes_pipeline_status(database, config, fixture_root):
    _scan(database, config, fixture_root)
    # scope_json is NOT NULL, so these are all stored JSON text. A job whose scope is not valid
    # JSON, is the JSON literal ``null``, or is valid JSON that is not an object (so it has no
    # ``source_root`` key) must each be ignored, not raise.
    _insert_job(database, "QUICKSTART", "FAILED", "{not valid json")
    _insert_job(database, "QUICKSTART", "FAILED", "null")
    _insert_job(database, "QUICKSTART", "FAILED", "[1, 2, 3]")

    src = DashboardService(database).pipeline_status().sources[0]
    assert src.retry_job_id is None


def test_source_evidence_is_provisional_when_the_run_does_not_match(database, config, fixture_root):
    _scan(database, config, fixture_root)
    # Tamper the materialized evidence so its run_id no longer matches the current complete run.
    row = database.fetch_one(
        "SELECT value_json FROM materialized_summaries WHERE summary_key='sources'"
    )
    import json as _json

    data = _json.loads(row["value_json"])
    for entry in data.values():
        entry["run_id"] = (entry.get("run_id") or 0) + 999
    database.execute(
        "UPDATE materialized_summaries SET value_json=? WHERE summary_key='sources'",
        (_json.dumps(data),),
    )
    database.connect().commit()

    src = DashboardService(database).pipeline_status().sources[0]
    assert src.unverified_bytes is None
    assert src.reused_files is None


# --------------------------------------------------------------------------- HTTP surface


@pytest.fixture
def operational_client(config, database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    return TestClient(create_app(database, config=config))


def _csrf(client):
    return client.get("/api/csrf").json()["token"]


def test_control_page_offers_the_four_named_actions(operational_client):
    body = operational_client.get("/control").text
    # The control panel loads its body over htmx; the fragment is where the actions live.
    fragment = operational_client.get("/fragments/control").text
    combined = body + fragment
    assert "Inventory" in combined
    assert "Exact copies" in fragment
    assert "Compare drives" in fragment
    assert "Deep analysis" in fragment
    # Logical and the hard-link-honest reclaimable figure are spelled out; "physical" is not
    # claimed for the (hard-link-blind) unique-content byte total.
    assert "Logical" in fragment
    assert "reclaimable" in fragment
    assert "independent cop" in fragment


def test_analysis_actions_require_csrf(operational_client):
    client = operational_client
    for path in ("/control/exact-copies", "/control/compare-drives", "/control/deep-analysis"):
        assert client.post(path).status_code == 403


def test_analysis_actions_are_guarded_on_incomplete_evidence(operational_client):
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    # No completed scan yet: the actions refuse rather than analysing nothing.
    for path in ("/control/exact-copies", "/control/compare-drives", "/control/deep-analysis"):
        assert client.post(path, headers=headers).status_code == 409
    # The buttons render disabled in that state, too.
    assert "disabled" in client.get("/fragments/control").text


def test_analysis_actions_run_after_a_completed_inventory(config, database, fixture_root):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    runner_db = Database(config.database_path)
    runner_db.initialize()
    try:
        _scan(runner_db, config, fixture_root)
    finally:
        runner_db.close()

    client = TestClient(create_app(database, config=config))
    headers = {"X-CSRF-Token": _csrf(client)}
    response = client.post("/control/exact-copies", headers=headers)
    assert response.status_code == 200
    # Wake-the-poll trigger is emitted so the job list refreshes.
    assert response.headers.get("HX-Trigger") == "job-started"
    deadline = time.monotonic() + 20
    # Poll the real status signal (the rendered state), not the literal substring
    # "running" — the Inventory help text says "Re-running" and would never clear.
    while "<strong>running</strong>" in client.get("/fragments/control").text:
        if time.monotonic() > deadline:
            raise TimeoutError("analysis did not finish")
        time.sleep(0.05)
    # The background job reached a terminal, successful state.
    assert "<strong>error</strong>" not in client.get("/fragments/control").text


def test_retry_resumes_a_stopped_pipeline(config, database, fixture_root):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    # A previously interrupted inventory of this source, with nothing running now.
    database.execute(
        "INSERT INTO jobs(job_type,status,scope_json,started_at) "
        "VALUES('QUICKSTART','INTERRUPTED',?,CURRENT_TIMESTAMP)",
        (f'{{"source_root": "{fixture_root}"}}',),
    )
    database.connect().commit()

    client = TestClient(create_app(database, config=config))
    headers = {"X-CSRF-Token": _csrf(client)}
    response = client.post("/control/retry", data={"job_id": 1}, headers=headers)
    assert response.status_code == 200
    assert response.headers.get("HX-Trigger") == "job-started"
    deadline = time.monotonic() + 20
    # Poll the real status signal (the rendered state), not the literal substring
    # "running" — the Inventory help text says "Re-running" and would never clear.
    while "<strong>running</strong>" in client.get("/fragments/control").text:
        if time.monotonic() > deadline:
            raise TimeoutError("resume did not finish")
        time.sleep(0.05)
    # The resume finished without error and produced a durable inventory.
    assert "<strong>error</strong>" not in client.get("/fragments/control").text
    assert database.fetch_one("SELECT COUNT(*) n FROM filesystem_entries")["n"] > 0


def test_retry_rejects_an_unknown_job(operational_client):
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    assert client.post("/control/retry", data={"job_id": 99999}, headers=headers).status_code == 422


def test_pipeline_control_endpoints_absent_under_read_only(config, database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    client = TestClient(create_app(database, read_only=True, config=config))
    headers = {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}
    for path in ("/control/exact-copies", "/control/compare-drives", "/control/deep-analysis"):
        assert client.post(path, headers=headers).status_code == 404
    assert client.post("/control/retry", data={"job_id": 1}, headers=headers).status_code == 404
