"""Source-bound wizard: a selected completed run scopes preview and apply; legacy stays whole-inventory."""

from __future__ import annotations

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.canonical.roles import assign_canonical_roles
from housekeeper.policies import classify_all_entries
from housekeeper.review.decisions import create_session
from housekeeper.review.wizard import apply_rule, preview
from housekeeper.scanner import DriveScanner


@pytest.fixture
def two_sources(config, database, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for folder in (a / "Originals", a / "Backup", b):
        folder.mkdir(parents=True)
    for name in ("one", "two"):  # groups wholly inside source A
        for sub in ("Originals", "Backup"):
            (a / sub / f"{name}.txt").write_text(f"inside A {name}", encoding="utf-8")
    (a / "Originals" / "shared.txt").write_text("shared across sources", encoding="utf-8")
    (b / "shared.txt").write_text("shared across sources", encoding="utf-8")
    DriveScanner(database, config).scan(a, incremental=False)
    run_a = database.fetch_one("SELECT MAX(id) id FROM scan_runs")["id"]
    DriveScanner(database, config).scan(b, incremental=False)
    run_exact_duplicate_analysis(database, config)
    assign_canonical_roles(database)
    classify_all_entries(database, config)
    return database, config, a, int(run_a), create_session(database, "scoped")


def test_create_and_reopen_source_basket(two_sources):
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app
    from housekeeper.review.decisions import record_decision

    db, config, _, run, _ = two_sources
    client = TestClient(create_app(db, config=config))
    response = client.post("/basket/create", data={"name": "A only", "run_id": run},
                           headers={"X-CSRF-Token": client.get("/api/csrf").json()["token"]})
    sid = db.fetch_one("SELECT id FROM review_sessions WHERE name='A only'")["id"]
    assert response.headers["HX-Redirect"] == f"/wizard?session_id={sid}&run_id={run}"
    assert f"session_id={sid}&amp;run_id={run}" in client.get(f"/basket?session_id={sid}").text
    with pytest.raises(ValueError, match="basket"):
        preview(db, "keep-canonical", session_id=sid)
    outside = db.fetch_one("SELECT id FROM current_entries WHERE scan_run_id<>?", (run,))["id"]
    with pytest.raises(ValueError, match="outside"):
        record_decision(db, sid, "ENTRY", outside, "MARK_KEEP")
    entry = db.fetch_one("SELECT id FROM current_entries WHERE scan_run_id=? AND entry_type='file'", (run,))["id"]
    for choice in ("MARK_KEEP", "DEFER", "MARK_KEEP", "DEFER"):
        record_decision(db, sid, "ENTRY", entry, choice)
    assert db.fetch_one("SELECT COUNT(*) n FROM review_decision_history WHERE review_session_id=?", (sid,))["n"] == 4


def test_scoped_preview_excludes_cross_source_groups(two_sources):
    database, _c, _a, run_a, session = two_sources
    plan = preview(database, "keep-canonical", session_id=session, run_id=run_a)
    assert plan["run_id"] == run_a and plan["source_name"]
    reasons = [g["skipped"] for g in plan["groups"] if g["skipped"]]
    assert any("another source" in r for r in reasons)
    assert plan["counts"]["actionable_groups"] == 2
    for group in plan["groups"]:
        if not group["skipped"]:
            assert all("shared" not in m["relative_path"] for m in group["approve"])
    # legacy (no run) still sees the cross-source group as actionable and is unchanged in shape
    legacy = preview(database, "keep-canonical", session_id=session)
    assert legacy["run_id"] is None and legacy["counts"]["groups"] == 3


def test_stale_run_is_refused(two_sources):
    database, _c, _a, run_a, session = two_sources
    with pytest.raises(ValueError, match="latest completed scan"):
        preview(database, "keep-canonical", run_id=run_a + 999)
    with pytest.raises(ValueError, match="latest completed scan"):
        apply_rule(database, session, "keep-canonical", run_id=run_a + 999)


def test_offline_keeper_skips_group_and_apply_writes_only_scoped(two_sources):
    database, _c, _root, run_a, session = two_sources
    plan = preview(database, "keep-canonical", session_id=session, run_id=run_a)
    keepers = {g["group_id"]: g["keeper"] for g in plan["groups"] if g["keeper"]}
    victim = next(iter(keepers.values()))
    from pathlib import Path

    Path(victim["absolute_path"]).unlink()  # keeper vanishes (offline / removed)
    plan = preview(database, "keep-canonical", session_id=session, run_id=run_a)
    assert plan["counts"]["actionable_groups"] == 1
    assert any("keeper is not available" in (g["skipped"] or "") for g in plan["groups"])
    done = apply_rule(
        database, session, "keep-canonical", run_id=run_a, expected_fingerprint=plan["fingerprint"]
    )
    assert done["kept"] == 1 and done["run_id"] == run_a
    # the fingerprint is bound to the run: a legacy digest cannot confirm a scoped apply
    legacy = preview(database, "keep-canonical", session_id=session)
    with pytest.raises(ValueError, match="out of date"):
        apply_rule(
            database, session, "keep-canonical", run_id=run_a, expected_fingerprint=legacy["fingerprint"]
        )


def test_endpoints_keep_scope_across_pagination_and_legacy_works(two_sources):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    database, config, _a, run_a, session = two_sources
    client = TestClient(create_app(database, config=config))
    token = client.get("/api/csrf").json()["token"]

    page = client.get(f"/wizard?run_id={run_a}&session_id={session}").text
    assert f'value="{run_a}" selected' in page and "All sources" in page

    url = f"/fragments/wizard/preview?session_id={session}&rule=keep-canonical&limit=1&run_id={run_a}"
    html = client.get(url).text
    assert 'name="run_id"' in html and f'value="{run_a}"' in html  # next-page form keeps scope
    assert "only (scan #" in html

    legacy = client.get(f"/fragments/wizard/preview?session_id={session}&rule=keep-canonical&run_id=")
    assert legacy.status_code == 200 and "whole inventory" in legacy.text

    fingerprint = preview(database, "keep-canonical", session_id=session, run_id=run_a)["fingerprint"]
    applied = client.post(
        "/fragments/wizard/apply",
        data={"session_id": session, "rule": "keep-canonical", "run_id": run_a,
              "fingerprint": fingerprint, "limit": 50},
        headers={"X-CSRF-Token": token},
    )
    assert applied.status_code == 200 and "Applied keep-canonical" in applied.text
    stale = client.post(
        "/fragments/wizard/apply",
        data={"session_id": session, "rule": "keep-canonical", "run_id": run_a + 999,
              "fingerprint": fingerprint},
        headers={"X-CSRF-Token": token},
    )
    assert stale.status_code == 422
