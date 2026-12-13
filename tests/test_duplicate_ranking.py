"""PR 3: the stored duplicate ranking is a generation-stamped cache that never changes an answer."""

from __future__ import annotations

import os

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.core import counters
from housekeeper.reports import duplicate_ranking as ranking
from housekeeper.reports.contexts import build_duplicates_context
from housekeeper.scanner import DriveScanner

LIVE = f"""SELECT id,full_hash,size_bytes,member_count,physical,size_bytes*(physical-1) redundant_bytes
           FROM ({ranking._AGGREGATE}) ORDER BY redundant_bytes DESC,full_hash,id"""


def _corpus(root, pairs=60):
    root.mkdir(parents=True)
    for i in range(pairs):
        body = f"pair {i % 20} ".encode() * (1 + i % 7)  # repeated sizes force hash ties and ordering ties
        (root / f"a{i:03d}.bin").write_bytes(body + str(i % 20).encode())
        (root / f"b{i:03d}.bin").write_bytes(body + str(i % 20).encode())
    (root / "hl-orig.bin").write_bytes(b"hard linked content")
    os.link(root / "hl-orig.bin", root / "hl-link.bin")
    (root / "single.bin").write_bytes(b"unique")


@pytest.fixture
def published(config, database, tmp_path):
    _corpus(tmp_path / "src")
    DriveScanner(database, config).scan(tmp_path / "src", incremental=False)
    run_exact_duplicate_analysis(database, config)
    return database, config, tmp_path / "src"


def test_ranking_equals_the_live_aggregate_including_ties_and_hard_links(published):
    database, config, _ = published
    context = build_duplicates_context(database, config)
    live = [dict(r) for r in database.fetch_all(LIVE)]
    assert [(g["id"], g["member_count"], g["physical"], g["redundant_bytes"]) for g in context["groups"]] == [
        (r["id"], r["member_count"], r["physical"], r["redundant_bytes"]) for r in live[:500]
    ]
    assert context["total_groups"] == len(live)
    assert context["total_redundant_bytes"] == sum(r["redundant_bytes"] for r in live)
    # The hard-link pair is one physical file: listed, but redundant for nothing.
    link_group = next(g for g in context["groups"] if g["size_bytes"] == len(b"hard linked content"))
    assert link_group["physical"] == 1 and link_group["redundant_bytes"] == 0


def test_a_valid_ranking_is_reused_without_touching_member_rows(published):
    database, config, _ = published
    build_duplicates_context(database, config)
    before = ranking.current_state(database)
    assert before is not None
    with counters.recording({"member_scans": "JOIN exact_duplicate_members m ON m.group_id=g.id"}) as c:
        # The aggregate over member rows is what the ranking replaces.
        again = build_duplicates_context(database, config, members=False)
    assert c["member_scans"] == 0
    assert again["total_groups"] == before["total_groups"]
    assert ranking.current_state(database)["generation"] == before["generation"]


def test_republication_and_a_new_scan_each_invalidate_the_ranking(published):
    database, config, src = published
    build_duplicates_context(database, config)
    generation = ranking.current_state(database)["generation"]
    run_exact_duplicate_analysis(database, config)  # republishes: the publication counter moves
    assert ranking.current_state(database) is None
    build_duplicates_context(database, config)
    assert ranking.current_state(database)["generation"] == generation + 1
    (src / "a000.bin").unlink()
    DriveScanner(database, config).scan(src, incremental=False)  # current runs change
    assert ranking.current_state(database) is None
    run_exact_duplicate_analysis(database, config)
    fresh = build_duplicates_context(database, config)
    assert fresh["total_groups"] == len([1 for _ in database.fetch_all(LIVE)])


def test_totals_only_never_builds_a_ranking(published):
    database, config, _ = published
    build_duplicates_context(database, config, members=False)
    assert ranking.current_state(database) is None
    assert database.fetch_one("SELECT COUNT(*) n FROM duplicate_ranking")["n"] == 0


def test_cursor_pages_cover_every_group_exactly_once_in_rank_order(published):
    database, config, _ = published
    build_duplicates_context(database, config)
    state = ranking.current_state(database)
    seen, after = [], None
    while True:
        rows = ranking.page(database, state, limit=7, after=after)
        if not rows:
            break
        seen.extend(rows)
        after = ranking.cursor_of(rows[-1])
    live = [r["id"] for r in database.fetch_all(LIVE)]
    assert [r["id"] for r in seen] == live
    assert len({r["id"] for r in seen}) == len(seen)


def test_fixed_pages_seek_the_ranking_index_with_no_sort(published):
    database, config, _ = published
    build_duplicates_context(database, config)
    state = ranking.current_state(database)
    plan = " ".join(
        r["detail"]
        for r in database.fetch_all(
            """EXPLAIN QUERY PLAN SELECT group_id FROM duplicate_ranking INDEXED BY idx_duplicate_ranking_order
               WHERE scope_key=? AND generation=? ORDER BY redundant_bytes DESC,full_hash,group_id LIMIT 500""",
            (state["scope_key"], state["generation"]),
        )
    )
    assert "idx_duplicate_ranking_order" in plan
    assert "TEMP B-TREE" not in plan


def test_a_failed_build_leaves_the_previous_generation_whole(published):
    database, config, _ = published
    build_duplicates_context(database, config)
    old = ranking.current_state(database)
    rows_before = database.fetch_one("SELECT COUNT(*) n FROM duplicate_ranking")["n"]
    run_exact_duplicate_analysis(database, config)  # makes the ranking out of date
    conn = database.connect()
    conn.execute(
        "CREATE TRIGGER fail_swap BEFORE UPDATE ON duplicate_ranking_state "
        "BEGIN SELECT RAISE(ABORT,'swap failed'); END"
    )
    conn.commit()
    with pytest.raises(Exception, match="swap failed"):
        ranking.build_ranking(database)
    conn.execute("DROP TRIGGER fail_swap")
    conn.commit()
    state = database.fetch_one("SELECT * FROM duplicate_ranking_state")
    assert state["generation"] == old["generation"]
    # Old rows intact, and no half-written next generation left behind.
    assert database.fetch_one("SELECT COUNT(*) n FROM duplicate_ranking")["n"] == rows_before
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM duplicate_ranking WHERE generation<>?", (old["generation"],)
    )["n"] == 0


def test_a_read_only_view_gets_the_live_answer_and_writes_nothing(published):
    database, config, _ = published
    reader_context = build_duplicates_context(database.reader(), config)
    assert ranking.current_state(database) is None
    live = [dict(r) for r in database.fetch_all(LIVE)]
    assert [g["id"] for g in reader_context["groups"]] == [r["id"] for r in live[:500]]
