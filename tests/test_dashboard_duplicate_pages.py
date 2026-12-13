"""Keyset pagination contracts for the dashboard /duplicates explorer (PR 3)."""

from __future__ import annotations

import base64
import html
import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.core import counters
from housekeeper.reports import duplicate_ranking as ranking
from housekeeper.scanner import DriveScanner

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from housekeeper.dashboard.app import create_app


def _group_ids_on_page(body: str) -> list[int]:
    return [int(gid) for gid in re.findall(r'hx-get="/fragments/duplicates/(\d+)"', body)]


def _link_href(body: str, label: str) -> str | None:
    match = re.search(rf'<a[^>]+href="([^"]+)"[^>]*>{re.escape(label)}</a>', body)
    return html.unescape(match.group(1)) if match else None


def _encode_raw_cursor(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _walk_pages(
    client: TestClient, *, sort: str = "reclaimable", limit: int = 2
) -> tuple[list[int], int]:
    """Follow 'Next groups' from page 1 to the end, asserting link invariants along the way."""
    seen: list[int] = []
    pages = 0
    url: str | None = f"/duplicates?sort={sort}&limit={limit}"
    while url is not None:
        response = client.get(url)
        assert response.status_code == 200
        body = response.text
        pages += 1
        page_ids = _group_ids_on_page(body)
        assert len(page_ids) <= limit
        seen.extend(page_ids)

        first_href = _link_href(body, "Back to first")
        next_href = _link_href(body, "Next groups")
        if pages == 1:
            assert first_href is None
        else:
            assert first_href is not None
            first_qs = parse_qs(urlparse(first_href).query)
            assert first_qs["sort"] == [sort]
            assert first_qs["limit"] == [str(limit)]
            assert "cursor" not in first_qs
        if next_href is not None:
            next_qs = parse_qs(urlparse(next_href).query)
            assert next_qs["sort"] == [sort]
            assert next_qs["limit"] == [str(limit)]
            assert "cursor" in next_qs and len(next_qs["cursor"][0]) > 0
        url = next_href
    return seen, pages


def _seed_corpus(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    # Create duplicate groups with ties in size, member_count, and reclaimable bytes.
    # Group A: 2 copies of 300 bytes -> reclaimable 300
    (root / "a1.bin").write_bytes(b"A" * 300)
    (root / "a2.bin").write_bytes(b"A" * 300)
    # Group B: 2 copies of 300 bytes -> reclaimable 300 (ties A on reclaimable & size & members)
    (root / "b1.bin").write_bytes(b"B" * 300)
    (root / "b2.bin").write_bytes(b"B" * 300)
    # Group C: 4 copies of 100 bytes -> reclaimable 300 (ties A & B on reclaimable, leads members)
    for i in range(4):
        (root / f"c{i}.bin").write_bytes(b"C" * 100)
    # Group D: 3 copies of 200 bytes -> reclaimable 400 (leads reclaimable)
    for i in range(3):
        (root / f"d{i}.bin").write_bytes(b"D" * 200)
    # Group E: 2 hard-linked copies of 500 bytes -> reclaimable 0, leads size
    (root / "e1.bin").write_bytes(b"E" * 500)
    os.link(root / "e1.bin", root / "e2.bin")
    # Group F: 3 copies of 150 bytes -> reclaimable 300 (ties A/B/C on reclaimable, D on members)
    for i in range(3):
        (root / f"f{i}.bin").write_bytes(b"F" * 150)


@pytest.fixture
def published_corpus(config, database, tmp_path):
    src = tmp_path / "src"
    _seed_corpus(src)
    DriveScanner(database, config).scan(src, incremental=False)
    run_exact_duplicate_analysis(database, config)
    return database, config, src


def test_saved_ranking_paging_is_read_only_and_uses_ranking_table(published_corpus) -> None:
    database, _config, _src = published_corpus
    state = ranking.build_ranking(database)
    expected = [
        int(r["id"])
        for r in ranking.page(database, state, limit=100)
    ]
    assert len(expected) == 6

    client = TestClient(create_app(database, read_only=True))
    with counters.recording(
        {
            "ranking_reads": "FROM duplicate_ranking",
            "live_view": "FROM current_exact_duplicate_groups",
            "offset": "OFFSET",
        }
    ) as counts:
        seen, pages = _walk_pages(client, sort="reclaimable", limit=2)

    assert seen == expected
    assert pages == 3
    assert counts["ranking_reads"] >= 3
    assert counts["live_view"] == 0
    assert counts["offset"] == 0
    # Saved ranking generation was not mutated by GET requests.
    after_state = ranking.current_state(database)
    assert after_state is not None
    assert after_state["generation"] == state["generation"]


@pytest.mark.parametrize("sort", ["reclaimable", "members", "size"])
def test_read_only_fallback_covers_all_sorts_without_writes_or_offset(
    published_corpus, sort: str
) -> None:
    database, _config, _src = published_corpus
    # No saved duplicate_ranking exists yet.
    assert ranking.current_state(database) is None

    order_sql = {
        "reclaimable": "size_bytes*(distinct_inode_count-1) DESC, full_hash ASC, id ASC",
        "members": "member_count DESC, id ASC",
        "size": "size_bytes DESC, id ASC",
    }[sort]
    expected = [
        int(r["id"])
        for r in database.fetch_all(
            f"SELECT id FROM current_exact_duplicate_groups ORDER BY {order_sql}"
        )
    ]
    assert len(expected) == 6

    client = TestClient(create_app(database, read_only=True))
    with counters.recording({"offset": "OFFSET"}) as counts:
        seen, pages = _walk_pages(client, sort=sort, limit=2)

    assert seen == expected
    assert pages == 3
    assert counts["offset"] == 0
    # GET must never write to duplicate_ranking or duplicate_ranking_state.
    assert ranking.current_state(database) is None
    assert database.fetch_one("SELECT COUNT(*) n FROM duplicate_ranking")["n"] == 0


def test_back_to_first_link_returns_first_page_with_sort_and_limit(published_corpus) -> None:
    database, _config, _src = published_corpus
    client = TestClient(create_app(database))
    page1 = client.get("/duplicates?sort=size&limit=2")
    assert page1.status_code == 200
    assert _link_href(page1.text, "Back to first") is None
    next_href = _link_href(page1.text, "Next groups")
    assert next_href is not None

    page2 = client.get(next_href)
    assert page2.status_code == 200
    first_href = _link_href(page2.text, "Back to first")
    assert first_href is not None
    back = client.get(first_href)
    assert back.status_code == 200
    assert _group_ids_on_page(back.text) == _group_ids_on_page(page1.text)
    # Sort form preserves custom limit so switching sort keeps it.
    assert 'name="limit" value="2"' in back.text


def test_tie_keys_including_id_and_published_group_id_semantics(database) -> None:
    """Identical sort keys and hashes still page deterministically by published group.id."""
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/drive','drive','COMPLETE')"
    )
    conn.execute(
        "INSERT INTO source_roots(id,display_name,source_fingerprint,last_mount_path,"
        "latest_complete_scan_run_id) VALUES(1,'drive','drive','/drive',1)"
    )
    # Deliberately separate content_object_id (500+) from published exact_duplicate_groups.id (10..14)
    # and create ties on reclaimable_bytes, full_hash, member_count, and size_bytes.
    tied_hash = "a" * 64
    entry_id = 1
    for idx, (group_id, content_id, full_hash) in enumerate(
        [
            (10, 501, tied_hash),
            (11, 502, tied_hash),
            (12, 503, tied_hash),
            (13, 504, "b" * 64),
            (14, 505, "b" * 64),
        ]
    ):
        conn.execute(
            "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) "
            "VALUES(?,?,?,?)",
            (content_id, f"alg{idx}", full_hash, 1000),
        )
        e1, e2 = entry_id, entry_id + 1
        entry_id += 2
        conn.executemany(
            "INSERT INTO filesystem_entries(id,scan_run_id,source_root_id,source_root,"
            "absolute_path,relative_path,name,suffix,entry_type,size_bytes,device_id,inode_or_file_id) "
            "VALUES(?,1,1,'/drive',?,?,?,'.bin','file',1000,1,?)",
            [
                (e1, f"/drive/g{group_id}_1.bin", f"g{group_id}_1.bin", f"g{group_id}_1.bin", e1),
                (e2, f"/drive/g{group_id}_2.bin", f"g{group_id}_2.bin", f"g{group_id}_2.bin", e2),
            ],
        )
        conn.executemany(
            "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,"
            "size_verified,hash_verified) VALUES(?,?,'VERIFIED',1,1)",
            [(e1, content_id), (e2, content_id)],
        )
        conn.execute(
            "INSERT INTO exact_duplicate_groups(id,content_object_id,full_hash,size_bytes,"
            "member_count,canonical_entry_id,verified) VALUES(?,?,?,?,2,?,1)",
            (group_id, content_id, full_hash, 1000, e1),
        )
        conn.executemany(
            "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) "
            "VALUES(?,?,?,1)",
            [(group_id, e1, 1), (group_id, e2, 0)],
        )
    database.refresh_current_inventory_views()
    conn.commit()

    client = TestClient(create_app(database))
    # Fallback path: all sorts tie-break by published group.id (10..14), never content_id (501..505).
    for sort in ("reclaimable", "members", "size"):
        seen, pages = _walk_pages(client, sort=sort, limit=2)
        assert seen == [10, 11, 12, 13, 14]
        assert pages == 3

    # Detail fragment resolves published group.id, not content_object_id.
    assert client.get("/fragments/duplicates/10").status_code == 200
    assert client.get("/fragments/duplicates/501").status_code == 404

    # Saved ranking path must preserve the exact same tie order and group.id semantics.
    ranking.build_ranking(database)
    seen_ranked, pages_ranked = _walk_pages(client, sort="reclaimable", limit=2)
    assert seen_ranked == [10, 11, 12, 13, 14]
    assert pages_ranked == 3


def test_contact_sheets_and_htmx_stay_intact_on_ranked_and_fallback_paths(
    published_corpus, tmp_path
) -> None:
    database, _config, _src = published_corpus
    conn = database.connect()
    # Attach an IMAGE_SIMILARITY relationship group to two content objects, one of which belongs
    # to the first duplicate group.
    first_group = database.fetch_one(
        "SELECT id, content_object_id FROM current_exact_duplicate_groups "
        "ORDER BY size_bytes*(distinct_inode_count-1) DESC, full_hash ASC, id ASC LIMIT 1"
    )
    second_group = database.fetch_one(
        "SELECT id, content_object_id FROM current_exact_duplicate_groups "
        "WHERE id<>? LIMIT 1",
        (first_group["id"],),
    )
    img_group_id = conn.execute(
        "INSERT INTO relationship_groups(group_type,group_key,relationship_version) "
        "VALUES('IMAGE_SIMILARITY','sim-key','1') RETURNING id"
    ).fetchone()[0]
    conn.executemany(
        "INSERT INTO relationship_group_members(group_id,content_object_id,role) VALUES(?,?,'MEMBER')",
        [
            (img_group_id, first_group["content_object_id"]),
            (img_group_id, second_group["content_object_id"]),
        ],
    )
    conn.commit()

    sheet_dir = tmp_path / "sheets"
    sheet_dir.mkdir()
    (sheet_dir / f"group_{img_group_id}.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    client = TestClient(create_app(database, contact_sheet_dir=sheet_dir))
    # Fallback path (no saved ranking yet).
    fallback_body = client.get("/duplicates?limit=2").text
    assert f'src="/contact-sheets/{img_group_id}.jpg"' in fallback_body
    assert 'hx-get="/duplicates"' in fallback_body
    assert f'hx-get="/fragments/duplicates/{first_group["id"]}"' in fallback_body

    # Saved ranking path.
    ranking.build_ranking(database)
    ranked_body = client.get("/duplicates?limit=2").text
    assert f'src="/contact-sheets/{img_group_id}.jpg"' in ranked_body
    assert 'hx-get="/duplicates"' in ranked_body
    assert f'hx-get="/fragments/duplicates/{first_group["id"]}"' in ranked_body


def test_stale_cursor_rejected_after_republication_and_new_scan(published_corpus) -> None:
    database, config, src = published_corpus
    ranking.build_ranking(database)
    client = TestClient(create_app(database))

    page1 = client.get("/duplicates?sort=reclaimable&limit=2")
    next_href = _link_href(page1.text, "Next groups")
    assert next_href is not None

    # Republishing exact duplicate groups bumps the publication generation -> cursor is stale.
    run_exact_duplicate_analysis(database, config)
    stale_after_repub = client.get(next_href)
    assert stale_after_repub.status_code == 409
    assert "out of date" in stale_after_repub.text
    assert _link_href(stale_after_repub.text, "Back to first") is not None
    assert _group_ids_on_page(stale_after_repub.text) == []

    # Fresh cursor on the new state, then invalidate via a new scan run.
    fresh_page1 = client.get("/duplicates?sort=size&limit=2")
    fresh_next = _link_href(fresh_page1.text, "Next groups")
    assert fresh_next is not None
    (src / "a1.bin").unlink()
    DriveScanner(database, config).scan(src, incremental=False)

    stale_after_scan = client.get(fresh_next)
    assert stale_after_scan.status_code == 409
    assert "out of date" in stale_after_scan.text
    back_href = _link_href(stale_after_scan.text, "Back to first")
    assert back_href is not None
    back_qs = parse_qs(urlparse(back_href).query)
    assert back_qs["sort"] == ["size"]
    assert back_qs["limit"] == ["2"]


def test_malformed_and_mismatched_cursors_are_rejected_with_helpful_response(
    published_corpus,
) -> None:
    database, _config, _src = published_corpus
    client = TestClient(create_app(database))
    validity = ranking.validity_key(database)

    # Sort mismatch: cursor from reclaimable sent to size.
    page1 = client.get("/duplicates?sort=reclaimable&limit=2")
    next_href = _link_href(page1.text, "Next groups")
    assert next_href is not None
    reclaimable_cursor = parse_qs(urlparse(next_href).query)["cursor"][0]

    mismatch = client.get(f"/duplicates?sort=size&limit=2&cursor={reclaimable_cursor}")
    assert mismatch.status_code == 400
    assert "different sort order" in mismatch.text
    back_href = _link_href(mismatch.text, "Back to first")
    assert back_href is not None
    assert parse_qs(urlparse(back_href).query)["sort"] == ["size"]

    # Various malformed cursors.
    malformed_tokens = [
        "",
        "!!!not-base64!!!",
        reclaimable_cursor + "!",
        base64.urlsafe_b64encode(b"not-json").decode("ascii").rstrip("="),
        _encode_raw_cursor(["not", "a", "dict"]),
        _encode_raw_cursor(
            {"v": 2, "sort": "reclaimable", "validity": validity, "key": [1, "a", 1]}
        ),
        _encode_raw_cursor(
            {"v": True, "sort": "reclaimable", "validity": validity, "key": [1, "a", 1]}
        ),
        _encode_raw_cursor(
            {"v": 1, "sort": "reclaimable", "validity": validity, "key": [True, "a", 1]}
        ),
        _encode_raw_cursor(
            {"v": 1, "sort": "reclaimable", "validity": validity, "key": [-1, "a", 1]}
        ),
        _encode_raw_cursor(
            {"v": 1, "sort": "reclaimable", "validity": validity, "key": [10, "a", 0]}
        ),
        _encode_raw_cursor(
            {"v": 1, "sort": "reclaimable", "validity": validity, "key": [10, 1]}
        ),
        _encode_raw_cursor(
            {"v": 1, "sort": "size", "validity": validity, "key": [10, "extra", 1]}
        ),
        "A" * 2049,
    ]
    for token in malformed_tokens:
        resp = client.get(f"/duplicates?sort=reclaimable&limit=2&cursor={token}")
        assert resp.status_code == 400, f"expected 400 for cursor={token!r}"
        assert "invalid or malformed" in resp.text or "different sort order" in resp.text
        assert _link_href(resp.text, "Back to first") is not None
        assert _group_ids_on_page(resp.text) == []

    # Invalid sort still returns 422.
    assert client.get("/duplicates?sort=bogus").status_code == 422
