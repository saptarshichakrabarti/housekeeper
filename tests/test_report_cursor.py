"""PR 3: the workspace duplicates page is a composite-cursor view that invalidates honestly.

Covers the backend pagination API ``reports.contexts.duplicates_page``: full coverage in rank order
across pages, full totals and bounded member paths on every page, and invalidation whenever a
source's current scan run or the group-publication generation changes (overlapping roots, mixed
history, a retired group and a changed override). A read-only view pages the live aggregate instead.
"""

from __future__ import annotations

import shutil

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis
from housekeeper.reports import duplicate_ranking as ranking
from housekeeper.reports.contexts import duplicates_page
from housekeeper.scanner import DriveScanner

# The live aggregate in the exact rank order the stored ranking and ``live_page`` must reproduce.
LIVE = f"""SELECT id,full_hash,size_bytes,member_count,physical,size_bytes*(physical-1) redundant_bytes
           FROM ({ranking._AGGREGATE}) ORDER BY redundant_bytes DESC,full_hash,id"""


def _write(path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)


def _dup_corpus(root, *, tag: str, groups: int = 12, copies: int = 3) -> None:
    """``groups`` distinct bodies, each written to ``copies`` separate files (so every body is a
    redundant group), plus one unique file. Reusing ``tag`` across roots forces identical content,
    which is how a cross-root duplicate group is made."""
    for g in range(groups):
        body = f"{tag}-body-{g}-".encode() * (1 + g % 4)  # varied lengths force size and hash ties
        for c in range(copies):
            _write(root / f"g{g:03d}" / f"copy{c}.bin", body)
    _write(root / "unique.bin", f"{tag}-unique".encode())


def _scan(database, config, root) -> None:
    DriveScanner(database, config).scan(root, incremental=False)


def _live(database) -> list[dict]:
    return [dict(r) for r in database.fetch_all(LIVE)]


def _walk(database, config, **kwargs) -> list[dict]:
    """Every page of the duplicates ranking, following ``next_cursor`` to exhaustion."""
    pages, after = [], None
    while True:
        result = duplicates_page(database, config, after=after, **kwargs)
        pages.append(result)
        if result["next_cursor"] is None:
            break
        after = result["next_cursor"]
    return pages


def test_cursor_pages_cover_every_group_once_with_full_totals_and_bounded_paths(database, config, tmp_path):
    root = tmp_path / "root"
    _dup_corpus(root, tag="c", groups=13, copies=4)
    big = b"big-shared-body-" * 2
    for c in range(40):  # one oversized group to exercise the per-group member bound
        _write(root / "big" / f"copy{c:02d}.bin", big)
    _scan(database, config, root)
    run_exact_duplicate_analysis(database, config)

    live = _live(database)
    pages = _walk(database, config, limit=5, member_limit=6)
    groups = [g for p in pages for g in p["groups"]]
    assert [g["id"] for g in groups] == [r["id"] for r in live]  # full coverage, rank order
    assert len({g["id"] for g in groups}) == len(groups)  # each group exactly once
    assert len(pages) > 1  # the walk really paged

    totals = {(p["total_groups"], p["total_redundant_bytes"]) for p in pages}
    assert totals == {(len(live), sum(r["redundant_bytes"] for r in live))}  # whole-ranking totals, every page
    assert len({p["validity_key"] for p in pages}) == 1  # one stable ranking across the walk

    big_group = next(g for g in groups if g["size_bytes"] == len(big))
    assert big_group["member_count"] == 40  # the true count is reported
    assert len(big_group["members"]) == 6  # but paths are bounded to member_limit, not 40


def test_overlapping_roots_rank_cross_root_groups_and_a_rescan_invalidates(database, config, tmp_path):
    root_a, root_b = tmp_path / "rootA", tmp_path / "rootB"
    _dup_corpus(root_a, tag="shared", groups=6)  # same tag => identical content across the two roots
    _dup_corpus(root_b, tag="shared", groups=6)
    _scan(database, config, root_a)
    _scan(database, config, root_b)
    run_exact_duplicate_analysis(database, config)

    runs = sorted(
        int(r["latest_complete_scan_run_id"])
        for r in database.fetch_all(
            "SELECT latest_complete_scan_run_id FROM source_roots WHERE latest_complete_scan_run_id IS NOT NULL"
        )
    )
    assert len(runs) == 2  # two distinct source roots

    page1 = duplicates_page(database, config, limit=5)
    assert f"runs={runs[0]},{runs[1]};" in page1["validity_key"]  # the key names both current runs
    groups = [g for p in _walk(database, config, limit=5) for g in p["groups"]]
    assert [g["id"] for g in groups] == [r["id"] for r in _live(database)]
    cross = next(g for g in groups if g["member_count"] == 6)  # 3 copies in each root
    paths = " ".join(m["absolute_path"] for m in cross["members"])
    assert "rootA" in paths and "rootB" in paths  # one group, members from both roots

    key_before, cursor = page1["validity_key"], page1["next_cursor"]
    _scan(database, config, root_a)  # a fresh current run for one overlapping root
    run_exact_duplicate_analysis(database, config)
    assert ranking.current_state(database) is None  # the stale ranking is no longer valid
    page2 = duplicates_page(database, config, after=cursor, limit=5)
    assert page2["validity_key"] != key_before  # a caller holding the old cursor sees the key move


def test_mixed_history_pages_only_the_current_snapshot(database, config, tmp_path):
    root = tmp_path / "root"
    _dup_corpus(root, tag="v1", groups=8)
    _scan(database, config, root)
    run_exact_duplicate_analysis(database, config)
    first = {g["id"] for p in _walk(database, config, limit=4) for g in p["groups"]}
    assert first

    shutil.rmtree(root / "g000")  # retire one whole group
    for c in range(3):  # and introduce a brand-new redundant group
        _write(root / "new" / f"c{c}.bin", b"v2-only-group-" * 3)
    _scan(database, config, root)
    run_exact_duplicate_analysis(database, config)

    assert database.fetch_one("SELECT COUNT(DISTINCT scan_run_id) n FROM filesystem_entries")["n"] == 2
    live = _live(database)
    pages = _walk(database, config, limit=4)
    groups = [g for p in pages for g in p["groups"]]
    # The ranking equals the *current* aggregate, not an accumulation over the two runs of history.
    assert [g["id"] for g in groups] == [r["id"] for r in live]
    assert {(p["total_groups"], p["total_redundant_bytes"]) for p in pages} == {
        (len(live), sum(r["redundant_bytes"] for r in live))
    }


def test_a_retired_group_and_a_changed_override_invalidate_the_page(database, config, tmp_path):
    root = tmp_path / "root"
    for path in ("aaa.bin", "zzz/deep.bin", "mmm.bin"):  # group 'same' (4 bytes), three copies
        _write(root / path, b"same")
    for c in range(3):  # group 'other' (34 bytes), three copies — the one that gets retired
        _write(root / "other" / f"c{c}.bin", b"another body here" * 2)
    _scan(database, config, root)
    run_exact_duplicate_analysis(database, config)

    page1 = duplicates_page(database, config, limit=10, member_limit=100)
    key_before = page1["validity_key"]
    other_size = len(b"another body here" * 2)
    assert {g["size_bytes"] for g in page1["groups"]} >= {4, other_size}
    default_keeper = next(
        m["relative_path"] for g in page1["groups"] if g["size_bytes"] == 4
        for m in g["members"] if m["is_canonical"]
    )
    assert default_keeper != "zzz/deep.bin"  # the shortest path wins by default, not the deep one

    same_gid = database.fetch_one("SELECT id FROM exact_duplicate_groups WHERE size_bytes=4")["id"]
    chosen = database.fetch_one(
        "SELECT e.id FROM exact_duplicate_members m JOIN filesystem_entries e ON e.id=m.entry_id "
        "WHERE m.group_id=? AND e.relative_path='zzz/deep.bin'",
        (same_gid,),
    )["id"]
    database.connect().execute(
        "INSERT INTO canonical_overrides(duplicate_group_id,canonical_entry_id) VALUES(?,?)",
        (same_gid, chosen),
    )
    for path in ("other/c1.bin", "other/c2.bin"):  # drop 'other' below two copies: it retires
        database.connect().execute("DELETE FROM filesystem_entries WHERE relative_path=?", (path,))
    database.connect().commit()
    run_exact_duplicate_analysis(database, config)  # republication bumps the generation

    assert ranking.current_state(database) is None  # retirement + override invalidated the ranking
    page2 = duplicates_page(database, config, limit=10, member_limit=100)
    assert page2["validity_key"] != key_before
    sizes = {g["size_bytes"] for g in page2["groups"]}
    assert 4 in sizes and other_size not in sizes  # override group survives, retired group is gone
    same = next(g for g in page2["groups"] if g["size_bytes"] == 4)
    assert sum(1 for m in same["members"] if m["is_canonical"]) == 1
    assert same["members"][0]["relative_path"] == "zzz/deep.bin"  # the override keeper is canonical, first


def test_a_read_only_view_pages_the_live_aggregate_and_writes_nothing(database, config, tmp_path):
    root = tmp_path / "root"
    _dup_corpus(root, tag="ro", groups=9, copies=3)
    _scan(database, config, root)
    run_exact_duplicate_analysis(database, config)

    reader = database.reader()
    live = _live(database)
    pages = _walk(reader, config, limit=4)
    groups = [g for p in pages for g in p["groups"]]
    assert [g["id"] for g in groups] == [r["id"] for r in live]  # the live view pages the same order
    assert {(p["total_groups"], p["total_redundant_bytes"]) for p in pages} == {
        (len(live), sum(r["redundant_bytes"] for r in live))
    }
    assert all(p["validity_key"] is None and p["generation"] is None for p in pages)
    # A read-only view can neither build nor persist a ranking, and never tried to.
    assert ranking.current_state(database) is None
    assert database.fetch_one("SELECT COUNT(*) n FROM duplicate_ranking")["n"] == 0
