"""Deleting a filesystem_entries row with ``foreign_keys=ON`` must seek, not scan.

With FK enforcement on, every ``DELETE FROM filesystem_entries WHERE id=?`` makes SQLite prove no
surviving row still references the deleted id. Three referencing columns had no leading index, so
each delete degraded to a full table SCAN per deleted row (the dominant cost of snapshot prune):

  * ``filesystem_entries.parent_entry_id`` (the self-reference) — fell back to a COVERING SCAN of
    ``idx_entries_run_parent_name``, which only leads with ``scan_run_id``;
  * ``canonical_overrides.canonical_entry_id`` — full SCAN of canonical_overrides;
  * ``canonical_assignments.entry_id`` — full SCAN of canonical_assignments.

Each case EXPLAINs the *real* FK-enforced delete, drops its index to confirm the plan degrades to a
SCAN, then confirms the targeted index turns the FK check into a seek. A final case proves integrity
is preserved: the delete still cascades/forbids exactly as before.
"""

import pytest

# (index name, CREATE statement, table that is SCANned when the index is absent).
CASES = [
    (
        "idx_entries_parent",
        ("CREATE INDEX idx_entries_parent ON filesystem_entries(parent_entry_id) "
        "WHERE parent_entry_id IS NOT NULL"),
        "filesystem_entries",
    ),
    (
        "idx_canonical_overrides_entry",
        "CREATE INDEX idx_canonical_overrides_entry ON canonical_overrides(canonical_entry_id)",
        "canonical_overrides",
    ),
    (
        "idx_canonical_assignments_entry",
        ("CREATE INDEX idx_canonical_assignments_entry ON canonical_assignments(entry_id) "
        "WHERE entry_id IS NOT NULL"),
        "canonical_assignments",
    ),
]

DELETE = "DELETE FROM filesystem_entries WHERE id=?"


def _plan(conn, sql: str, params=()) -> str:
    return " ".join(row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def _scans(plan: str, table: str) -> bool:
    return f"SCAN {table}" in plan


@pytest.mark.parametrize("index,create_sql,table", CASES, ids=[case[0] for case in CASES])
def test_fk_delete_seeks_not_scans(database, index, create_sql, table):
    conn = database.connect()
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "FK enforcement must be on"

    conn.execute(f"DROP INDEX IF EXISTS {index}")
    before = _plan(conn, DELETE, (1,))
    assert index not in before, f"{index} used before it existed?\nplan: {before}"
    assert _scans(before, table), (
        f"expected a full SCAN of {table} for the FK check without {index}\nplan: {before}"
    )

    conn.execute(create_sql)
    after = _plan(conn, DELETE, (1,))
    assert index in after, f"{index} not chosen by the FK check after creation\nplan: {after}"
    assert not _scans(after, table), (
        f"{table} still SCANned for the FK check with {index} present\nplan: {after}"
    )


def test_all_three_indexes_exist_after_initialize(database):
    """initialize() creates all three on a fresh database (not only in the test above)."""
    conn = database.connect()
    names = {row["name"] for row in conn.execute("PRAGMA index_list('filesystem_entries')")}
    names |= {row["name"] for row in conn.execute("PRAGMA index_list('canonical_overrides')")}
    names |= {row["name"] for row in conn.execute("PRAGMA index_list('canonical_assignments')")}
    for index, _create, _table in CASES:
        assert index in names, f"{index} missing after initialize()"


def _seed(conn):
    """A minimal parent/child tree plus the two canonical references to a child entry."""
    conn.execute(
        "INSERT INTO scan_runs(id,source_root,source_root_fingerprint,status) "
        "VALUES(1,'/src','fp','COMPLETE')"
    )
    conn.execute(
        "INSERT INTO filesystem_entries(id,scan_run_id,parent_entry_id,source_root,"
        "absolute_path,relative_path,name,entry_type) "
        "VALUES(1,1,NULL,'/src','/src','.','root','directory')"
    )
    conn.execute(
        "INSERT INTO filesystem_entries(id,scan_run_id,parent_entry_id,source_root,"
        "absolute_path,relative_path,name,entry_type) "
        "VALUES(2,1,1,'/src','/src/a','a','a','file')"
    )
    conn.execute(
        "INSERT INTO exact_duplicate_groups(id,full_hash,size_bytes,member_count) "
        "VALUES(1,'h',10,2)"
    )
    conn.execute(
        "INSERT INTO canonical_overrides(id,duplicate_group_id,canonical_entry_id) VALUES(1,1,2)"
    )
    conn.execute(
        "INSERT INTO canonical_assignments(id,target_group_type,target_group_id,"
        "canonical_role,entry_id) VALUES(1,'DUPLICATE_GROUP',1,'PRIMARY',2)"
    )
    conn.commit()


def test_integrity_preserved_restrict_and_cascade(database):
    """The indexes are an optimisation only: the FK semantics themselves are unchanged."""
    conn = database.connect()
    _seed(conn)

    # Still referenced by canonical_overrides/assignments -> delete is forbidden.
    with pytest.raises(Exception, match="FOREIGN KEY"):
        conn.execute(DELETE, (2,))
    conn.rollback()

    # Deleting a referenced parent is forbidden while the child survives.
    with pytest.raises(Exception, match="FOREIGN KEY"):
        conn.execute(DELETE, (1,))
    conn.rollback()

    # Clear the references, then the child deletes cleanly.
    conn.execute("DELETE FROM canonical_overrides")
    conn.execute("DELETE FROM canonical_assignments")
    conn.execute(DELETE, (2,))
    conn.execute(DELETE, (1,))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM filesystem_entries").fetchone()[0] == 0
