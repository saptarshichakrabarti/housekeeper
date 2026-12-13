"""Shadow inventory store: generations, path nodes, physical file versions and membership intervals.

Model
-----
``delta_node``        path identity, ``(source, parent, name)``. Names are kept exactly as the filesystem
                      reports them (no case folding); ``path`` is the derived relative path, stored once
                      when the node is created.
``delta_version``     immutable observation evidence for one physical file state: type, size, nanosecond
                      modification and change times, device and platform file id, link count, and who
                      observed it. Never keyed by inode alone.
``delta_membership``  ``(node, version, valid_from, valid_to)``. A path holds one version at a time; a
                      generation ``G`` sees rows with ``valid_from <= G`` and ``valid_to`` null or ``> G``.
``delta_generation``  a scan. It is written as ``STAGING`` and becomes visible only when promoted, in one
                      small transaction that moves the source's ``current_generation`` pointer.
``delta_change``      what a generation added, changed or removed, and nothing else.
``delta_dirty``       derived-work keys a change invalidates, deduplicated per generation and stage.
                      One row per affected object in each downstream stage: ``content`` and ``parser``
                      (physical content groups, keyed ``version:<id>``), ``size`` (size cohorts, keyed
                      ``size:<bytes>``), ``directory`` (ancestor folder rollups, keyed ``path:<p>``) and
                      ``review`` (keeper decisions, keyed ``node:<id>``). Both ends of a change are
                      queued: the new content/size for an addition or change, the vacated content/size
                      for a change or removal.
``delta_edge``        versioned directory parent/name edges keyed by physical identity, for rename
                      tracking; defined and maintained in ``edges.py``, alongside this inventory.
``delta_content``     verified content evidence keyed by the physical content key
                      (type, size, mtime, device, file id), so it survives renames and metadata-only
                      changes without being copied.

Because a staging generation only ever *adds* rows and *closes* intervals at its own number, an old reader
at generation ``N`` sees exactly what it saw before, and an abandoned staging generation is undone by
deleting its rows and reopening the intervals it closed.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import edges

SCHEMA = """
CREATE TABLE IF NOT EXISTS delta_source(
  id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, root_path TEXT NOT NULL,
  current_generation INTEGER NOT NULL DEFAULT 0,
  revision INTEGER NOT NULL DEFAULT 0,
  volume_json TEXT NOT NULL DEFAULT '{}',
  journal_cursor TEXT);
CREATE TABLE IF NOT EXISTS delta_generation(
  source_id INTEGER NOT NULL REFERENCES delta_source(id), number INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('STAGING','CURRENT','SUPERSEDED','ABANDONED','PRUNED')),
  baseline INTEGER NOT NULL DEFAULT 0,
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, promoted_at TEXT,
  entries_visited INTEGER NOT NULL DEFAULT 0, added INTEGER NOT NULL DEFAULT 0,
  changed INTEGER NOT NULL DEFAULT 0, removed INTEGER NOT NULL DEFAULT 0,
  unreadable_json TEXT NOT NULL DEFAULT '[]',
  base_generation INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(source_id, number)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS delta_node(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, parent_id INTEGER NOT NULL,
  name TEXT NOT NULL, path TEXT NOT NULL,
  UNIQUE(source_id, parent_id, name));
CREATE INDEX IF NOT EXISTS idx_delta_node_path ON delta_node(source_id, path);
CREATE TABLE IF NOT EXISTS delta_version(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL,
  entry_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
  device_id INTEGER NOT NULL, file_id INTEGER NOT NULL, nlink INTEGER NOT NULL,
  provenance TEXT NOT NULL DEFAULT 'scan',
  UNIQUE(source_id, entry_type, size_bytes, mtime_ns, ctime_ns, device_id, file_id, nlink));
CREATE TABLE IF NOT EXISTS delta_membership(
  node_id INTEGER NOT NULL, version_id INTEGER NOT NULL,
  valid_from INTEGER NOT NULL, valid_to INTEGER,
  PRIMARY KEY(node_id, valid_from)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_delta_membership_from ON delta_membership(valid_from);
CREATE INDEX IF NOT EXISTS idx_delta_membership_to ON delta_membership(valid_to) WHERE valid_to IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_delta_membership_version ON delta_membership(version_id);
CREATE TABLE IF NOT EXISTS delta_change(
  source_id INTEGER NOT NULL, generation INTEGER NOT NULL, node_id INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('NEW','CHANGED','METADATA_CHANGED','REMOVED','MOVED')),
  old_version_id INTEGER, new_version_id INTEGER,
  PRIMARY KEY(source_id, generation, node_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS delta_dirty(
  source_id INTEGER NOT NULL, generation INTEGER NOT NULL, stage TEXT NOT NULL,
  object_key TEXT NOT NULL, reason TEXT NOT NULL,
  PRIMARY KEY(source_id, generation, stage, object_key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS delta_content(
  source_id INTEGER NOT NULL, content_key TEXT NOT NULL,
  algorithm TEXT NOT NULL, full_hash TEXT NOT NULL, verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  provenance TEXT NOT NULL DEFAULT 'full-read',
  PRIMARY KEY(source_id, content_key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS delta_decision(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, node_id INTEGER NOT NULL,
  version_id INTEGER NOT NULL, decision TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
"""

#: Columns that identify content for a staleness check. ctime is included: a file rewritten in place
#: with its mtime restored changes only its metadata-change time, and by stat alone that is
#: indistinguishable from a silent modification — so a changed ctime is treated as content that can no
#: longer be trusted, and any decision on it goes stale. Link count stays out: an extra hard link does
#: not change the bytes. This is fail-closed: a needless re-review is cheaper than trusting stale content.
CONTENT_COLUMNS = ("entry_type", "size_bytes", "mtime_ns", "ctime_ns", "device_id", "file_id")


def content_key(entry_type: str, size: int, mtime_ns: int, device: int, file_id: int) -> str:
    return f"{entry_type}|{size}|{mtime_ns}|{device}|{file_id}"


def _basename(path: str) -> str:
    """Last path component. Relative paths always use ``/`` (see ``safe_relative_path``)."""
    return path.rsplit("/", 1)[-1]


def _dirname(path: str) -> str:
    """Parent path, or ``''`` for a top-level entry."""
    return path.rsplit("/", 1)[0] if "/" in path else ""


@dataclass
class GenerationResult:
    source_id: int
    generation: int
    baseline: bool
    visited: int = 0
    added: int = 0
    changed: int = 0
    removed: int = 0
    moved: int = 0
    unreadable: tuple[str, ...] = ()
    promoted: bool = False


class DeltaStore:
    """One SQLite file holding the shadow inventory of any number of sources."""

    def __init__(self, path: Path | str, *, fault_hook: Callable[[str], None] | None = None):
        self.path = Path(path)
        self.fault_hook = fault_hook
        self.conn = sqlite3.connect(self.path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute("PRAGMA cache_size=-65536")
        self.conn.executescript(SCHEMA)
        self.conn.executescript(edges.EDGE_SCHEMA)
        # Heal a store created before base_generation existed (the shadow store is disposable, but a
        # persisted one must not lose the stale-stage guard on upgrade).
        if "base_generation" not in {
            r[1] for r in self.conn.execute("PRAGMA table_info(delta_generation)")
        }:
            self.conn.execute(
                "ALTER TABLE delta_generation ADD COLUMN base_generation INTEGER NOT NULL DEFAULT 0"
            )
        # Path helpers used by the set-based walk and rollback rescheduling.
        self.conn.create_function("hk_basename", 1, _basename, deterministic=True)
        self.conn.create_function("hk_dirname", 1, _dirname, deterministic=True)

    def close(self) -> None:
        self.conn.close()

    # --------------------------------------------------------------- transactions

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    @contextmanager
    def write_transaction(self) -> Iterator[None]:
        """Lock before reading state that determines which generations may be modified."""
        if self.conn.in_transaction:
            # Nested helpers share their caller's commit or rollback.
            yield
            return
        self.begin()
        try:
            yield
            self.commit()
        except BaseException:
            self.rollback()
            raise

    def fault(self, point: str) -> None:
        if self.fault_hook:
            self.fault_hook(point)

    # -------------------------------------------------------------------- sources

    def ensure_source(self, fingerprint: str, root_path: str) -> int:
        self.conn.execute(
            "INSERT INTO delta_source(fingerprint,root_path) VALUES(?,?) "
            "ON CONFLICT(fingerprint) DO UPDATE SET root_path=excluded.root_path",
            (fingerprint, root_path),
        )
        return int(
            self.conn.execute(
                "SELECT id FROM delta_source WHERE fingerprint=?", (fingerprint,)
            ).fetchone()["id"]
        )

    def source(self, source_id: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM delta_source WHERE id=?", (source_id,)).fetchone()

    def current_generation(self, source_id: int) -> int:
        return int(self.source(source_id)["current_generation"])

    def revision(self, source_id: int) -> int:
        """Monotonic promotion counter. Pruning old generations never lowers or reuses it."""
        return int(self.source(source_id)["revision"])

    # ---------------------------------------------------------------- generations

    def recover(self, source_id: int) -> int:
        """Undo every staging generation left by an interrupted scan. Returns how many were undone."""
        with self.write_transaction():
            stale = self.conn.execute(
                "SELECT number FROM delta_generation WHERE source_id=? AND status='STAGING' "
                "ORDER BY number DESC",
                (source_id,),
            ).fetchall()
            for row in stale:
                self._undo(source_id, int(row["number"]))
            return len(stale)

    def _undo(self, source_id: int, number: int) -> None:
        c = self.conn
        c.execute(
            "DELETE FROM delta_membership WHERE valid_from=? AND node_id IN "
            "(SELECT id FROM delta_node WHERE source_id=?)",
            (number, source_id),
        )
        c.execute(
            "UPDATE delta_membership SET valid_to=NULL WHERE valid_to=? AND node_id IN "
            "(SELECT id FROM delta_node WHERE source_id=?)",
            (number, source_id),
        )
        c.execute("DELETE FROM delta_change WHERE source_id=? AND generation=?", (source_id, number))
        c.execute("DELETE FROM delta_dirty WHERE source_id=? AND generation=?", (source_id, number))
        # Directory edges move with the intervals they shadow: drop the ones this generation opened and
        # reopen the ones it closed, so an abandoned or rolled-back generation leaves no stray rename.
        edges.undo_edges(c, source_id, number)
        c.execute(
            "UPDATE delta_generation SET status='ABANDONED' WHERE source_id=? AND number=?",
            (source_id, number),
        )

    def start_generation(self, source_id: int) -> tuple[int, bool]:
        """Open the next staging generation. ``baseline`` is true when nothing is current yet."""
        with self.write_transaction():
            self.recover(source_id)
            row = self.conn.execute(
                "SELECT COALESCE(MAX(number),0) n FROM delta_generation WHERE source_id=?", (source_id,)
            ).fetchone()
            number = int(row["n"]) + 1
            base = self.current_generation(source_id)
            baseline = base == 0
            # Record the generation this stage was built upon. If the current pointer moves before this
            # stage is promoted (another promotion, or a rollback), the stage is stale and promotion is
            # refused — see ``promote``.
            self.conn.execute(
                "INSERT INTO delta_generation(source_id,number,status,baseline,base_generation) "
                "VALUES(?,?,'STAGING',?,?)",
                (source_id, number, int(baseline), base),
            )
            return number, baseline

    def promote(self, result: GenerationResult, volume: dict | None = None) -> None:
        """Make a staged generation current in one short transaction. Readers move together or not at all."""
        source_id, number = result.source_id, result.generation
        self.begin()
        try:
            # A stage is promotable only if the generation it was built upon is still current. If the
            # pointer moved since (another promotion, or a rollback), this stage describes a diff from an
            # inventory no reader sees, and promoting it would leave a path with two visible versions.
            # One joined read, so the guard costs a single statement per promotion.
            stage = self.conn.execute(
                "SELECT g.status status,g.base_generation base,s.current_generation current "
                "FROM delta_generation g JOIN delta_source s ON s.id=g.source_id "
                "WHERE g.source_id=? AND g.number=?",
                (source_id, number),
            ).fetchone()
            if stage is None or stage["status"] != "STAGING":
                raise RuntimeError("generation is not staging; refusing to promote")
            if int(stage["base"]) != int(stage["current"]):
                raise RuntimeError("staged generation is stale (its base is no longer current); refusing to promote")
            self.conn.execute(
                "UPDATE delta_generation SET status='SUPERSEDED' WHERE source_id=? AND status='CURRENT'",
                (source_id,),
            )
            self.conn.execute(
                "UPDATE delta_generation SET status='CURRENT',promoted_at=CURRENT_TIMESTAMP,"
                "entries_visited=?,added=?,changed=?,removed=?,unreadable_json=? "
                "WHERE source_id=? AND number=? AND status='STAGING'",
                (
                    result.visited,
                    result.added,
                    result.changed,
                    result.removed,
                    json.dumps(list(result.unreadable)),
                    source_id,
                    number,
                ),
            )
            if self.conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("generation is not staging; refusing to promote")
            self.conn.execute(
                "UPDATE delta_source SET current_generation=?,revision=revision+1,volume_json=? WHERE id=?",
                (number, json.dumps(volume or {}, sort_keys=True), source_id),
            )
            self.fault("before_promote_commit")
            self.commit()
        except BaseException:
            self.rollback()
            raise
        result.promoted = True

    def rollback_to(self, source_id: int, number: int) -> None:
        """Point readers back at an earlier retained generation (the old reader keeps working)."""
        with self.write_transaction():
            row = self.conn.execute(
                "SELECT status FROM delta_generation WHERE source_id=? AND number=?", (source_id, number)
            ).fetchone()
            # Only a generation that was actually promoted is a valid target. A staging (never promoted) or
            # abandoned generation was never a consistent inventory a reader saw, so rolling back into it
            # would expose a half-built or discarded state.
            if row is None or row["status"] not in ("CURRENT", "SUPERSEDED"):
                raise ValueError(f"generation {number} is not available")
            # Undo any unpublished intervals first, while their base still exists.
            self.recover(source_id)
            later = [
                int(r["number"])
                for r in self.conn.execute(
                    "SELECT number FROM delta_generation WHERE source_id=? AND number>? "
                    "AND status IN ('CURRENT','SUPERSEDED') ORDER BY number DESC",
                    (source_id, number),
                )
            ]
            # Derived results computed against the generations being undone are now wrong for the
            # restored inventory. Stage the touched nodes and the versions those generations made
            # current, set-based, before their change rows are deleted, so the invalidated analysis can
            # be rescheduled against what is restored without a per-node query or a Python collection.
            self.conn.execute("DROP TABLE IF EXISTS reb_node")
            self.conn.execute("DROP TABLE IF EXISTS reb_ver")
            in_later = ",".join("?" * len(later))
            if later:
                self.conn.execute(
                    f"CREATE TEMP TABLE reb_node AS SELECT DISTINCT node_id FROM delta_change "
                    f"WHERE source_id=? AND generation IN ({in_later})",
                    (source_id, *later),
                )
                self.conn.execute(
                    f"CREATE TEMP TABLE reb_ver AS SELECT DISTINCT new_version_id version_id "
                    f"FROM delta_change WHERE source_id=? AND generation IN ({in_later}) "
                    f"AND new_version_id IS NOT NULL",
                    (source_id, *later),
                )
            else:
                self.conn.execute("CREATE TEMP TABLE reb_node(node_id INTEGER)")
                self.conn.execute("CREATE TEMP TABLE reb_ver(version_id INTEGER)")
            for g in later:
                self._undo(source_id, g)
            self.conn.execute(
                "UPDATE delta_generation SET status='CURRENT' WHERE source_id=? AND number=?",
                (source_id, number),
            )
            self.conn.execute(
                "UPDATE delta_source SET current_generation=?,revision=revision+1 WHERE id=?",
                (number, source_id),
            )
            self._reschedule(source_id, number)
            self.conn.execute("DROP TABLE IF EXISTS reb_node")
            self.conn.execute("DROP TABLE IF EXISTS reb_ver")

    def _reschedule(self, source_id: int, number: int) -> None:
        """Re-dirty the derived work a rollback invalidated, from the staged ``reb_node``/``reb_ver``.

        Both ends of every undone change are scheduled, set-based: the content version (and its ``parser``
        output and ``size`` cohort) each undone generation had vacated, and the one restored at ``number``
        for a node that still exists there; the ``review`` decision on every touched node; and the
        ``directory`` rollup of every ancestor of a touched path. This mirrors a forward generation's
        ``_enqueue_dirty`` so a rollback and a re-scan invalidate exactly the same downstream work.
        """
        c = self.conn
        # ``reb_ver`` is the version each undone generation had made current (now vacated); the open
        # membership of a surviving ``reb_node`` at ``number`` is the version restored under it. Both feed
        # the content- and parser-stage groups and the size cohorts they belong to.
        for stage, key in (("content", "version:"), ("parser", "version:")):
            c.execute(
                f"INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
                f"SELECT ?,?,'{stage}','{key}'||version_id,'rolled back' FROM reb_ver "
                "WHERE version_id IS NOT NULL",
                (source_id, number),
            )
            c.execute(
                f"INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
                f"SELECT ?,?,'{stage}','{key}'||m.version_id,'rolled back' FROM delta_membership m "
                "JOIN reb_node r ON r.node_id=m.node_id "
                "WHERE m.valid_from<=? AND (m.valid_to IS NULL OR m.valid_to>?)",
                (source_id, number, number, number),
            )
        c.execute(
            "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            "SELECT ?,?,'size','size:'||v.size_bytes,'rolled back' FROM reb_ver r "
            "JOIN delta_version v ON v.id=r.version_id WHERE r.version_id IS NOT NULL",
            (source_id, number),
        )
        c.execute(
            "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            "SELECT ?,?,'size','size:'||v.size_bytes,'rolled back' FROM delta_membership m "
            "JOIN reb_node r ON r.node_id=m.node_id JOIN delta_version v ON v.id=m.version_id "
            "WHERE m.valid_from<=? AND (m.valid_to IS NULL OR m.valid_to>?)",
            (source_id, number, number, number),
        )
        c.execute(
            "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            "SELECT ?,?,'review','node:'||node_id,'rolled back' FROM reb_node",
            (source_id, number),
        )
        c.execute(
            "WITH RECURSIVE ancestor(p) AS ("
            "SELECT hk_dirname(n.path) FROM reb_node r JOIN delta_node n ON n.id=r.node_id "
            "UNION SELECT hk_dirname(p) FROM ancestor WHERE p<>'') "
            "INSERT OR IGNORE INTO delta_dirty(source_id,generation,stage,object_key,reason) "
            "SELECT ?,?,'directory','path:'||p,'rolled back' FROM ancestor",
            (source_id, number),
        )

    # -------------------------------------------------------------------- reading

    def entries(self, source_id: int, generation: int | None = None) -> Iterator[sqlite3.Row]:
        """Every entry visible at ``generation`` (default: current), in path order."""
        at = self.current_generation(source_id) if generation is None else generation
        yield from self.conn.execute(
            "SELECT n.path path,v.entry_type entry_type,v.size_bytes size_bytes,v.mtime_ns mtime_ns,"
            "v.ctime_ns ctime_ns,v.device_id device_id,v.file_id file_id,v.nlink nlink "
            "FROM delta_membership m JOIN delta_node n ON n.id=m.node_id "
            "JOIN delta_version v ON v.id=m.version_id "
            "WHERE n.source_id=? AND m.valid_from<=? AND (m.valid_to IS NULL OR m.valid_to>?) "
            "ORDER BY n.path",
            (source_id, at, at),
        )

    def digest(self, source_id: int, generation: int | None = None) -> str:
        """Order-independent digest of the visible entries, for parity and rollback checks."""
        import hashlib

        h = hashlib.sha256()
        for r in self.entries(source_id, generation):
            h.update(
                f"{r['path']}\0{r['entry_type']}\0{r['size_bytes']}\0{r['mtime_ns']}\0{r['ctime_ns']}"
                f"\0{r['device_id']}\0{r['file_id']}\0{r['nlink']}\n".encode()
            )
        return h.hexdigest()

    def changes(self, source_id: int, generation: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT n.path path,c.kind kind FROM delta_change c JOIN delta_node n ON n.id=c.node_id "
            "WHERE c.source_id=? AND c.generation=? ORDER BY n.path",
            (source_id, generation),
        ).fetchall()

    def directory_renames(self, source_id: int, generation: int) -> list[dict[str, str]]:
        """Directories whose physical identity persisted at ``generation`` under a new parent or name.

        Returns ``{'dir_key', 'old_path', 'new_path'}`` per rename, cycle-guarded. This is additive: a
        rename still appears in ``changes`` as the old path removed and the new one added (so the entry
        digest stays identical to the legacy inventory); this reader recovers the fact they are one move.
        """
        return edges.renamed_directories(self.conn, source_id, generation)

    def directory_path(self, source_id: int, dir_key: str, generation: int) -> str | None:
        """Resolve a directory identity's path at ``generation`` by its edges (cycle-guarded)."""
        return edges.directory_path(self.conn, source_id, dir_key, generation)

    # ------------------------------------------------------------- derived work

    def pending_work(self, source_id: int, stage: str) -> list[str]:
        """Distinct object keys in the current generation window that ``stage`` must recompute."""
        current = self.current_generation(source_id)
        return [
            r["object_key"]
            for r in self.conn.execute(
                "SELECT DISTINCT object_key FROM delta_dirty WHERE source_id=? AND stage=? "
                "AND generation<=? ORDER BY object_key",
                (source_id, stage, current),
            )
        ]

    def complete_work(self, source_id: int, stage: str, through_generation: int) -> int:
        cursor = self.conn.execute(
            "DELETE FROM delta_dirty WHERE source_id=? AND stage=? AND generation<=?",
            (source_id, stage, through_generation),
        )
        return cursor.rowcount

    # ----------------------------------------------------------- content evidence

    def record_content(
        self, source_id: int, key: str, algorithm: str, full_hash: str, provenance: str = "full-read"
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO delta_content(source_id,content_key,algorithm,full_hash,provenance) "
            "VALUES(?,?,?,?,?)",
            (source_id, key, algorithm, full_hash, provenance),
        )

    def content_for(self, source_id: int, key: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT algorithm,full_hash,provenance FROM delta_content WHERE source_id=? AND content_key=?",
            (source_id, key),
        ).fetchone()

    # ------------------------------------------------------------------ decisions

    def record_decision(self, source_id: int, path: str, decision: str) -> int:
        # Only the promoted current inventory is decidable. A path that exists solely in an un-promoted
        # staging generation is not yet real, so its membership (open, but above the current pointer) is
        # excluded by the generation window rather than by the bare ``valid_to IS NULL`` test.
        current = self.current_generation(source_id)
        row = self.conn.execute(
            "SELECT n.id node_id,m.version_id version_id FROM delta_node n "
            "JOIN delta_membership m ON m.node_id=n.id "
            "WHERE n.source_id=? AND n.path=? AND m.valid_from<=? AND (m.valid_to IS NULL OR m.valid_to>?)",
            (source_id, path, current, current),
        ).fetchone()
        if row is None:
            raise ValueError(f"{path} is not in the current inventory")
        cursor = self.conn.execute(
            "INSERT INTO delta_decision(source_id,node_id,version_id,decision) VALUES(?,?,?,?)",
            (source_id, row["node_id"], row["version_id"], decision),
        )
        return int(cursor.lastrowid or 0)

    def stale_decisions(self, source_id: int) -> list[sqlite3.Row]:
        """Decisions whose file is gone or whose content evidence differs from what was decided on."""
        current = self.current_generation(source_id)
        same = " AND ".join(f"nv.{c}=ov.{c}" for c in CONTENT_COLUMNS)
        return self.conn.execute(
            "SELECT d.id id,n.path path,d.decision decision FROM delta_decision d "
            "JOIN delta_node n ON n.id=d.node_id JOIN delta_version ov ON ov.id=d.version_id "
            "WHERE d.source_id=? AND NOT EXISTS("
            "SELECT 1 FROM delta_membership m JOIN delta_version nv ON nv.id=m.version_id "
            f"WHERE m.node_id=d.node_id AND m.valid_from<=? AND (m.valid_to IS NULL OR m.valid_to>?) AND {same}) "
            "ORDER BY n.path",
            (source_id, current, current),
        ).fetchall()

    # -------------------------------------------------------------------- pruning

    def prune(self, source_id: int, keep_last: int) -> dict[str, int]:
        """Forget history older than the newest ``keep_last`` retained generations.

        Intervals closed at or before the oldest retained generation are invisible to every retained
        reader, so they go; versions and nodes nothing references go with them. The revision counter
        is untouched, so a later promotion never reuses an old revision.
        """
        with self.write_transaction():
            keep_last = max(1, keep_last)
            numbers = [
                int(r["number"])
                for r in self.conn.execute(
                    "SELECT number FROM delta_generation WHERE source_id=? AND status IN ('CURRENT','SUPERSEDED') "
                    "ORDER BY number DESC LIMIT ?",
                    (source_id, keep_last),
                )
            ]
            if not numbers:
                return {"memberships": 0, "versions": 0, "nodes": 0, "generations": 0, "edges": 0}
            oldest = min(numbers)
            c = self.conn
            edges_pruned = edges.prune_edges(c, source_id, oldest)
            members = c.execute(
                "DELETE FROM delta_membership WHERE valid_to IS NOT NULL AND valid_to<=? AND node_id IN "
                "(SELECT id FROM delta_node WHERE source_id=?)",
                (oldest, source_id),
            ).rowcount
            # The retained window must still be able to read the history it kept: an interval that
            # began before the oldest retained generation is kept as is (valid_from is only a bound).
            c.execute(
                "DELETE FROM delta_change WHERE source_id=? AND generation<?", (source_id, oldest)
            )
            # Derived-work rows are NOT pruned by generation: a dirty row still present is work a
            # downstream stage has not completed yet (``complete_work`` deletes finished ones). Dropping
            # it because its generation aged out would silently forget analysis the pruned history still
            # owes. ``pending_work`` keeps returning it, since it windows by generation number, not status.
            gens = c.execute(
                "UPDATE delta_generation SET status='PRUNED' WHERE source_id=? AND number<? "
                "AND status IN ('CURRENT','SUPERSEDED','ABANDONED')",
                (source_id, oldest),
            ).rowcount
            versions = c.execute(
                "DELETE FROM delta_version WHERE source_id=? AND id NOT IN "
                "(SELECT version_id FROM delta_membership) AND id NOT IN "
                "(SELECT version_id FROM delta_decision) AND id NOT IN "
                "(SELECT old_version_id FROM delta_change WHERE old_version_id IS NOT NULL) AND id NOT IN "
                "(SELECT new_version_id FROM delta_change WHERE new_version_id IS NOT NULL) AND id NOT IN "
                # Outstanding content- or parser-stage work names a version by id; a vacated version whose
                # membership and change rows are gone is still owed to that work, so it must survive.
                "(SELECT CAST(substr(object_key,9) AS INTEGER) FROM delta_dirty "
                "WHERE source_id=? AND stage IN ('content','parser') AND object_key LIKE 'version:%')",
                (source_id, source_id),
            ).rowcount
            nodes = c.execute(
                "DELETE FROM delta_node WHERE source_id=? AND id NOT IN "
                "(SELECT node_id FROM delta_membership) AND id NOT IN "
                "(SELECT node_id FROM delta_decision) AND id NOT IN "
                "(SELECT node_id FROM delta_change) AND id NOT IN "
                # Outstanding review work names a node by id; it is owed that node even after its change
                # and membership rows age out, so keep it the same way a vacated version is kept above.
                "(SELECT CAST(substr(object_key,6) AS INTEGER) FROM delta_dirty "
                "WHERE source_id=? AND stage='review' AND object_key LIKE 'node:%') AND id NOT IN "
                "(SELECT parent_id FROM delta_node WHERE source_id=?)",
                (source_id, source_id, source_id),
            ).rowcount
        return {
            "memberships": members,
            "versions": versions,
            "nodes": nodes,
            "generations": gens,
            "edges": edges_pruned,
        }
