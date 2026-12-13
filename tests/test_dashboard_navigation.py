"""Focused contracts for the redesigned dashboard navigation, breadcrumbs, badges, and overview journey."""

from __future__ import annotations

import pytest

from housekeeper.jobs import create_job, update_job

pytest.importorskip("fastapi")
pytest.importorskip("httpx")


def _client(database, *, config=None, read_only: bool = False):
    from fastapi.testclient import TestClient

    from housekeeper.dashboard.app import create_app

    return TestClient(create_app(database, read_only=read_only, config=config))


def _seed_basic_scan(database, *, with_duplicates: bool = False, classification: str | None = None):
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/drive','drive','COMPLETE')"
    )
    conn.execute(
        "INSERT INTO filesystem_entries(id,scan_run_id,source_root,absolute_path,relative_path,"
        "name,suffix,entry_type,size_bytes,modified_at) VALUES"
        "(1,1,'/drive','/drive/a.bin','a.bin','a.bin','.bin','file',5000,1721642400),"
        "(2,1,'/drive','/drive/b.bin','b.bin','b.bin','.bin','file',5000,1721642400)"
    )
    if with_duplicates:
        conn.execute(
            "INSERT INTO exact_duplicate_groups(id,full_hash,size_bytes,member_count,canonical_entry_id) "
            "VALUES(1,'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',5000,2,1)"
        )
        conn.execute(
            "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) "
            "VALUES(1,1,1,1),(1,2,0,1)"
        )
    if classification is not None:
        conn.execute(
            "INSERT INTO classifications(entry_id,classification,confidence) VALUES(2,?,0.9)",
            (classification,),
        )
    database.refresh_current_inventory_views()
    conn.commit()


def test_primary_navigation_structure_and_discoverability(config, database) -> None:
    client = _client(database, config=config)
    html = client.get("/").text

    # Primary desktop nav items + accent Scan & analyse CTA when runner is enabled.
    for label in (
        "Overview",
        "Find savings",
        "Review",
        "Explore",
        "Activity",
        "More",
        "Scan &amp; analyse",
    ):
        assert label in html

    assert 'class="nav-link nav-cta" href="/control"' in html
    assert 'href="/" aria-current="page"' in html

    # Guided duplicate review leads Find savings, followed by All duplicate groups, with
    # advanced duplicates and chunk overlap inside expandable Advanced options.
    assert html.index('href="/wizard"') < html.index('href="/duplicates"')
    assert 'class="nav-advanced"' in html
    assert "Advanced options" in html
    assert html.index("Advanced options") < html.index('href="/advanced-duplicates"')
    assert html.index("Advanced options") < html.index('href="/chunk-overlap"')

    # Explore includes all 9 expected destinations.
    for path in (
        "/documents",
        "/images",
        "/projects",
        "/events",
        "/derivations",
        "/backups",
        "/record-series",
        "/preservation",
        "/treemap",
    ):
        assert f'href="{path}"' in html

    # More includes coverage, graph, learning, manifests, and diagnostics.
    for path in (
        "/coverage",
        "/graph",
        "/learning",
        "/manifests",
        "/activity?view=stages",
        "/review?classification=ERROR",
    ):
        assert f'href="{path}"' in html

    # Progressive mobile drawer markup + native <details> dropdowns usable without JS.
    assert 'class="nav-drawer-toggle"' in html
    assert 'aria-controls="primary-nav"' in html
    assert 'class="nav-drawer-close"' in html
    assert 'id="nav-backdrop"' in html
    assert 'data-nav-dropdown="find-savings"' in html
    assert 'data-nav-dropdown="explore"' in html
    assert 'data-nav-dropdown="more"' in html


def test_scan_and_analyse_cta_omitted_in_read_only_and_without_config(config, database) -> None:
    read_only_html = _client(database, config=config, read_only=True).get("/").text
    assert 'href="/control"' not in read_only_html
    assert "Read-only" in read_only_html

    no_config_html = _client(database, config=None, read_only=False).get("/").text
    assert 'href="/control"' not in no_config_html


def test_active_item_group_highlights_and_detail_breadcrumbs(config, database) -> None:
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/drive','drive','COMPLETE')"
    )
    conn.execute(
        "INSERT INTO filesystem_entries(id,scan_run_id,source_root,absolute_path,relative_path,"
        "name,suffix,entry_type,size_bytes,modified_at) VALUES"
        "(1,1,'/drive','/drive/img1.jpg','img1.jpg','img1.jpg','.jpg','file',1000,1721642400),"
        "(2,1,'/drive','/drive/img2.jpg','img2.jpg','img2.jpg','.jpg','file',1000,1721642500),"
        "(3,1,'/drive','/drive/DirA','DirA','DirA','','directory',0,1721642400),"
        "(4,1,'/drive','/drive/DirB','DirB','DirB','','directory',0,1721642400)"
    )
    conn.execute(
        "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) VALUES"
        "(1,'sha256','1111111111111111111111111111111111111111111111111111111111111111',1000),"
        "(2,'sha256','2222222222222222222222222222222222222222222222222222222222222222',1000)"
    )
    conn.execute(
        "INSERT INTO entry_content_links(entry_id,content_object_id,link_status) "
        "VALUES(1,1,'VERIFIED'),(2,2,'VERIFIED')"
    )
    conn.execute(
        "INSERT INTO relationship_groups(id,group_type,group_key,relationship_version) "
        "VALUES(1,'IMAGE_SIMILARITY','abcd','1')"
    )
    conn.execute(
        "INSERT INTO relationship_group_members(group_id,content_object_id) VALUES(1,1),(1,2)"
    )
    conn.execute(
        "INSERT INTO relationships(id,source_type,source_id,target_type,target_id,"
        "relationship_type,confidence,relationship_version) "
        "VALUES(1,'DIRECTORY',3,'DIRECTORY',4,'MOSTLY_CONTAINED_IN',0.95,'1')"
    )
    conn.execute(
        "INSERT INTO content_relationships(id,source_type,source_id,target_type,target_id,"
        "relationship_type,evidence_tier,confidence,algorithm,algorithm_version,status) "
        "VALUES(1,'CONTENT_OBJECT',1,'CONTENT_OBJECT',2,'LIKELY_DERIVED_FROM','TIER_6',0.8,'test','1','ACTIVE')"
    )
    database.refresh_current_inventory_views()
    conn.commit()

    client = _client(database, config=config)

    wizard_html = client.get("/wizard").text
    assert 'href="/wizard" aria-current="page"' in wizard_html
    assert 'class="nav-trigger is-active-group" data-active-group="true"' in wizard_html
    assert '<details class="nav-advanced" open>' not in wizard_html

    adv_html = client.get("/advanced-duplicates").text
    assert 'href="/advanced-duplicates" aria-current="page"' in adv_html
    assert '<details class="nav-advanced" open>' in adv_html
    assert 'aria-label="Breadcrumb"' in adv_html
    assert "Advanced duplicates" in adv_html

    image_detail = client.get("/images/1").text
    assert 'href="/images" aria-current="page"' in image_detail
    assert 'data-nav-dropdown="explore"' in image_detail
    assert 'class="nav-dropdown nav-dropdown--start is-active-group" data-nav-dropdown="explore"' in image_detail
    assert 'aria-label="Breadcrumb"' in image_detail
    assert "Group #1" in image_detail

    backup_detail = client.get("/backups/1").text
    assert 'href="/backups" aria-current="page"' in backup_detail
    assert 'aria-label="Breadcrumb"' in backup_detail
    assert "Comparison #1" in backup_detail

    derivation_detail = client.get("/derivations/1").text
    assert 'href="/derivations" aria-current="page"' in derivation_detail
    assert 'aria-label="Breadcrumb"' in derivation_detail
    assert "Content object #1" in derivation_detail

    review_html = client.get("/review").text
    assert 'href="/review" aria-current="page"' in review_html
    assert 'href="/manifests"' in review_html
    assert "CLI" in review_html

    manifests_html = client.get("/manifests").text
    assert 'href="/manifests" aria-current="page"' in manifests_html
    assert 'class="nav-dropdown nav-dropdown--end is-active-group" data-nav-dropdown="more"' in manifests_html
    assert 'aria-label="Breadcrumb"' in manifests_html


def test_overview_journey_distinguishes_workflow_states_without_redirect(config, database) -> None:
    # 1. Fresh database (no scan yet)
    client = _client(database, config=config)
    fresh = client.get("/")
    assert fresh.status_code == 200
    assert 'data-journey-state="fresh"' in fresh.text
    assert "Not scanned yet" in fresh.text
    assert "Not yet estimated" in fresh.text
    assert 'class="hero-card card card--ok" href="/duplicates"' in fresh.text
    assert 'href="/control"' in fresh.text
    for step_label in ("Scan", "Analyse", "Find savings", "Review", "Move via CLI"):
        assert step_label in fresh.text
    assert "All steps" in fresh.text

    # Read-only fresh view never links /control and gives CLI guidance instead.
    ro_fresh = _client(database, config=config, read_only=True).get("/").text
    assert 'data-journey-state="fresh"' in ro_fresh
    assert 'href="/control"' not in ro_fresh
    assert "housekeeper scan" in ro_fresh

    # 2. Running operation
    running_job = create_job(database, "SCAN")
    update_job(database, running_job, "RUNNING")
    running_html = _client(database, config=config).get("/").text
    assert 'data-journey-state="running"' in running_html
    assert "Operation running" in running_html
    assert 'href="/activity"' in running_html

    # 3. Stale summaries (job completed after summaries, or before summaries computed)
    update_job(database, running_job, "COMPLETED")
    database.connect().execute(
        "UPDATE jobs SET completed_at='2099-01-01 00:00:00' WHERE id=?", (running_job,)
    )
    database.connect().commit()
    stale_html = _client(database, config=config).get("/").text
    assert 'data-journey-state="stale"' in stale_html
    assert "Summaries out of date" in stale_html

    # Clear the future-dated job so refreshed summaries are current for the remaining states.
    database.connect().execute("DELETE FROM jobs")
    database.connect().commit()

    # 4. Scan done, not analysed (even with an unrelated completed job in history)
    _seed_basic_scan(database, with_duplicates=False, classification=None)
    unrelated_job = create_job(database, "ANALYSE")
    update_job(database, unrelated_job, "COMPLETED")
    database.connect().execute(
        "UPDATE jobs SET completed_at='2000-01-01 00:00:00', updated_at='2000-01-01 00:00:00' WHERE id=?",
        (unrelated_job,),
    )
    database.connect().commit()
    database.refresh_materialized_summaries()
    scan_only = _client(database, config=config).get("/").text
    assert 'data-journey-state="scan_only"' in scan_only
    assert "Scanned · not analysed" in scan_only
    assert "Not yet estimated" in scan_only

    # 5. Analysed with no actionable results (classified KEEP, zero duplicates)
    database.connect().execute(
        "INSERT INTO classifications(entry_id,classification,confidence) VALUES(1,'KEEP',0.9)"
    )
    database.connect().commit()
    database.refresh_materialized_summaries()
    no_results = _client(database, config=config).get("/").text
    assert 'data-journey-state="no_results"' in no_results
    assert "Analysed · no issues" in no_results
    assert "Not yet estimated" not in no_results

    # 6. Savings found (duplicates ready to triage)
    database.connect().execute(
        "INSERT INTO exact_duplicate_groups(id,full_hash,size_bytes,member_count,canonical_entry_id) "
        "VALUES(1,'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',5000,2,1)"
    )
    database.connect().execute(
        "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) "
        "VALUES(1,1,1,1),(1,2,0,1)"
    )
    database.refresh_current_inventory_views()
    database.connect().commit()
    database.refresh_materialized_summaries()
    results_html = _client(database, config=config).get("/").text
    assert 'data-journey-state="results"' in results_html
    assert "Savings found" in results_html
    assert 'href="/wizard"' in results_html

    # Historical/archived approvals must not trigger the active approvals CTA.
    database.connect().execute("INSERT INTO review_sessions(id,name,status) VALUES(99,'Old','EXPORTED')")
    database.connect().execute(
        "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current,stale) "
        "VALUES(99,'ENTRY',2,'APPROVE_FOR_REVIEW',1,0)"
    )
    database.connect().commit()
    still_results = _client(database, config=config).get("/").text
    assert 'data-journey-state="results"' in still_results
    assert "Approvals ready for CLI" not in still_results

    # 7. Approvals recorded -> Review / Move via CLI guidance explains CLI-only movement
    database.connect().execute("INSERT INTO review_sessions(id,name,status) VALUES(1,'S','OPEN')")
    database.connect().execute(
        "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current,stale) "
        "VALUES(1,'ENTRY',2,'APPROVE_FOR_REVIEW',1,0)"
    )
    database.connect().commit()
    review_html = _client(database, config=config).get("/").text
    assert 'data-journey-state="review"' in review_html
    assert "Approvals ready for CLI" in review_html
    assert 'href="/manifests"' in review_html
    assert "validate-manifest" in review_html
    assert "move-to-review" in review_html


def test_nav_badges_use_cached_metrics_skip_unverifiable_and_skip_overview(
    config, database, monkeypatch
) -> None:
    from housekeeper.dashboard.services import DashboardService

    # Non-overview pages must never call the heavy overview service just to render nav badges.
    def fail_overview(self):
        raise AssertionError("DashboardService.overview() must not be called on non-overview pages")

    monkeypatch.setattr(DashboardService, "overview", fail_overview)

    client = _client(database, config=config)
    # Fresh DB: no cached metrics -> no nav badges rendered.
    empty_review = client.get("/review")
    assert empty_review.status_code == 200
    assert 'class="nav-badge' not in empty_review.text
    assert client.get("/documents").status_code == 200

    # Materialized current summaries with duplicates + pending review candidate -> both badges show.
    _seed_basic_scan(database, with_duplicates=True, classification="REVIEW_SAFE")
    database.refresh_materialized_summaries()
    with_badges = client.get("/documents").text
    assert 'class="nav-badge nav-badge--ok"' in with_badges
    assert "5.0 KB" in with_badges
    assert 'class="nav-badge nav-badge--neutral"' in with_badges

    # Once an entry decision exists, pending review count is unverifiable without a full join -> skipped.
    database.connect().execute("INSERT INTO review_sessions(id,name,status) VALUES(1,'S','OPEN')")
    database.connect().execute(
        "INSERT INTO review_decisions(review_session_id,target_type,target_id,decision,current,stale) "
        "VALUES(1,'ENTRY',2,'MARK_KEEP',1,0)"
    )
    database.connect().commit()
    after_decision = client.get("/documents").text
    assert 'class="nav-badge nav-badge--ok"' in after_decision
    assert 'class="nav-badge nav-badge--neutral"' not in after_decision

    # When summaries become stale, cached reclaimable badge is skipped too.
    completed = create_job(database, "SCAN")
    update_job(database, completed, "COMPLETED")
    database.connect().execute(
        "UPDATE jobs SET completed_at='2099-01-01 00:00:00' WHERE id=?", (completed,)
    )
    database.connect().commit()
    stale_nav = client.get("/documents").text
    assert 'class="nav-badge nav-badge--ok"' not in stale_nav

    # Live active top-level job still shows on Activity badge.
    running = create_job(database, "SCAN")
    update_job(database, running, "RUNNING")
    active_nav = client.get("/documents").text
    assert 'class="nav-badge nav-badge--active"' in active_nav
