"""The dashboard Inventory control dispatches an inventory-only scan, not the full pipeline.

The Inventory button used to post to ``/control/scan`` (the full quickstart), so clicking it
silently pulled in content hashing and every analyser. These tests pin the split: ``/control/inventory``
indexes metadata and stops, while ``/control/scan`` keeps the full scan-and-analyse pipeline.
"""

import time

import pytest

from housekeeper.dashboard.runner import OperationRunner
from housekeeper.database import Database


def _wait_idle(runner, timeout=15):
    deadline = time.monotonic() + timeout
    while runner.status()["state"] == "running":
        if time.monotonic() > deadline:
            raise TimeoutError("operation did not finish in time")
        time.sleep(0.02)


def _wait_idle_via_http(client, timeout=15):
    deadline = time.monotonic() + timeout
    while "running" in client.get("/fragments/control").text:
        if time.monotonic() > deadline:
            raise TimeoutError("operation did not finish in time")
        time.sleep(0.05)


def _counts(config):
    db = Database(config.database_path)
    db.initialize()
    try:
        return {
            "entries": db.fetch_one(
                "SELECT COUNT(*) n FROM filesystem_entries"
            )["n"],
            "content_objects": db.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"],
            "classifications": db.fetch_one("SELECT COUNT(*) n FROM classifications")["n"],
            "duplicate_groups": db.fetch_one(
                "SELECT COUNT(*) n FROM exact_duplicate_groups"
            )["n"],
            "job_types": [
                row["job_type"]
                for row in db.fetch_all("SELECT job_type FROM jobs ORDER BY id")
            ],
        }
    finally:
        db.close()


def test_inventory_operation_indexes_without_any_analysis(config, fixture_root):
    runner = OperationRunner(config)
    assert runner.submit("inventory", source=str(fixture_root)) == "accepted"
    _wait_idle(runner)
    assert runner.status()["state"] == "idle"

    counts = _counts(config)
    # The drive was really indexed...
    assert counts["entries"] > 0
    # ...but nothing was hashed, classified, or analysed — inventory is metadata only.
    assert counts["content_objects"] == 0
    assert counts["classifications"] == 0
    assert counts["duplicate_groups"] == 0
    # The only recorded job is the scan itself (no QUICKSTART, no analyser children).
    assert set(counts["job_types"]) == {"SCAN"}


def test_inventory_scan_job_completes_and_records_its_source(config, fixture_root):
    runner = OperationRunner(config)
    assert runner.submit("inventory", source=str(fixture_root)) == "accepted"
    _wait_idle(runner)
    db = Database(config.database_path)
    db.initialize()
    try:
        row = db.fetch_one(
            "SELECT status,scope_json,parent_job_id FROM jobs WHERE job_type='SCAN'"
        )
        assert row["status"] == "COMPLETED"
        assert row["parent_job_id"] is None  # a standalone, resumable root
        assert str(fixture_root) in row["scope_json"]
    finally:
        db.close()


def test_quickstart_still_runs_the_full_pipeline(config, fixture_root):
    runner = OperationRunner(config)
    assert runner.submit("quickstart", source=str(fixture_root)) == "accepted"
    _wait_idle(runner)
    assert runner.status()["state"] == "idle"
    counts = _counts(config)
    assert counts["entries"] > 0
    # Full pipeline hashes and classifies, so these are populated where inventory left them empty.
    assert counts["content_objects"] > 0
    assert counts["classifications"] > 0
    assert "QUICKSTART" in counts["job_types"]


@pytest.fixture
def operational_client(config, database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    return TestClient(create_app(database, config=config))


def _csrf(client):
    return client.get("/api/csrf").json()["token"]


def test_control_inventory_endpoint_validates_and_requires_csrf(operational_client, tmp_path):
    client = operational_client
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_text("hello", encoding="utf-8")

    # No CSRF header -> 403, before any validation of the form body.
    assert client.post("/control/inventory", data={"path": str(source)}).status_code == 403

    headers = {"X-CSRF-Token": _csrf(client)}

    missing = tmp_path / "does-not-exist"
    assert (
        client.post("/control/inventory", data={"path": str(missing)}, headers=headers).status_code
        == 422
    )

    a_file = tmp_path / "file.txt"
    a_file.write_text("x", encoding="utf-8")
    assert (
        client.post("/control/inventory", data={"path": str(a_file)}, headers=headers).status_code
        == 422
    )

    response = client.post("/control/inventory", data={"path": str(source)}, headers=headers)
    assert response.status_code == 200
    _wait_idle_via_http(client)


def test_idle_control_fragment_has_no_running_substring(operational_client):
    """The idle poll (``_wait_idle_via_http``) keys off the literal 'running'; static help must not
    contain it or the poll would never settle."""
    client = operational_client
    assert "running" not in client.get("/fragments/control").text


def test_control_inventory_absent_under_read_only(config, database):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    client = TestClient(create_app(database, read_only=True, config=config))
    headers = {"X-CSRF-Token": client.get("/api/csrf").json()["token"]}
    assert client.post("/control/inventory", data={"path": "/"}, headers=headers).status_code == 404
