"""Scale, scope and correctness tests for the optional DuckDB analytics reporting engine.

These cover the properties the row-at-a-time copy got wrong:

* the native copy must be a *vectorised bulk* load of only the requested runs, not a per-row
  ``executemany`` over all accumulated history;
* duplicate savings must count independent *physical* copies (``current_exact_duplicate_groups``
  semantics), so hard links to one inode waste nothing and an entry with an unknown inode is its
  own copy;
* the two engines must agree bit-for-bit, including for physical ids that overflow 64 bits and for
  file names with uncommon punctuation;
* DuckDB must never reach for an extension.
"""

from __future__ import annotations

import pytest

from housekeeper.analysers.scope import AnalyserScope
from housekeeper.reports import duckdb_analytics
from housekeeper.reports.duckdb_analytics import duckdb_available, run_analytics

# Each parametrised engine case is skipped automatically when DuckDB is not installed.
ENGINES = ["sqlite"] + (["duckdb"] if duckdb_available() else [])


# --- fixtures and builders ---------------------------------------------------------------------


def _new_run(database, source_root="/synthetic"):
    return database.create_scan_run(source_root, "fp", "cfg")


def _source_root(database):
    return (
        database.connect()
        .execute(
            "INSERT INTO source_roots(display_name,source_fingerprint,last_mount_path)"
            " VALUES('synthetic','fp','/synthetic') RETURNING id"
        )
        .fetchone()[0]
    )


def _add_entry(
    database,
    run_id,
    source_id,
    *,
    path,
    size,
    suffix="",
    device_id=None,
    inode=None,
) -> int:
    """Insert one file entry and return its id. ``device_id``/``inode`` may be int or str."""
    cur = database.connect().execute(
        """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
           relative_path,name,suffix,entry_type,size_bytes,scan_status,device_id,inode_or_file_id)
           VALUES(?,?,?,?,?,?,?, 'file',?, 'OK',?,?) RETURNING id""",
        (
            run_id,
            source_id,
            "/synthetic",
            path,
            path.lstrip("/"),
            path.rsplit("/", 1)[-1],
            suffix,
            size,
            device_id,
            inode,
        ),
    )
    return int(cur.fetchone()[0])


def _add_content(database, content_id, size, full_hash=None) -> int:
    database.connect().execute(
        "INSERT INTO content_objects(id,hash_algorithm,full_hash,size_bytes) VALUES(?,?,?,?)",
        (content_id, "sha256", full_hash or f"{content_id:064x}", size),
    )
    return content_id


def _link(database, entry_id, content_id):
    database.connect().execute(
        """INSERT INTO entry_content_links(entry_id,content_object_id,link_status,
           size_verified,hash_verified) VALUES(?,?, 'VERIFIED',1,1)""",
        (entry_id, content_id),
    )


def _commit(database):
    database.connect().commit()


def _report_row(database, scope, report, engine, tmp_path, **kwargs):
    result = run_analytics(
        database, scope, report, engine=engine, scratch_dir=tmp_path, **kwargs
    )
    assert result.engine == engine
    return result


# --- independent-copy (physical) savings -------------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_hard_links_do_not_inflate_duplicate_savings(database, tmp_path, engine):
    """Three verified copies of one object where two share an inode waste one physical copy."""
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=1000)
    # Two hard links to the same physical file (same device + inode) ...
    a = _add_entry(database, run, src, path="/synthetic/a", size=1000, device_id=66305, inode=42)
    b = _add_entry(database, run, src, path="/synthetic/b", size=1000, device_id=66305, inode=42)
    # ... plus one genuinely independent copy on the same device.
    c = _add_entry(database, run, src, path="/synthetic/c", size=1000, device_id=66305, inode=99)
    for entry in (a, b, c):
        _link(database, entry, 1)
    _commit(database)

    row = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 1
    assert row["duplicate_files"] == 3  # three entries link the object
    # Two physical copies (inode 42 and inode 99): exactly one is redundant.
    assert row["redundant_bytes"] == 1000


@pytest.mark.parametrize("engine", ENGINES)
def test_unknown_inode_entries_each_count_as_an_independent_copy(database, tmp_path, engine):
    """Entries with a NULL device/inode must not collapse together; each is its own copy."""
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=500)
    a = _add_entry(database, run, src, path="/synthetic/a", size=500, device_id=None, inode=None)
    b = _add_entry(database, run, src, path="/synthetic/b", size=500, device_id=None, inode=None)
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    row = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 1
    # Two distinct physical copies despite unknown inodes -> one redundant.
    assert row["redundant_bytes"] == 500


@pytest.mark.parametrize("engine", ENGINES)
def test_all_hard_links_to_one_inode_waste_nothing(database, tmp_path, engine):
    """A group that is only hard links to a single inode has one physical copy and 0 waste."""
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=777)
    a = _add_entry(database, run, src, path="/synthetic/a", size=777, device_id=5, inode=7)
    b = _add_entry(database, run, src, path="/synthetic/b", size=777, device_id=5, inode=7)
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    result = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path)
    row = result.rows[0]
    # Still a group (two entries), but no independent copy, so nothing is reclaimable.
    assert row["duplicate_groups"] == 1
    assert row["redundant_bytes"] == 0

    largest = _report_row(
        database, AnalyserScope.for_run(run), "largest-groups", engine, tmp_path
    ).rows
    assert largest and largest[0]["redundant_bytes"] == 0


# --- scope is the requested runs only, never history -------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_report_reads_only_requested_run_not_prior_scans(database, tmp_path, engine):
    """A duplicate living only in an older run must not surface when scoped to the current run."""
    src = _source_root(database)
    old = _new_run(database)
    new = _new_run(database)
    _add_content(database, 1, size=100)
    # Two copies in the OLD run — a duplicate, but out of scope.
    for i, dev_inode in enumerate([(1, 1), (1, 2)]):
        e = _add_entry(
            database,
            old,
            src,
            path=f"/synthetic/old{i}",
            size=100,
            device_id=dev_inode[0],
            inode=dev_inode[1],
        )
        _link(database, e, 1)
    # One lone copy in the NEW (current) run — not a duplicate on its own.
    e = _add_entry(database, new, src, path="/synthetic/new0", size=100, device_id=1, inode=3)
    _link(database, e, 1)
    _commit(database)

    row = _report_row(database, AnalyserScope.for_run(new), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 0
    assert row["redundant_bytes"] == 0

    # The whole-history scope *does* see the old duplicate, proving the scoping is what hid it.
    hist = _report_row(
        database, AnalyserScope.all_history(), "duplicates", engine, tmp_path
    ).rows[0]
    assert hist["duplicate_groups"] == 1


@pytest.mark.parametrize("engine", ENGINES)
def test_empty_current_inventory_reads_no_snapshot(database, tmp_path, engine):
    """An empty current inventory (no runs, no history) returns zeros and loads nothing."""
    # Populate an old run so "read everything" would be wrong.
    src = _source_root(database)
    old = _new_run(database)
    _add_content(database, 1, size=100)
    e = _add_entry(database, old, src, path="/synthetic/x", size=100, device_id=1, inode=1)
    _link(database, e, 1)
    _commit(database)

    empty = AnalyserScope(scan_run_ids=frozenset())
    summary = _report_row(database, empty, "summary", engine, tmp_path).rows[0]
    assert summary["entries"] == 0
    assert summary["file_bytes"] == 0


# --- extreme values: >64-bit ids and punctuation -----------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
def test_large_physical_ids_and_punctuated_names(database, tmp_path, engine):
    """Opaque text ids, a max-signed-64-bit id and gnarly file names round-trip and group.

    ``inode_or_file_id`` has INTEGER affinity, so a *numeric* decimal string too large for a signed
    64-bit integer would be coerced to REAL and silently rounded (``typeof`` would be ``'real'``, not
    ``'text'``). A genuinely huge id must therefore be an opaque non-numeric token to survive intact;
    ids that do fit — up to the maximum signed 64-bit integer — stay integers. Both forms must
    round-trip identically on either engine.
    """
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=2048)
    # A >64-bit id given as an opaque non-numeric token keeps text affinity and round-trips exactly.
    big = f"file:{2**70}"
    other = f"file:{2**70 + 1}"
    weird_a = "/synthetic/weird name (v2)!#$%&';,.txt"
    weird_b = "/synthetic/另一个 — file [100%].txt"
    a = _add_entry(
        database, run, src, path=weird_a, size=2048, suffix=".txt", device_id="10", inode=big
    )
    b = _add_entry(
        database, run, src, path=weird_b, size=2048, suffix=".txt", device_id="10", inode=other
    )
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    # An opaque non-numeric id must be stored as text, else the two engines could diverge.
    stored = database.fetch_one(
        "SELECT typeof(inode_or_file_id) t FROM filesystem_entries WHERE id=?", (a,)
    )
    assert stored["t"] == "text"

    row = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 1
    assert row["redundant_bytes"] == 2048  # two distinct opaque ids -> one redundant

    exts = _report_row(database, AnalyserScope.for_run(run), "extensions", engine, tmp_path).rows
    assert exts and exts[0]["suffix"] == ".txt" and exts[0]["files"] == 2


@pytest.mark.parametrize("engine", ENGINES)
def test_max_signed_64_bit_integer_ids_round_trip(database, tmp_path, engine):
    """Ids up to the maximum signed 64-bit integer stay integers and group exactly on both engines."""
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=4096)
    max_i64 = 2**63 - 1  # the largest value SQLite keeps as an integer, not REAL
    a = _add_entry(
        database,
        run,
        src,
        path="/synthetic/i_a",
        size=4096,
        suffix=".bin",
        device_id=1,
        inode=max_i64,
    )
    b = _add_entry(
        database,
        run,
        src,
        path="/synthetic/i_b",
        size=4096,
        suffix=".bin",
        device_id=1,
        inode=max_i64 - 1,
    )
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    stored = database.fetch_one(
        "SELECT typeof(inode_or_file_id) t FROM filesystem_entries WHERE id=?", (a,)
    )
    assert stored["t"] == "integer"

    row = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 1
    assert row["redundant_bytes"] == 4096  # two distinct integer ids -> one redundant


@pytest.mark.parametrize("engine", ENGINES)
def test_rounded_real_ids_are_treated_conservatively(database, tmp_path, engine):
    """Numeric ids that overflow into rounded REALs must not be claimed as the same physical copy.

    A decimal id larger than a signed 64-bit integer is coerced to REAL by INTEGER affinity and
    rounded; two genuinely distinct huge numeric ids can collapse onto the same double. Rather than
    overclaim that both entries share one inode (which would hide a redundant copy), a REAL id is
    treated as an unknown identity, so each entry is conservatively its own physical copy.
    """
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=1024)
    # Two distinct ids that both round to the same double under INTEGER affinity.
    a = _add_entry(
        database, run, src, path="/synthetic/r_a", size=1024, device_id=1, inode=str(2**70)
    )
    b = _add_entry(
        database, run, src, path="/synthetic/r_b", size=1024, device_id=1, inode=str(2**70 + 1)
    )
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    stored = database.fetch_one(
        "SELECT typeof(inode_or_file_id) t FROM filesystem_entries WHERE id=?", (a,)
    )
    assert stored["t"] == "real"  # SQLite rounded the over-64-bit decimal to a double

    row = _report_row(database, AnalyserScope.for_run(run), "duplicates", engine, tmp_path).rows[0]
    assert row["duplicate_groups"] == 1
    # Both ids are unrecoverably rounded, so each entry is conservatively its own physical copy.
    assert row["redundant_bytes"] == 1024


# --- engine parity and bulk-load scale ---------------------------------------------------------


def _build_scale_corpus(database, run, src, n):
    """``n`` files across repeating sizes/suffixes, half of them duplicates of a shared object."""
    conn = database.connect()
    _add_content(database, 1, size=4096)
    rows = []
    links = []
    for i in range(n):
        suffix = ".txt" if i % 2 == 0 else ".dat"
        size = 4096 if i % 2 == 0 else (i % 503) + 1
        rows.append(
            (
                run,
                src,
                "/synthetic",
                f"/synthetic/dir{i % 97}/f-{i:07d}{suffix}",
                f"dir{i % 97}/f-{i:07d}{suffix}",
                f"f-{i:07d}{suffix}",
                suffix,
                size,
                100 + (i % 7),
                i,
            )
        )
    conn.executemany(
        """INSERT INTO filesystem_entries(scan_run_id,source_root_id,source_root,absolute_path,
           relative_path,name,suffix,entry_type,size_bytes,scan_status,device_id,inode_or_file_id)
           VALUES(?,?,?,?,?,?,?, 'file',?, 'OK',?,?)""",
        rows,
    )
    for row in conn.execute(
        "SELECT id FROM filesystem_entries WHERE scan_run_id=? AND suffix='.txt'", (run,)
    ).fetchall():
        links.append((int(row["id"]), 1))
    conn.executemany(
        """INSERT INTO entry_content_links(entry_id,content_object_id,link_status,
           size_verified,hash_verified) VALUES(?,?, 'VERIFIED',1,1)""",
        links,
    )
    conn.commit()


@pytest.mark.skipif(not duckdb_available(), reason="duckdb not installed")
def test_engines_agree_across_reports(database, tmp_path):
    """The DuckDB copy and the SQLite reference return identical rows for every report."""
    run = _new_run(database)
    src = _source_root(database)
    _build_scale_corpus(database, run, src, 45_000)  # crosses several bulk-load batches
    scope = AnalyserScope.for_run(run)
    for report in duckdb_analytics.REPORT_NAMES:
        sqlite_rows = run_analytics(
            database, scope, report, engine="sqlite", scratch_dir=tmp_path
        ).rows
        duck_rows = run_analytics(
            database, scope, report, engine="duckdb", scratch_dir=tmp_path
        ).rows
        assert duck_rows == sqlite_rows, report


@pytest.mark.parametrize("engine", ENGINES)
def test_bulk_load_handles_multiple_batches(database, tmp_path, engine):
    """A corpus larger than the load batch loads correctly and the summary totals are exact."""
    run = _new_run(database)
    src = _source_root(database)
    n = duckdb_analytics._LOAD_BATCH * 2 + 123
    _build_scale_corpus(database, run, src, n)

    summary = _report_row(database, AnalyserScope.for_run(run), "summary", engine, tmp_path).rows[0]
    assert summary["entries"] == n
    assert summary["files"] == n
    expected_bytes = sum(4096 if i % 2 == 0 else (i % 503) + 1 for i in range(n))
    assert summary["file_bytes"] == expected_bytes


def test_duckdb_copy_is_configured_offline(database, tmp_path, monkeypatch):
    """The DuckDB connection must disable extension autoinstall/autoload — no network, ever."""
    duckdb = pytest.importorskip("duckdb")
    run = _new_run(database)
    src = _source_root(database)
    _add_content(database, 1, size=10)
    a = _add_entry(database, run, src, path="/synthetic/a", size=10, device_id=1, inode=1)
    b = _add_entry(database, run, src, path="/synthetic/b", size=10, device_id=1, inode=2)
    for entry in (a, b):
        _link(database, entry, 1)
    _commit(database)

    captured: dict = {}
    real_connect = duckdb.connect

    def capturing_connect(*args, **kwargs):
        captured.update(kwargs.get("config") or {})
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(duckdb, "connect", capturing_connect)
    result = run_analytics(
        database, AnalyserScope.for_run(run), "duplicates", engine="duckdb", scratch_dir=tmp_path
    )
    assert captured.get("autoinstall_known_extensions") is False
    assert captured.get("autoload_known_extensions") is False
    assert result.rows[0]["redundant_bytes"] == 10
