"""Versioned directory parent/name edges keyed by reliable physical identity, for rename tracking.

The membership model (``delta_membership``) tracks *path* identity: when a directory is renamed, every
descendant path changes, so the whole subtree reads as a storm of removals-and-additions. That is the
right answer for the entry digest (legacy parity depends on it), but it loses the one fact a reviewer
cares about — that a single directory *moved*. This module keeps that fact in a parallel, additive
structure so nothing in the digest, the change log or the stored inventory has to change.

Model
-----
``delta_edge`` is one versioned edge per directory, keyed by the directory's **physical identity**
``device|file_id`` rather than by its path. Each open interval records the directory's parent identity
(``parent_key``; ``''`` for a top-level directory under the scan root) and its own ``name`` as the
filesystem reported it this generation. A generation only ever opens an edge, closes one, or — for a
directory whose physical identity persisted under a different parent or name — closes the old interval
and opens a new one. That close/open pair *is* the rename, discoverable long after the scan that made it.

Only directories with a trustworthy physical identity (a real device and inode, not the synthetic ids
``walk`` assigns to entries whose device/inode could not be read) are tracked, and only when their
parent is itself trackable or the scan root. Without reliable identity we cannot claim two directories
seen in different scans are the same one, so we decline to — the same conservative rule the version
interning already follows. An unknown-id directory high in the tree therefore leaves its subtree
untracked for that generation rather than inviting a false rename.

Resolution
----------
A path is reconstructed by climbing ``parent_key`` to the root and joining the names, entirely in SQL
with a recursive CTE. The climb carries the set of identities already visited and refuses to re-enter
one: a corrupt or inode-reused chain that points back into itself yields *no* path instead of looping
forever. That is the cycle guard the task requires, and it keeps a single malformed edge from hanging
the reader.

Rollback and prune reuse the same interval arithmetic as memberships: undo deletes the intervals a
generation opened and reopens the ones it closed; prune forgets intervals closed at or before the
oldest retained generation, which no retained reader can still see.
"""

from __future__ import annotations

import sqlite3

#: Appended to ``store.SCHEMA``. A ``WITHOUT ROWID`` temporal table keyed by physical directory
#: identity, so at any generation at most one interval per ``dir_key`` is open.
EDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS delta_edge(
  source_id INTEGER NOT NULL, dir_key TEXT NOT NULL, node_id INTEGER NOT NULL,
  parent_key TEXT NOT NULL, name TEXT NOT NULL,
  valid_from INTEGER NOT NULL, valid_to INTEGER,
  PRIMARY KEY(source_id, dir_key, valid_from)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_delta_edge_open ON delta_edge(source_id, dir_key) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_delta_edge_to ON delta_edge(valid_to) WHERE valid_to IS NOT NULL;
"""


def build_edges(conn: sqlite3.Connection, source_id: int, generation: int, baseline: bool) -> int:
    """Open, move and close directory edges for the run staged in ``delta_obs``; return moves recorded.

    Set-based throughout: the observed directories are staged once, the previous open edges snapshotted
    once, and the add/move/remove classification is a handful of bulk statements — no per-directory
    round trip. Requires ``delta_obs`` (with ``node_id`` resolved), ``delta_node`` and, for removal
    suppression, ``delta_unreadable`` to exist; ``walk`` guarantees all three before calling.
    """
    # Stage this run's trackable directories: a real device and inode, and a parent that is either the
    # scan root or itself a trackable directory. ``file_id<0`` marks the synthetic id ``walk`` assigns to
    # an entry whose physical identity could not be read, so it is excluded here.
    conn.execute("DROP TABLE IF EXISTS delta_diredge")
    conn.execute(
        "CREATE TEMP TABLE delta_diredge("
        "dir_key TEXT PRIMARY KEY, node_id INTEGER, parent_key TEXT, name TEXT)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO delta_diredge(dir_key,node_id,parent_key,name) "
        "SELECT o.device_id||'|'||o.file_id,o.node_id,"
        "CASE WHEN instr(o.path,'/')=0 THEN '' ELSE "
        "(SELECT p.device_id||'|'||p.file_id FROM delta_obs p WHERE p.path=hk_dirname(o.path) "
        "AND p.entry_type='directory' AND p.device_id>=0 AND p.file_id>=0) END,"
        "hk_basename(o.path) "
        "FROM delta_obs o WHERE o.entry_type='directory' AND o.device_id>=0 AND o.file_id>=0"
    )
    # A non-root directory whose parent has no trustworthy identity cannot be placed in the physical
    # forest, so we do not claim an edge for it this generation (the CASE above left its parent_key NULL).
    conn.execute("DELETE FROM delta_diredge WHERE parent_key IS NULL")

    conn.execute("DROP TABLE IF EXISTS delta_edge_open")
    conn.execute(
        "CREATE TEMP TABLE delta_edge_open AS SELECT dir_key,node_id,parent_key,name "
        "FROM delta_edge WHERE source_id=? AND valid_to IS NULL",
        (source_id,),
    )
    conn.execute("CREATE INDEX IF NOT EXISTS temp.idx_delta_edge_open ON delta_edge_open(dir_key)")

    # NEW: a directory identity with no open edge.
    conn.execute(
        "INSERT INTO delta_edge(source_id,dir_key,node_id,parent_key,name,valid_from) "
        "SELECT ?,d.dir_key,d.node_id,d.parent_key,d.name,? FROM delta_diredge d "
        "WHERE NOT EXISTS(SELECT 1 FROM delta_edge_open k WHERE k.dir_key=d.dir_key)",
        (source_id, generation),
    )

    # MOVED: same identity, different parent or name — close the old interval, open the new one. Both
    # statements read the pre-mutation snapshot ``delta_edge_open``, so the close does not disturb the
    # open that follows it.
    moved = (
        "FROM delta_diredge d JOIN delta_edge_open k ON k.dir_key=d.dir_key "
        "WHERE d.parent_key<>k.parent_key OR d.name<>k.name"
    )
    conn.execute(
        f"UPDATE delta_edge SET valid_to=? WHERE source_id=? AND valid_to IS NULL AND dir_key IN "
        f"(SELECT d.dir_key {moved})",
        (generation, source_id),
    )
    conn.execute(
        "INSERT INTO delta_edge(source_id,dir_key,node_id,parent_key,name,valid_from) "
        f"SELECT ?,d.dir_key,d.node_id,d.parent_key,d.name,? {moved}",
        (source_id, generation),
    )
    moved_count = int(conn.execute(f"SELECT COUNT(*) n {moved}").fetchone()["n"])

    # Refresh ``node_id`` on an open edge whose directory was re-observed under a new path node without
    # its own parent/name changing — which happens when an *ancestor* was renamed. Keeping it pointed at
    # the current node means the removal suppression below reads the right path, and prune never strands
    # an open edge on a node it deleted (a current directory's node is retained by its open membership).
    # A node can only go stale in the generation its ancestor moves, so when nothing moved this is skipped
    # entirely — an unchanged rescan does no per-directory work here.
    if moved_count:
        conn.execute(
            "UPDATE delta_edge SET node_id="
            "(SELECT d.node_id FROM delta_diredge d WHERE d.dir_key=delta_edge.dir_key) "
            "WHERE source_id=? AND valid_to IS NULL AND dir_key IN (SELECT dir_key FROM delta_diredge) "
            "AND node_id<>(SELECT d.node_id FROM delta_diredge d WHERE d.dir_key=delta_edge.dir_key)",
            (source_id,),
        )

    # REMOVED: an edge whose identity is not observed now. Two cases are *not* removals and are kept
    # open: the directory path is still present but its device/inode became unreadable this run (a
    # transient id gap, not a deletion — we keep the last identity we were sure of rather than churn the
    # edge), and a directory under a subtree this run could not read (unobserved, not gone; same prefix
    # test memberships use). The baseline has no prior edges, so nothing can be removed.
    if not baseline:
        gone = (
            "FROM delta_edge_open k JOIN delta_node n ON n.id=k.node_id "
            "WHERE NOT EXISTS(SELECT 1 FROM delta_diredge d WHERE d.dir_key=k.dir_key) "
            "AND NOT EXISTS(SELECT 1 FROM delta_obs o WHERE o.path=n.path AND o.entry_type='directory') "
            "AND NOT EXISTS(SELECT 1 FROM delta_unreadable u "
            "WHERE n.path=u.prefix OR substr(n.path,1,length(u.prefix)+1)=u.prefix||'/')"
        )
        conn.execute(
            f"UPDATE delta_edge SET valid_to=? WHERE source_id=? AND valid_to IS NULL AND dir_key IN "
            f"(SELECT k.dir_key {gone})",
            (generation, source_id),
        )
    return moved_count


def undo_edges(conn: sqlite3.Connection, source_id: int, generation: int) -> None:
    """Inverse of ``build_edges`` for one generation: drop intervals it opened, reopen ones it closed."""
    conn.execute("DELETE FROM delta_edge WHERE source_id=? AND valid_from=?", (source_id, generation))
    conn.execute(
        "UPDATE delta_edge SET valid_to=NULL WHERE source_id=? AND valid_to=?", (source_id, generation)
    )


def prune_edges(conn: sqlite3.Connection, source_id: int, oldest: int) -> int:
    """Forget edge intervals closed at or before ``oldest``; no retained reader can see them. Returns rows."""
    return conn.execute(
        "DELETE FROM delta_edge WHERE source_id=? AND valid_to IS NOT NULL AND valid_to<=?",
        (source_id, oldest),
    ).rowcount


#: The edge window open *at* a generation, and the one open *just before* its mutations. ``renamed_...``
#: resolves the new path against the first and the old path against the second.
_WINDOW_AT = "valid_from<=? AND (valid_to IS NULL OR valid_to>?)"
_WINDOW_BEFORE = "valid_from<? AND (valid_to IS NULL OR valid_to>=?)"


def _resolve_paths(
    conn: sqlite3.Connection, source_id: int, window: str, generation: int
) -> dict[str, str]:
    """Full relative path of every directory in one edge window, keyed by ``dir_key``.

    The climb walks ``parent_key`` to the root, prefixing each ancestor name, carrying the identities
    already seen in ``seen`` and refusing to re-enter one. A chain that loops never reaches ``cur=''``
    and so contributes no path — the cycle guard — instead of spinning.
    """
    sql = (
        "WITH RECURSIVE e(dir_key,parent_key,name) AS ("
        f"SELECT dir_key,parent_key,name FROM delta_edge WHERE source_id=? AND {window}),"
        "climb(origin,cur,path,seen) AS ("
        "SELECT dir_key,parent_key,name,'/'||dir_key||'/' FROM e "
        "UNION ALL "
        "SELECT c.origin,p.parent_key,p.name||'/'||c.path,c.seen||p.dir_key||'/' "
        "FROM climb c JOIN e p ON p.dir_key=c.cur "
        "WHERE c.cur<>'' AND instr(c.seen,'/'||p.dir_key||'/')=0) "
        "SELECT origin,path FROM climb WHERE cur=''"
    )
    return {
        row["origin"]: row["path"]
        for row in conn.execute(sql, (source_id, generation, generation))
    }


def renamed_directories(
    conn: sqlite3.Connection, source_id: int, generation: int
) -> list[dict[str, str]]:
    """Directories whose physical identity persisted at ``generation`` under a new parent or name.

    Returns ``{'dir_key', 'old_path', 'new_path'}`` for each, resolved with the cycle-guarded climb and
    ordered by new path. A rename is an identity with an interval closed at this generation *and* a new
    one opened at it; a pure add (opened only) or a pure remove (closed only) is not a rename.
    """
    marked = conn.execute(
        "SELECT a.dir_key dir_key FROM delta_edge a JOIN delta_edge b "
        "ON a.source_id=b.source_id AND a.dir_key=b.dir_key "
        "WHERE a.source_id=? AND a.valid_to=? AND b.valid_from=?",
        (source_id, generation, generation),
    ).fetchall()
    if not marked:
        return []
    before = _resolve_paths(conn, source_id, _WINDOW_BEFORE, generation)
    after = _resolve_paths(conn, source_id, _WINDOW_AT, generation)
    out: list[dict[str, str]] = []
    for row in marked:
        key = row["dir_key"]
        old, new = before.get(key), after.get(key)
        if old is not None and new is not None and old != new:
            out.append({"dir_key": key, "old_path": old, "new_path": new})
    out.sort(key=lambda d: d["new_path"])
    return out


def directory_path(
    conn: sqlite3.Connection, source_id: int, dir_key: str, generation: int
) -> str | None:
    """Resolve one directory identity's path at ``generation`` (cycle-guarded), or ``None`` if unplaced."""
    return _resolve_paths(conn, source_id, _WINDOW_AT, generation).get(dir_key)
