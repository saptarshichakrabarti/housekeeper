"""Pipeline-evidence metrics materialized for the dashboard.

These assert the honesty rules behind the new overview/source keys produced by
``Database.refresh_materialized_summaries``:

* ``overview.independent_copies`` counts distinct inodes across current duplicate groups,
  ``overview.duplicate_paths`` counts path memberships — the gap is hard-link aliasing.
* per-source ``unverified_bytes`` is the bytes of files with no verified content link.
* per-source ``reused_files`` is verified evidence *carried forward* from a prior scan
  (UNCHANGED this run and already hash-verified); a first scan reports 0, never invented.
* per-source ``run_id`` names the current run the evidence came from.

The databases are assembled directly (no real files) so each rule can be isolated.
"""

import json

import pytest


def _overview(database) -> dict:
    return json.loads(
        database.fetch_one(
            "SELECT value_json FROM materialized_summaries WHERE summary_key='overview'"
        )["value_json"]
    )


def _sources(database) -> dict:
    return json.loads(
        database.fetch_one(
            "SELECT value_json FROM materialized_summaries WHERE summary_key='sources'"
        )["value_json"]
    )


def _make_source(database, name: str, fingerprint: str) -> tuple[int, int]:
    """Create a source root and one COMPLETE, current scan run; return ``(run_id, source_id)``."""
    conn = database.connect()
    run = database.create_scan_run(f"/{name}", fingerprint, "cfg")
    source = conn.execute(
        "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path) "
        "VALUES(?,?,?) RETURNING id",
        (name, fingerprint, f"/{name}"),
    ).fetchone()[0]
    conn.execute(
        "UPDATE scan_runs SET status='COMPLETE',completed_at=CURRENT_TIMESTAMP WHERE id=?",
        (run,),
    )
    conn.execute(
        "UPDATE source_roots SET latest_complete_scan_run_id=? WHERE id=?", (run, source)
    )
    conn.commit()
    return run, source


def _add_file(
    database,
    *,
    run: int,
    source: int,
    source_root: str,
    rel: str,
    size: int,
    device: int | None = None,
    inode: int | None = None,
) -> int:
    conn = database.connect()
    entry = conn.execute(
        """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
           relative_path,name,suffix,entry_type,size_bytes,device_id,inode_or_file_id,scan_status)
           VALUES(?,?,?,?,?,?,?,'file',?,?,?,'OK') RETURNING id""",
        (
            run,
            source,
            source_root,
            f"/{source_root}/{rel}",
            rel,
            rel.rsplit("/", 1)[-1],
            ".dat",
            size,
            device,
            inode,
        ),
    ).fetchone()[0]
    conn.commit()
    return int(entry)


def _verify(database, entry_id: int, size: int, *, digest: str) -> int:
    """Link a file to a content object with a verified hash, returning the content object id."""
    content = database.get_or_create_content_object("sha256", digest, size)
    database.link_entry_content(entry_id, content, "fp", "VERIFIED")
    database.connect().commit()
    return content


def _mark_unchanged(database, run: int, entry_id: int, rel: str) -> None:
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status) "
        "VALUES(?,?,?,'UNCHANGED')",
        (run, entry_id, rel),
    )
    conn.commit()


def test_independent_copies_and_duplicate_paths_separate_inodes_from_paths(database):
    """Four duplicate paths over three inodes: copies=3 (reclaimable), paths=4."""
    run, source = _make_source(database, "drv", "fp-dup")
    size = 100
    digest = "d" * 64
    content = database.get_or_create_content_object("sha256", digest, size)
    # f1/f2 share one inode (a hard link); f3 and f4 are independent copies.
    inodes = [(1, 10), (1, 10), (1, 11), (1, 12)]
    members = []
    for i, (dev, ino) in enumerate(inodes):
        eid = _add_file(
            database,
            run=run,
            source=source,
            source_root="drv",
            rel=f"f{i}.dat",
            size=size,
            device=dev,
            inode=ino,
        )
        database.link_entry_content(eid, content, "fp", "VERIFIED")
        members.append(eid)
    conn = database.connect()
    gid = conn.execute(
        "INSERT INTO exact_duplicate_groups(content_object_id,full_hash,size_bytes,member_count,"
        "canonical_entry_id,verified) VALUES(?,?,?,?,?,1) RETURNING id",
        (content, digest, size, len(members), members[0]),
    ).fetchone()[0]
    conn.executemany(
        "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) VALUES(?,?,?,1)",
        [(gid, eid, 1 if eid == members[0] else 0) for eid in members],
    )
    conn.commit()
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)

    overview = _overview(database)
    assert overview["duplicate_paths"] == 4
    assert overview["independent_copies"] == 3
    # Reclaimable is size per redundant inode beyond the keeper: (3 - 1) * 100.
    assert overview["reclaimable_bytes"] == 200
    assert overview["duplicate_groups"] == 1


def test_no_duplicate_groups_reports_zero_copies_and_paths(database):
    run, _source = _make_source(database, "solo", "fp-solo")
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)
    overview = _overview(database)
    assert overview["independent_copies"] == 0
    assert overview["duplicate_paths"] == 0


def test_unverified_bytes_counts_files_without_a_verified_link(database):
    run, source = _make_source(database, "mix", "fp-mix")
    verified = _add_file(
        database, run=run, source=source, source_root="mix", rel="a.dat", size=1000
    )
    _verify(database, verified, 1000, digest="a" * 64)
    # No link at all.
    _add_file(database, run=run, source=source, source_root="mix", rel="b.dat", size=400)
    # A link that is not hash-verified yet.
    pending = _add_file(
        database, run=run, source=source, source_root="mix", rel="c.dat", size=70
    )
    content = database.get_or_create_content_object("sha256", "c" * 64, 70)
    conn = database.connect()
    conn.execute(
        "INSERT INTO entry_content_links(entry_id,content_object_id,link_status,size_verified,"
        "hash_verified,entry_stat_fingerprint) VALUES(?,?,'PENDING',1,0,'fp')",
        (pending, content),
    )
    conn.commit()
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)

    src = _sources(database)["mix"]
    assert src["files"] == 3
    assert src["bytes"] == 1470
    # Only the verified 1000-byte file is proven; 400 + 70 remain unverified.
    assert src["unverified_bytes"] == 470
    assert src["run_id"] == run


def test_reused_files_zero_on_a_first_scan(database):
    """No UNCHANGED change rows exist on a first scan, so nothing is carried forward."""
    run, source = _make_source(database, "fresh", "fp-fresh")
    eid = _add_file(database, run=run, source=source, source_root="fresh", rel="x.dat", size=10)
    _verify(database, eid, 10, digest="e" * 64)
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)
    assert _sources(database)["fresh"]["reused_files"] == 0


def test_reused_files_counts_verified_unchanged_evidence(database):
    """An UNCHANGED file with a verified link is carried-forward evidence; unverified is not."""
    run, source = _make_source(database, "resc", "fp-resc")
    # Carried forward: UNCHANGED and hash-verified.
    carried = _add_file(database, run=run, source=source, source_root="resc", rel="k.dat", size=50)
    _verify(database, carried, 50, digest="1" * 64)
    _mark_unchanged(database, run, carried, "k.dat")
    # UNCHANGED but never verified — not reused evidence.
    unverified = _add_file(
        database, run=run, source=source, source_root="resc", rel="u.dat", size=60
    )
    _mark_unchanged(database, run, unverified, "u.dat")
    # Verified but not UNCHANGED (freshly hashed this run) — not carried forward.
    fresh = _add_file(database, run=run, source=source, source_root="resc", rel="n.dat", size=70)
    _verify(database, fresh, 70, digest="2" * 64)
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)

    src = _sources(database)["resc"]
    assert src["reused_files"] == 1
    assert src["unverified_bytes"] == 60


def test_change_rows_from_a_prior_run_do_not_count_as_reused(database):
    """Only the current run's UNCHANGED rows are carried-forward evidence of *this* inventory."""
    run, source = _make_source(database, "hist", "fp-hist")
    eid = _add_file(database, run=run, source=source, source_root="hist", rel="h.dat", size=30)
    _verify(database, eid, 30, digest="3" * 64)
    # An UNCHANGED row attributed to a different (older) run must be ignored.
    stale_run = database.create_scan_run("/hist", "fp-hist-old", "cfg")
    conn = database.connect()
    conn.execute(
        "INSERT INTO scan_entry_changes(scan_run_id,entry_id,relative_path,change_status) "
        "VALUES(?,?,?,'UNCHANGED')",
        (stale_run, eid, "h.dat"),
    )
    conn.commit()
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)
    assert _sources(database)["hist"]["reused_files"] == 0


def test_existing_keys_are_retained(database):
    run, source = _make_source(database, "keep", "fp-keep")
    eid = _add_file(database, run=run, source=source, source_root="keep", rel="z.dat", size=5)
    _verify(database, eid, 5, digest="4" * 64)
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)

    overview = _overview(database)
    for key in (
        "logical_bytes",
        "unique_content_bytes",
        "reclaimable_bytes",
        "entries",
        "content_objects",
        "analysis_artifacts",
        "sources",
        "duplicate_groups",
        "independent_copies",
        "duplicate_paths",
    ):
        assert key in overview, key
    src = _sources(database)["keep"]
    assert set(src) == {"files", "bytes", "unverified_bytes", "reused_files", "run_id"}


def test_integration_hardlinks_and_unchanged_rescan(scanned):
    """Smoke test against a real scan: the new keys are present and internally consistent."""
    database, _config, _root = scanned
    database.refresh_materialized_summaries()
    overview = _overview(database)
    # Paths are never fewer than independent copies (a path maps to exactly one inode).
    assert overview["duplicate_paths"] >= overview["independent_copies"] >= 0
    for src in _sources(database).values():
        assert src["unverified_bytes"] <= src["bytes"]
        assert 0 <= src["reused_files"] <= src["files"]
        assert isinstance(src["run_id"], int)


def test_hardlinked_group_reads_as_not_reclaimable(database):
    """A group that is entirely hard links of one inode frees nothing: copies == 1."""
    run, source = _make_source(database, "hl", "fp-hl")
    size = 500
    digest = "f" * 64
    content = database.get_or_create_content_object("sha256", digest, size)
    members = []
    for i in range(3):
        eid = _add_file(
            database,
            run=run,
            source=source,
            source_root="hl",
            rel=f"link{i}.dat",
            size=size,
            device=9,
            inode=99,
        )
        database.link_entry_content(eid, content, "fp", "VERIFIED")
        members.append(eid)
    conn = database.connect()
    gid = conn.execute(
        "INSERT INTO exact_duplicate_groups(content_object_id,full_hash,size_bytes,member_count,"
        "canonical_entry_id,verified) VALUES(?,?,?,?,?,1) RETURNING id",
        (content, digest, size, len(members), members[0]),
    ).fetchone()[0]
    conn.executemany(
        "INSERT INTO exact_duplicate_members(group_id,entry_id,is_canonical,readable) VALUES(?,?,?,1)",
        [(gid, eid, 1 if eid == members[0] else 0) for eid in members],
    )
    conn.commit()
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries(run)

    overview = _overview(database)
    assert overview["duplicate_paths"] == 3
    assert overview["independent_copies"] == 1
    assert overview["reclaimable_bytes"] == 0


@pytest.fixture
def two_sources(database):
    """Two independent current sources, so per-source isolation can be asserted."""
    run_a, source_a = _make_source(database, "A", "fp-A")
    run_b, source_b = _make_source(database, "B", "fp-B")
    return (run_a, source_a), (run_b, source_b)


def test_sources_are_scoped_independently(database, two_sources):
    (run_a, source_a), (run_b, source_b) = two_sources
    a = _add_file(database, run=run_a, source=source_a, source_root="A", rel="a.dat", size=100)
    _verify(database, a, 100, digest="a" * 64)
    _mark_unchanged(database, run_a, a, "a.dat")
    _add_file(database, run=run_b, source=source_b, source_root="B", rel="b.dat", size=200)
    database.refresh_current_inventory_views()
    database.refresh_materialized_summaries()

    sources = _sources(database)
    assert sources["A"]["run_id"] == run_a
    assert sources["A"]["reused_files"] == 1
    assert sources["A"]["unverified_bytes"] == 0
    assert sources["B"]["run_id"] == run_b
    assert sources["B"]["reused_files"] == 0
    assert sources["B"]["unverified_bytes"] == 200
