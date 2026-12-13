"""Build one delta generation from a completed scan run, writing only what changed.

This is the change-proportional core of PR 6. It folds a scan run's committed inventory against the
previous current generation of the same source and persists only additions, removals and changed
versions — an unchanged rescan writes no new versions or memberships at all. The generation is staged
and promoted atomically, so a reader on the previous generation sees the old inventory until the
single promotion commit moves the pointer.

It reads the existing ``filesystem_entries`` (the legacy inventory) rather than the filesystem, so a
delta generation can be proven equal, entry for entry, to the legacy current inventory of the same
run — the parity gate the redesign requires before any cutover.

Scale
-----
The diff is computed with set operations in SQLite, not a per-file Python loop. The workspace database
is attached read-only and the run is staged into a temporary table; node and version interning, the
add/change/remove classification and the derived-work queue are all bulk statements whose working set
spills to disk under SQLite's page cache rather than growing an unbounded Python ``dict`` or ``set``,
and whose writes are proportional to the change, not the inventory. There is no per-entry database
round trip. The previous open inventory is snapshotted into another temporary table — a disk-backed
set — instead of being read into memory with ``fetchall``.

Coverage
--------
A directory the scan could not read leaves its subtree unobserved this run. Those paths are *not*
inferred removed — doing so would delete a whole offline volume from the shadow inventory on a single
permission error. The unreadable directories are recorded in the generation's metadata so a reader can
see the inventory is known-incomplete for this run.

Time
----
Modification and metadata-change times are read as the genuine nanoseconds the scanner captured at
enumeration (``modified_at_ns`` / ``metadata_changed_at_ns``), falling back to the stored float seconds
only for inventories written before those columns existed. Reconstructing nanoseconds from seconds
loses the low digits on a nanosecond-resolution filesystem, so two genuinely distinct versions could
otherwise collapse to one.
"""

from __future__ import annotations

from . import edges
from .store import DeltaStore, GenerationResult

#: Genuine nanosecond expressions with a seconds fallback for pre-upgrade inventories. Identical on
#: both sides of the parity check, so a delta version equals the legacy entry it was folded from.
_MTIME_NS = "COALESCE(modified_at_ns, CAST(ROUND(modified_at*1000000000.0) AS INTEGER), 0)"
_CTIME_NS = "COALESCE(metadata_changed_at_ns, CAST(ROUND(metadata_changed_at*1000000000.0) AS INTEGER), 0)"


def delta_scan(
    store: DeltaStore,
    database,
    run_id: int,
    *,
    fingerprint: str,
    root_path: str,
    volume: dict | None = None,
    promote: bool = True,
) -> GenerationResult:
    """Fold scan run ``run_id`` into ``store`` as one generation; return what changed.

    Nodes and versions are interned (reused when identical), so a repeat scan of an unchanged tree adds
    no rows. A path present before and now with the same version keeps its open membership untouched; a
    changed version closes the old interval at this generation and opens a new one; a path gone this run
    closes its interval — unless it lies under a directory the scan could not read, in which case it is
    left open and the directory is recorded as unreadable. With ``promote`` the generation is made
    current in one short transaction.

    Alongside the membership intervals, ``edges.build_edges`` maintains versioned directory parent/name
    edges keyed by physical identity (see ``edges.py``): a directory that kept its device and inode but
    moved or was renamed is recorded as one edge move (``result.moved``) and recoverable via
    ``DeltaStore.directory_renames``, without disturbing the entry digest that proves legacy parity.
    """
    # An incomplete scan is not a basis for a generation: its inventory is partial, so folding it would
    # mark every unreached path removed. And the run must belong to the source being folded — a run of a
    # different drive carries a different fingerprint, and folding it into this source would replace one
    # drive's inventory with another's. Reject either before any generation row or pointer move exists.
    record = database.fetch_one(
        "SELECT status,source_root_fingerprint FROM scan_runs WHERE id=?", (run_id,)
    )
    if record is None or record[0] != "COMPLETE":
        raise ValueError(f"scan run {run_id} is not complete; refusing to build a delta generation")
    if record[1] != fingerprint:
        raise ValueError(
            f"scan run {run_id} belongs to source {record[1]!r}, not {fingerprint!r}; refusing to fold it"
        )

    source_id = store.ensure_source(fingerprint, root_path)
    conn = store.conn

    # ATTACH and DETACH may not run inside a transaction, so bracket the whole staging transaction
    # with them while the connection is in autocommit. The path helpers hk_basename/hk_dirname are
    # registered once on the store connection.
    conn.execute("ATTACH DATABASE ? AS legacy", (str(database.path),))
    try:
        with store.write_transaction():
            number, baseline = store.start_generation(source_id)
            result = GenerationResult(source_id=source_id, generation=number, baseline=baseline)
            _stage_run(conn, source_id, run_id, number)
            unreadable = _record_unreadable(conn, run_id)
            result.unreadable = unreadable
            _intern_versions(conn, source_id)
            _intern_nodes(conn, source_id)
            _classify(conn, source_id, number, baseline)
            result.moved = edges.build_edges(conn, source_id, number, baseline)
            _enqueue_dirty(conn, source_id, number)
            result.visited = int(conn.execute("SELECT COUNT(*) n FROM delta_obs").fetchone()["n"])
            counts = _change_counts(conn, source_id, number)
            result.added, result.changed, result.removed = counts
    finally:
        _drop_temporaries(conn)
        conn.execute("DETACH DATABASE legacy")

    if promote:
        store.promote(result, volume)
    return result


def _stage_run(conn, source_id: int, run_id: int, generation: int) -> None:
    """Stage every file-bearing entry of the run into a temporary table with resolved version columns.

    The synthetic root row (empty relative path) carries no file state and is skipped. ``node_id`` and
    ``version_id`` are filled in later once nodes and versions are interned.
    """
    conn.execute("DROP TABLE IF EXISTS delta_obs")
    conn.execute(
        "CREATE TEMP TABLE delta_obs("
        "path TEXT PRIMARY KEY, entry_type TEXT, size_bytes INTEGER, mtime_ns INTEGER, ctime_ns INTEGER,"
        "device_id INTEGER, file_id INTEGER, nlink INTEGER, node_id INTEGER, version_id INTEGER)"
    )
    conn.execute(
        "INSERT INTO delta_obs(path,entry_type,size_bytes,mtime_ns,ctime_ns,device_id,file_id,nlink) "
        "SELECT relative_path,entry_type,COALESCE(size_bytes,0),"
        f"{_MTIME_NS},{_CTIME_NS},"
        "COALESCE(device_id,-1),COALESCE(inode_or_file_id,-1),COALESCE(nlink,1) "
        "FROM legacy.filesystem_entries WHERE scan_run_id=? AND relative_path<>''",
        (run_id,),
    )
    # A file whose device or inode the scanner could not read has no trustworthy physical identity, so
    # two such files must never share a version just because their size and timestamps coincide (they
    # may be entirely different content). Give each a distinct synthetic file id, folding in the
    # generation so it also cannot repeat across scans: the same path re-observed next generation gets a
    # different id and so reads as changed. Without real ids we cannot claim it is the same physical
    # file, so it is re-evaluated every scan rather than assumed unchanged. (generation << 32) keeps the
    # per-generation and per-row parts from colliding for any realistic inventory.
    conn.execute(
        "UPDATE delta_obs SET file_id=-(? * 4294967296 + rowid) WHERE device_id=-1 OR file_id=-1",
        (generation,),
    )


def _record_unreadable(conn, run_id: int) -> tuple[str, ...]:
    """Collect the directories the scan could not list, for removal suppression and generation metadata."""
    conn.execute("DROP TABLE IF EXISTS delta_unreadable")
    conn.execute("CREATE TEMP TABLE delta_unreadable(prefix TEXT PRIMARY KEY)")
    conn.execute(
        "INSERT OR IGNORE INTO delta_unreadable(prefix) "
        "SELECT relative_path FROM legacy.scan_directory_work WHERE scan_run_id=? AND state='FAILED'",
        (run_id,),
    )
    return tuple(
        r["prefix"] for r in conn.execute("SELECT prefix FROM delta_unreadable ORDER BY prefix")
    )


def _intern_versions(conn, source_id: int) -> None:
    """Add the distinct physical versions this run observed that are not already stored, then resolve ids."""
    conn.execute(
        "INSERT OR IGNORE INTO delta_version(source_id,entry_type,size_bytes,mtime_ns,ctime_ns,"
        "device_id,file_id,nlink) SELECT ?,entry_type,size_bytes,mtime_ns,ctime_ns,device_id,file_id,nlink "
        "FROM (SELECT DISTINCT entry_type,size_bytes,mtime_ns,ctime_ns,device_id,file_id,nlink FROM delta_obs)",
        (source_id,),
    )
    conn.execute(
        "UPDATE delta_obs SET version_id=(SELECT v.id FROM delta_version v WHERE v.source_id=? "
        "AND v.entry_type=delta_obs.entry_type AND v.size_bytes=delta_obs.size_bytes "
        "AND v.mtime_ns=delta_obs.mtime_ns AND v.ctime_ns=delta_obs.ctime_ns "
        "AND v.device_id=delta_obs.device_id AND v.file_id=delta_obs.file_id AND v.nlink=delta_obs.nlink)",
        (source_id,),
    )


def _intern_nodes(conn, source_id: int) -> None:
    """Add path nodes this run introduced, parents before children, then resolve ids.

    A node's ``(parent, name)`` must be unique, so a node can only be inserted once its parent exists.
    Entries are inserted one depth level at a time (shallowest first); because the scanner records every
    directory as its own entry, a child's parent directory is always present a level up. This is a
    handful of bulk statements — one per directory depth — not a per-entry insert.
    """
    deepest = int(
        conn.execute(
            "SELECT COALESCE(MAX(length(path)-length(replace(path,'/',''))),-1) d FROM delta_obs"
        ).fetchone()["d"]
    )
    for depth in range(deepest + 1):
        conn.execute(
            "INSERT OR IGNORE INTO delta_node(source_id,parent_id,name,path) "
            "SELECT ?,COALESCE((SELECT p.id FROM delta_node p WHERE p.source_id=? AND p.path=hk_dirname(o.path)),0),"
            "hk_basename(o.path),o.path FROM delta_obs o "
            "WHERE (length(o.path)-length(replace(o.path,'/','')))=?",
            (source_id, source_id, depth),
        )
    conn.execute(
        "UPDATE delta_obs SET node_id=(SELECT n.id FROM delta_node n WHERE n.source_id=? AND n.path=delta_obs.path)",
        (source_id,),
    )
    conn.execute("CREATE INDEX IF NOT EXISTS temp.idx_delta_obs_node ON delta_obs(node_id)")


def _classify(conn, source_id: int, number: int, baseline: bool) -> None:
    """Record NEW/CHANGED/REMOVED changes and move the membership intervals, all set-based.

    The previous open inventory is snapshotted first, so every classification reads a fixed before-state
    regardless of the order the interval mutations are then applied.
    """
    conn.execute("DROP TABLE IF EXISTS delta_open")
    conn.execute(
        "CREATE TEMP TABLE delta_open AS SELECT m.node_id node_id,m.version_id version_id "
        "FROM delta_membership m JOIN delta_node n ON n.id=m.node_id "
        "WHERE n.source_id=? AND m.valid_to IS NULL",
        (source_id,),
    )
    conn.execute("CREATE INDEX IF NOT EXISTS temp.idx_delta_open_node ON delta_open(node_id)")

    # NEW: observed now, no open interval before.
    conn.execute(
        "INSERT INTO delta_change(source_id,generation,node_id,kind,new_version_id) "
        "SELECT ?,?,o.node_id,'NEW',o.version_id FROM delta_obs o "
        "WHERE NOT EXISTS(SELECT 1 FROM delta_open k WHERE k.node_id=o.node_id)",
        (source_id, number),
    )
    conn.execute(
        "INSERT INTO delta_membership(node_id,version_id,valid_from) "
        "SELECT o.node_id,o.version_id,? FROM delta_obs o "
        "WHERE NOT EXISTS(SELECT 1 FROM delta_open k WHERE k.node_id=o.node_id)",
        (number,),
    )

    # CHANGED: observed now and before, under a different version.
    changed = "FROM delta_obs o JOIN delta_open k ON k.node_id=o.node_id WHERE o.version_id<>k.version_id"
    conn.execute(
        "INSERT INTO delta_change(source_id,generation,node_id,kind,old_version_id,new_version_id) "
        f"SELECT ?,?,o.node_id,'CHANGED',k.version_id,o.version_id {changed}",
        (source_id, number),
    )
    conn.execute(
        f"UPDATE delta_membership SET valid_to=? WHERE valid_to IS NULL AND node_id IN "
        f"(SELECT o.node_id {changed})",
        (number,),
    )
    conn.execute(
        "INSERT INTO delta_membership(node_id,version_id,valid_from) "
        f"SELECT o.node_id,o.version_id,? {changed}",
        (number,),
    )

    # REMOVED: open before, not observed now — except under a directory this run could not read, whose
    # subtree is unobserved, not gone. The baseline has no prior inventory, so nothing can be removed.
    if baseline:
        return
    gone = (
        "FROM delta_open k JOIN delta_node n ON n.id=k.node_id "
        "WHERE NOT EXISTS(SELECT 1 FROM delta_obs o WHERE o.node_id=k.node_id) "
        "AND NOT EXISTS(SELECT 1 FROM delta_unreadable u "
        "WHERE n.path=u.prefix OR substr(n.path,1,length(u.prefix)+1)=u.prefix||'/')"
    )
    conn.execute(
        "INSERT INTO delta_change(source_id,generation,node_id,kind,old_version_id) "
        f"SELECT ?,?,k.node_id,'REMOVED',k.version_id {gone}",
        (source_id, number),
    )
    conn.execute(
        f"UPDATE delta_membership SET valid_to=? WHERE valid_to IS NULL AND node_id IN (SELECT k.node_id {gone})",
        (number,),
    )


def _enqueue_dirty(conn, source_id: int, number: int) -> None:
    """Record the derived work this generation's changes invalidate, deduplicated per stage.

    Both ends of every change are queued so a downstream stage recomputes exactly what moved and nothing
    else:

    * ``content`` and ``parser`` — the physical content group of each touched version (keyed by version
      id): the new version of an added or changed file, the old version of a changed or removed one,
      since the group each belonged to no longer contains it. Parser output is keyed by content the same
      way, so a second path to identical bytes never triggers a second parse.
    * ``size`` — the size cohort each touched version sits in (keyed by byte size): the new size of an
      added or changed file and the vacated size of a changed or removed one, so a size-partitioned
      planner re-examines only the cohorts whose membership moved.
    * ``review`` — the keeper decision on each touched path (keyed by node id): an added path needs a
      decision, a changed or removed one voids the decision recorded against it.
    * ``directory`` — the rollup of every ancestor folder of a touched path, up to the root.

    Every statement is a single set-based insert over this generation's change rows — no per-node query.
    """
    # content + parser: new version for additions/changes, vacated version for changes/removals.
    for stage in ("content", "parser"):
        conn.execute(
            f"INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            f"SELECT ?,?,'{stage}','version:'||c.new_version_id,'new content version' FROM delta_change c "
            "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('NEW','CHANGED') "
            "AND c.new_version_id IS NOT NULL",
            (source_id, number, source_id, number),
        )
        conn.execute(
            f"INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            f"SELECT ?,?,'{stage}','version:'||c.old_version_id,'vacated content version' FROM delta_change c "
            "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('CHANGED','REMOVED') "
            "AND c.old_version_id IS NOT NULL",
            (source_id, number, source_id, number),
        )
    # size cohorts: new size for additions/changes, vacated size for changes/removals.
    conn.execute(
        "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
        "SELECT ?,?,'size','size:'||v.size_bytes,'new size cohort' FROM delta_change c "
        "JOIN delta_version v ON v.id=c.new_version_id "
        "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('NEW','CHANGED')",
        (source_id, number, source_id, number),
    )
    conn.execute(
        "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
        "SELECT ?,?,'size','size:'||v.size_bytes,'vacated size cohort' FROM delta_change c "
        "JOIN delta_version v ON v.id=c.old_version_id "
        "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('CHANGED','REMOVED')",
        (source_id, number, source_id, number),
    )
    # review: every touched path's keeper decision.
    conn.execute(
        "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
        "SELECT ?,?,'review','node:'||c.node_id,'path under review changed' FROM delta_change c "
        "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('NEW','CHANGED','REMOVED')",
        (source_id, number, source_id, number),
    )
    # directory: ancestor folder rollups.
    conn.execute(
        "WITH RECURSIVE ancestor(p) AS ("
        "SELECT hk_dirname(n.path) FROM delta_change c JOIN delta_node n ON n.id=c.node_id "
        "WHERE c.source_id=? AND c.generation=? AND c.kind IN ('NEW','CHANGED','REMOVED') "
        "UNION SELECT hk_dirname(p) FROM ancestor WHERE p<>'') "
        "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
        "SELECT ?,?,'directory','path:'||p,'descendant changed' FROM ancestor",
        (source_id, number, source_id, number),
    )


def _change_counts(conn, source_id: int, number: int) -> tuple[int, int, int]:
    row = conn.execute(
        "SELECT COALESCE(SUM(kind='NEW'),0) a,COALESCE(SUM(kind='CHANGED'),0) c,"
        "COALESCE(SUM(kind='REMOVED'),0) r FROM delta_change WHERE source_id=? AND generation=?",
        (source_id, number),
    ).fetchone()
    return int(row["a"]), int(row["c"]), int(row["r"])


def _drop_temporaries(conn) -> None:
    for name in ("delta_obs", "delta_open", "delta_unreadable", "delta_diredge", "delta_edge_open"):
        conn.execute(f"DROP TABLE IF EXISTS {name}")
