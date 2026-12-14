"""Server-side gate for the ``/control/retry`` endpoint.

``DashboardService.validate_scan_retry`` decides, before the runner is ever touched, whether a
job_id names something this endpoint is allowed to resume: a stopped, un-superseded top-level
scan/quickstart of a source. Everything else — the wrong job type, a later successful run of the
same source, a missing or malformed scope, a job that does not exist — is refused. These tests
pin that rule and the 422 it produces at the HTTP surface.
"""

import json

import pytest

from housekeeper.dashboard.services import DashboardService


def _insert_job(database, job_type, status, scope_json, parent_job_id=None):
    database.execute(
        "INSERT INTO jobs(job_type,status,scope_json,parent_job_id,started_at) "
        "VALUES(?,?,?,?,CURRENT_TIMESTAMP)",
        (job_type, status, scope_json, parent_job_id),
    )
    database.connect().commit()
    return int(database.fetch_one("SELECT last_insert_rowid() AS id")["id"])


def _scope(path="/data/src"):
    return json.dumps({"source_root": path})


# --------------------------------------------------------------------------- service gate


def test_accepts_a_stopped_top_level_scan(database):
    svc = DashboardService(database)
    for job_type in ("SCAN", "QUICKSTART"):
        job_id = _insert_job(database, job_type, "INTERRUPTED", _scope())
        assert svc.validate_scan_retry(job_id) is True


def test_accepts_every_resumable_stopped_state(database):
    svc = DashboardService(database)
    for state in ("PAUSED", "CANCELLED", "FAILED", "INTERRUPTED"):
        job_id = _insert_job(database, "QUICKSTART", state, _scope())
        assert svc.validate_scan_retry(job_id) is True


def test_rejects_nonexistent_job(database):
    assert DashboardService(database).validate_scan_retry(99999) is False


def test_rejects_a_running_or_completed_job(database):
    svc = DashboardService(database)
    for state in ("RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS"):
        job_id = _insert_job(database, "QUICKSTART", state, _scope())
        assert svc.validate_scan_retry(job_id) is False


def test_rejects_unrelated_operations(database):
    """Analyse/classify/report jobs are not source-scoped and must never be resumed here."""
    svc = DashboardService(database)
    for job_type in ("ANALYSE_ALL", "CLASSIFICATION", "REPORT_GENERATION", "PURGE"):
        job_id = _insert_job(database, job_type, "FAILED", _scope())
        assert svc.validate_scan_retry(job_id) is False


def test_rejects_a_child_job(database):
    """Only top-level jobs are resumable; a stage/child row is not a pipeline."""
    svc = DashboardService(database)
    parent = _insert_job(database, "QUICKSTART", "COMPLETED", _scope())
    child = _insert_job(database, "SCAN", "FAILED", _scope(), parent_job_id=parent)
    assert svc.validate_scan_retry(child) is False


def test_rejects_malformed_or_sourceless_scope(database):
    """Scope must parse to an object naming a non-empty source_root; anything else is refused."""
    svc = DashboardService(database)
    for scope in ("{not valid json", "null", "[1, 2, 3]", "{}", json.dumps({"source_root": ""})):
        job_id = _insert_job(database, "QUICKSTART", "FAILED", scope)
        assert svc.validate_scan_retry(job_id) is False


def test_rejects_a_superseded_retry(database):
    """A later successful run for the same source withdraws the stale job from retry."""
    svc = DashboardService(database)
    stale = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope())
    _insert_job(database, "QUICKSTART", "COMPLETED", _scope())
    assert svc.validate_scan_retry(stale) is False


def test_supersession_survives_a_flood_of_unrelated_later_jobs(database):
    """The supersession check is uncapped: >200 unrelated later jobs must not hide the winner."""
    svc = DashboardService(database)
    stale = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope())
    _insert_job(database, "QUICKSTART", "COMPLETED", _scope())
    for _ in range(205):
        _insert_job(database, "QUICKSTART", "COMPLETED", _scope("/data/other"))
    assert svc.validate_scan_retry(stale) is False


def test_a_later_success_for_a_different_source_does_not_supersede(database):
    svc = DashboardService(database)
    job_id = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope("/data/src"))
    _insert_job(database, "QUICKSTART", "COMPLETED", _scope("/data/elsewhere"))
    assert svc.validate_scan_retry(job_id) is True


def test_malformed_later_scope_does_not_crash_supersession(database):
    svc = DashboardService(database)
    job_id = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope())
    _insert_job(database, "QUICKSTART", "COMPLETED", "{not valid json")
    _insert_job(database, "QUICKSTART", "COMPLETED", "null")
    assert svc.validate_scan_retry(job_id) is True


# --------------------------------------------------------------------------- HTTP surface


@pytest.fixture
def operational_client(config, database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    with TestClient(create_app(database, config=config)) as client:
        yield client


def _csrf(client):
    return client.get("/api/csrf").json()["token"]


def test_endpoint_rejects_malformed_scope_with_422(operational_client, database):
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    job_id = _insert_job(database, "QUICKSTART", "INTERRUPTED", "{not valid json")
    assert (
        client.post("/control/retry", data={"job_id": job_id}, headers=headers).status_code == 422
    )


def test_endpoint_rejects_unrelated_operation_with_422(operational_client, database):
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    job_id = _insert_job(database, "ANALYSE_ALL", "FAILED", _scope())
    assert (
        client.post("/control/retry", data={"job_id": job_id}, headers=headers).status_code == 422
    )


def test_endpoint_rejects_a_stale_superseded_post_with_422(operational_client, database):
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    stale = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope())
    _insert_job(database, "QUICKSTART", "COMPLETED", _scope())
    assert client.post("/control/retry", data={"job_id": stale}, headers=headers).status_code == 422


def test_endpoint_accepts_a_valid_legacy_scan_post(operational_client, database, fixture_root):
    """A stopped quickstart of a real source resumes even though the source is not yet indexed."""
    client = operational_client
    headers = {"X-CSRF-Token": _csrf(client)}
    job_id = _insert_job(database, "QUICKSTART", "INTERRUPTED", _scope(str(fixture_root)))
    response = client.post("/control/retry", data={"job_id": job_id}, headers=headers)
    assert response.status_code == 200
    assert response.headers.get("HX-Trigger") == "job-started"
