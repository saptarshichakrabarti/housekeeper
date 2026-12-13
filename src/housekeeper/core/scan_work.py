"""Durable per-directory work rows for the scan walk.

The walk used to persist its resume point as one JSON list of every pending directory, rewritten at
each flush: O(pending) bytes per commit, dropped entirely above 100,000 directories (a full re-walk).
Each directory is now a row keyed by ``(scan_run_id, relative_path)`` with a state:

``PENDING``  discovered, not yet started.
``LEASED``   being read; its rows may be partly committed. Abandoned leases are reclaimed on resume.
``DONE``     fully read, and every row for it committed in the same transaction that marks it.
``FAILED``   its listing could not be read; retried when the run is resumed.

All changes are buffered in memory and applied inside the scan's own flush transaction, after the
entry upsert, so child work, entry rows and completion marks commit together or not at all. A
directory is therefore never DONE unless its entries are durable, and never lost: a crash leaves it
PENDING or LEASED and resume replays it. Replay is idempotent because entries are upserted; entries a
replayed directory no longer contains are removed when it completes (reconciliation).

Reconciliation is bounded in memory for a directory of *any* size. A replayed directory's current
direct-entry names are streamed to a durable staging table (``scan_reconcile_seen``, on the main
database file, not an in-memory temp table) as they are read — one batch of rows per flush, never an
unbounded in-process set. When the directory completes, a set-based SQL anti-join removes the
committed direct children whose names are absent from the staging rows, together with each of their
subtrees (orphan descendants), and the directory's staging rows are then dropped. The whole
operation lands in the same flush transaction that marks the directory DONE, so a crash mid-replay
simply leaves it LEASED and the next resume redoes it from scratch (its stale staging rows are
cleared when it is re-leased, so repeated interruptions cannot make the staging table grow without
bound).

The legacy ``scan_runs.frontier_json`` is still read, once, to resume a run interrupted by an older
version; those directories are copied into work rows and the column is cleared.
"""

from __future__ import annotations

import uuid

from ..path_utils import descendant_path_range

#: Appended to a path to form the exclusive upper bound of its subtree range, mirroring
#: :func:`descendant_path_range` but computed inside SQL so a whole set of vanished paths is staged
#: and deleted set-based rather than one Python-side DELETE per row. ``\U0010ffff`` is the largest
#: code point, so ``path || '/' || this`` sorts after every ``path/<child>`` under BINARY collation.
_SUBTREE_HIGH_SUFFIX = "/\U0010ffff"


class ScanIncomplete(RuntimeError):
    """The walk ended with directories still pending or leased: the run must not be finalised."""


class DirectoryWork:
    def __init__(self, database, run_id: int) -> None:
        self.db = database
        self.run_id = run_id
        self.owner = uuid.uuid4().hex
        self._replay: set[str] = set()
        # When the resume has no work rows and no usable legacy frontier it falls back to a full
        # re-walk from the root. The interrupted run's entries are still committed, so *every*
        # directory re-walked must be replayed and reconciled, not just a known frontier: this flag
        # makes every lease a replay and every rediscovered child a table-checked enqueue.
        self._replay_all = False
        self._inserts: list[tuple] = []
        self._leases: list[tuple] = []
        # Directories (re-)leased as replays this flush: their stale staging rows from an earlier,
        # interrupted attempt are dropped before the fresh seen-names of this attempt are inserted.
        self._replay_leases: list[str] = []
        # Streamed direct-entry names of replayed directories, as (run_id, directory, name); flushed
        # to the staging table each apply() so the in-process buffer is never larger than one batch.
        self._seen: list[tuple[int, str, str]] = []
        # Completed directories as (relative_path, replayed): a replayed one is reconciled on apply.
        self._done: list[tuple[str, bool]] = []
        self._failed: list[tuple] = []

    # ------------------------------------------------------------------ start

    def _ensure_staging(self, connection) -> None:
        """Create the durable reconciliation staging table and its lookup index if absent.

        A real table on the main database file, deliberately not ``TEMP``: ``temp_store=MEMORY`` is
        set on this connection, so a temp table would hold every name of a huge directory in RAM —
        exactly the unbounded growth this design removes. A persistent table spills to disk and keeps
        memory bounded for a directory of any size; its rows are transient and cleared as they are
        consumed (and wholesale on run completion), so it never becomes durable clutter.
        """
        connection.execute(
            "CREATE TABLE IF NOT EXISTS scan_reconcile_seen("
            "scan_run_id INTEGER NOT NULL, directory TEXT NOT NULL, name TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_reconcile_seen "
            "ON scan_reconcile_seen(scan_run_id,directory,name)"
        )
        # Vanished direct children (and dir-replaced-by-file orphan roots) of a reconciling
        # directory are staged here with their precomputed subtree bounds so the subsequent
        # entry/work deletes are set-based range joins over an index, not one DELETE per row held
        # in an unbounded in-process list. ``include_self`` distinguishes a child removed outright
        # (1) from one kept but stripped of a stale subtree (0, a directory now replaced by a file).
        connection.execute(
            "CREATE TABLE IF NOT EXISTS scan_reconcile_gone("
            "scan_run_id INTEGER NOT NULL, directory TEXT NOT NULL, path TEXT NOT NULL, "
            "low TEXT NOT NULL, high TEXT NOT NULL, include_self INTEGER NOT NULL)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_reconcile_gone "
            "ON scan_reconcile_gone(scan_run_id,directory)"
        )
        # The whole-tree replay fallback must survive its own interruption. ``_replay_all`` was once
        # an in-process flag only, so a crash mid-fallback lost it: the resume saw work rows and
        # treated the re-walk as incremental, leasing freshly rediscovered (attempt=0, PENDING)
        # directories as pristine and never reconciling their vanished children. A single durable
        # row per run records the fallback, read back on every resume and cleared only when the run
        # is finalised (discard) or a fresh/renewed fallback resets the walk.
        connection.execute(
            "CREATE TABLE IF NOT EXISTS scan_reconcile_replay_all(scan_run_id INTEGER PRIMARY KEY)"
        )

    def begin(
        self, resuming: bool, legacy_frontier: list[tuple[str, bool]] | None = None
    ) -> list[tuple[str, bool]]:
        """Return the directories to walk first as ``(relative_path, hidden)`` pairs.

        A fresh run seeds the root. A resumed run reclaims abandoned leases and failed directories as
        pending (they are replays), keeps DONE ones out of the walk, and falls back to the legacy
        frontier, then to a full walk from the root, when no work rows exist.
        """
        connection = self.db.connect()
        self._ensure_staging(connection)
        if resuming:
            # A fallback re-walk interrupted earlier left this durable witness: restore it before any
            # early return so every lease this attempt is a replay, including directories only now
            # rediscovered as pristine PENDING rows.
            if self.db.fetch_one(
                "SELECT 1 FROM scan_reconcile_replay_all WHERE scan_run_id=?", (self.run_id,)
            ):
                self._replay_all = True
            rows = self.db.fetch_all(
                "SELECT relative_path,hidden,state,attempt FROM scan_directory_work "
                "WHERE scan_run_id=? ORDER BY relative_path",
                (self.run_id,),
            )
            if rows:
                start = [
                    (r["relative_path"], bool(r["hidden"]))
                    for r in rows
                    if r["state"] != "DONE"
                ]
                # The replay-required bit must survive *repeated* crashes, so it is read from the
                # durable row, not reset. Any non-DONE directory that was ever started (LEASED or
                # FAILED, hence attempt>0) is a replay until it finally completes: its listing may be
                # partly committed, so it must be re-read and reconciled. Resetting the state to
                # PENDING here — as an earlier version did — lost that bit on the second resume, so a
                # directory interrupted twice was treated as pristine and its vanished entries were
                # never reconciled.
                self._replay = {
                    r["relative_path"]
                    for r in rows
                    if r["state"] != "DONE" and (r["state"] in ("LEASED", "FAILED") or r["attempt"])
                }
                # Reclaim dead leases for hygiene only (a new owner is stamped on re-lease); the
                # state is deliberately left LEASED so the replay bit above stays readable.
                connection.execute(
                    "UPDATE scan_directory_work SET lease_owner=NULL "
                    "WHERE scan_run_id=? AND state='LEASED'",
                    (self.run_id,),
                )
                return start
            if legacy_frontier:
                # The old frontier lists directories that may be partly staged: treat as replays.
                self._replay = {rel for rel, _ in legacy_frontier}
                connection.executemany(
                    "INSERT OR IGNORE INTO scan_directory_work(scan_run_id,relative_path,hidden,state) "
                    "VALUES(?,?,?,'PENDING')",
                    [(self.run_id, rel, int(hidden)) for rel, hidden in legacy_frontier],
                )
                # The old build enumerated the root before it ever wrote a frontier past it, so unless
                # the root itself is still pending, record it as DONE: the root-loss guard in
                # verify_finished needs that witness, and the frontier format never carried it.
                if not any(rel == "" for rel, _ in legacy_frontier):
                    connection.execute(
                        "INSERT OR IGNORE INTO scan_directory_work(scan_run_id,relative_path,hidden,state)"
                        " VALUES(?,'',0,'DONE')",
                        (self.run_id,),
                    )
                connection.execute(
                    "UPDATE scan_runs SET frontier_json=NULL WHERE id=?", (self.run_id,)
                )
                return list(legacy_frontier)
            # Resuming, but neither work rows nor a usable legacy frontier survive (a first
            # interruption before any batch, or a frontier that was dropped as over-large or is
            # corrupt). Fall back to a full re-walk from the root — but the interrupted run's
            # entries are still committed, so this is a replay of the whole tree, not a pristine
            # scan. Mark every re-walked directory a replay so descendants that disappeared since
            # the interruption (including a directory replaced by a file, and the stale work rows
            # of a vanished subtree) are reconciled away rather than left as orphans. The committed
            # filesystem_entries are deliberately kept: they are the record reconciliation diffs
            # against. Only the work rows and transient staging are reset.
            self._replay_all = True
        connection.execute("DELETE FROM scan_directory_work WHERE scan_run_id=?", (self.run_id,))
        connection.execute("DELETE FROM scan_reconcile_seen WHERE scan_run_id=?", (self.run_id,))
        connection.execute("DELETE FROM scan_reconcile_gone WHERE scan_run_id=?", (self.run_id,))
        connection.execute(
            "DELETE FROM scan_reconcile_replay_all WHERE scan_run_id=?", (self.run_id,)
        )
        # Persist the fallback bit durably so a crash mid-re-walk resumes as a replay, not as a
        # pristine incremental scan. A fresh run (or a re-reset fallback) cleared the row just above
        # and only the fallback re-inserts it.
        if self._replay_all:
            connection.execute(
                "INSERT INTO scan_reconcile_replay_all(scan_run_id) VALUES(?)", (self.run_id,)
            )
        connection.execute(
            "INSERT INTO scan_directory_work(scan_run_id,relative_path,hidden,state) "
            "VALUES(?,'',0,'PENDING')",
            (self.run_id,),
        )
        return [("", False)]

    # ---------------------------------------------------------------- buffering

    def enqueue(self, relative_path: str, hidden: bool, *, replaying: bool = False) -> bool:
        """Record a newly discovered child; ``False`` means it is already known and must not be queued.

        Only a replayed parent can rediscover a child that already has a row, so only then is the
        table consulted.
        """
        if replaying and self.db.fetch_one(
            "SELECT 1 FROM scan_directory_work WHERE scan_run_id=? AND relative_path=?",
            (self.run_id, relative_path),
        ):
            return False
        self._inserts.append((self.run_id, relative_path, int(hidden)))
        return True

    def lease(self, relative_path: str) -> bool:
        """Mark a directory as being read; ``True`` when this is a replay of an earlier attempt."""
        self._leases.append((self.owner, self.run_id, relative_path))
        replay = self._replay_all or relative_path in self._replay
        self._replay.discard(relative_path)
        if replay:
            self._replay_leases.append(relative_path)
        return replay

    def record_seen(self, directory: str, name: str) -> None:
        """Note one current direct-entry name of a replayed directory for reconciliation.

        Buffered only until the next ``apply`` writes it to the staging table, so the live set of
        names never grows beyond one flush's worth regardless of how wide the directory is.
        """
        self._seen.append((self.run_id, directory, name))

    def complete(self, relative_path: str, replayed: bool = False) -> None:
        """The directory is fully read. ``replayed`` triggers vanished-entry reconciliation."""
        self._done.append((relative_path, replayed))

    def fail(self, relative_path: str, error: str) -> None:
        self._failed.append((error[:500], self.run_id, relative_path))

    # -------------------------------------------------------------------- apply

    def apply(self, connection) -> None:
        """Write buffered changes. Call inside the flush transaction, after the entry upsert."""
        if self._inserts:
            connection.executemany(
                "INSERT OR IGNORE INTO scan_directory_work(scan_run_id,relative_path,hidden,state) "
                "VALUES(?,?,?,'PENDING')",
                self._inserts,
            )
        if self._leases:
            connection.executemany(
                "UPDATE scan_directory_work SET state='LEASED',lease_owner=?,attempt=attempt+1,"
                "updated_at=CURRENT_TIMESTAMP WHERE scan_run_id=? AND relative_path=?",
                self._leases,
            )
        # A re-leased replay drops the staging rows of its earlier, interrupted attempt before any
        # of this attempt's names are recorded, so repeated interruptions cannot grow the table.
        if self._replay_leases:
            connection.executemany(
                "DELETE FROM scan_reconcile_seen WHERE scan_run_id=? AND directory=?",
                [(self.run_id, rel) for rel in self._replay_leases],
            )
        if self._seen:
            connection.executemany(
                "INSERT INTO scan_reconcile_seen(scan_run_id,directory,name) VALUES(?,?,?)",
                self._seen,
            )
        for relative_path, replayed in self._done:
            if replayed:
                self._reconcile(connection, relative_path)
        if self._done:
            connection.executemany(
                "UPDATE scan_directory_work SET state='DONE',lease_owner=NULL,last_error=NULL,"
                "updated_at=CURRENT_TIMESTAMP WHERE scan_run_id=? AND relative_path=?",
                [(self.run_id, rel) for rel, _ in self._done],
            )
        if self._failed:
            connection.executemany(
                "UPDATE scan_directory_work SET state='FAILED',lease_owner=NULL,last_error=?,"
                "updated_at=CURRENT_TIMESTAMP WHERE scan_run_id=? AND relative_path=?",
                self._failed,
            )
        self._inserts.clear()
        self._leases.clear()
        self._replay_leases.clear()
        self._seen.clear()
        self._done.clear()
        self._failed.clear()

    def _reconcile(self, connection, directory: str) -> None:
        """Remove committed state of a replayed directory that it no longer backs.

        Fully set-based and bounded in memory for a directory of any width. The surviving
        direct-entry names were streamed to ``scan_reconcile_seen``; this stages the paths to drop
        into ``scan_reconcile_gone`` (with their precomputed subtree bounds) and then deletes via
        indexed range joins, so there is no in-process name/path list of any size and no per-row
        DELETE loop. Two sources are staged:

        * **Vanished direct children** — a committed direct child whose name is absent from the
          seen names. The child and its whole subtree go (``include_self=1``).
        * **A directory replaced by a non-directory** — a direct child that *is* still present but
          was re-``stat``ed cleanly as something other than a directory. Its own *entry* row is kept
          (the upsert already refreshed it), but its now-stale *work* row — a file can never be
          walked — is removed along with its stale descendant subtree, which can never be re-walked
          now (``include_self=0``: the entry is kept, the work row and descendants go). An entry
          that could not be read this run (``scan_status='ERROR'``) is deliberately excluded: an
          unreadable directory makes no destructive assumption and keeps its subtree for the next
          resume. Such a child is staged only when it actually *has* committed descendant entries or
          a leftover work row (its own, for an emptied directory, or a descendant's) — the
          overwhelmingly common case (a plain file that was always a plain file) has neither, so
          staging it would just bloat ``scan_reconcile_gone`` with a row that deletes nothing. The
          descendant/work test is two indexed range probes, so the guard stays cheap.

        Each vanished child's entry rows *and* work rows are removed, and a replaced directory's own
        work row with its descendants' work rows, so a stale orphan subtree — entries or leftover
        work — cannot linger.

        The deletes are driven from the small, indexed ``scan_reconcile_gone`` rows. The two subtree
        shapes (the ``include_self`` exact row and the half-open descendant range) are split into
        ``UNION ALL`` branches rather than ``OR``-ed in one ``ON`` clause: an ``OR`` across an
        equality and a range defeats the index, so the planner fell back to scanning the whole run
        once per staged path (quadratic). Each branch is a single sargable predicate, and a
        ``CROSS JOIN`` fixes ``scan_reconcile_gone`` as the outer loop so each row resolves its
        target through the ``UNIQUE(scan_run_id,relative_path)`` index — an exact seek or one
        indexed range. The outer delete is then keyed: ``filesystem_entries`` by primary-key ``id``,
        ``scan_directory_work`` by its ``(scan_run_id,relative_path)`` primary key, so neither outer
        statement rescans the run.
        """
        low, high = descendant_path_range(directory)
        prefix_length = len(directory) + 1 if directory else 0
        # 1. Vanished direct children: name present last time, absent from this replay's seen names.
        connection.execute(
            "INSERT INTO scan_reconcile_gone"
            "(scan_run_id,directory,path,low,high,include_self) "
            "SELECT fe.scan_run_id,?,fe.relative_path,fe.relative_path||'/',fe.relative_path||?,1 "
            "FROM filesystem_entries fe "
            "WHERE fe.scan_run_id=? AND fe.relative_path>=? AND fe.relative_path<? "
            "AND instr(substr(fe.relative_path,?),'/')=0 "
            "AND NOT EXISTS (SELECT 1 FROM scan_reconcile_seen s "
            "WHERE s.scan_run_id=fe.scan_run_id AND s.directory=? AND s.name=fe.relative_path)",
            (directory, _SUBTREE_HIGH_SUFFIX, self.run_id, low, high, prefix_length + 1, directory),
        )
        # 2. A directory replaced by a cleanly-read non-directory: keep the child, strip its orphans.
        #    Staged only when it still carries committed descendant entries or leftover work rows —
        #    a child that never had a subtree has nothing to strip, so staging it would be waste.
        connection.execute(
            "INSERT INTO scan_reconcile_gone"
            "(scan_run_id,directory,path,low,high,include_self) "
            "SELECT fe.scan_run_id,?,fe.relative_path,fe.relative_path||'/',fe.relative_path||?,0 "
            "FROM filesystem_entries fe "
            "WHERE fe.scan_run_id=? AND fe.relative_path>=? AND fe.relative_path<? "
            "AND instr(substr(fe.relative_path,?),'/')=0 "
            "AND fe.entry_type<>'directory' AND fe.scan_status='OK' "
            "AND EXISTS (SELECT 1 FROM scan_reconcile_seen s "
            "WHERE s.scan_run_id=fe.scan_run_id AND s.directory=? AND s.name=fe.relative_path) "
            "AND (EXISTS (SELECT 1 FROM filesystem_entries d "
            "WHERE d.scan_run_id=fe.scan_run_id "
            "AND d.relative_path>=fe.relative_path||'/' AND d.relative_path<fe.relative_path||?) "
            "OR EXISTS (SELECT 1 FROM scan_directory_work w "
            "WHERE w.scan_run_id=fe.scan_run_id "
            "AND w.relative_path>=fe.relative_path AND w.relative_path<fe.relative_path||?))",
            (
                directory,
                _SUBTREE_HIGH_SUFFIX,
                self.run_id,
                low,
                high,
                prefix_length + 1,
                directory,
                _SUBTREE_HIGH_SUFFIX,
                _SUBTREE_HIGH_SUFFIX,
            ),
        )
        # Keyed set-based deletes. UNION ALL splits the two subtree shapes so each branch is a single
        # sargable predicate over the UNIQUE(scan_run_id,relative_path) index; CROSS JOIN pins the
        # small staging table as the outer loop, and the outer DELETE matches by primary key.
        connection.execute(
            "DELETE FROM filesystem_entries WHERE id IN ("
            "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
            "ON fe.scan_run_id=g.scan_run_id AND fe.relative_path=g.path "
            "WHERE g.scan_run_id=? AND g.directory=? AND g.include_self=1 "
            "UNION ALL "
            "SELECT fe.id FROM scan_reconcile_gone g CROSS JOIN filesystem_entries fe "
            "ON fe.scan_run_id=g.scan_run_id "
            "AND fe.relative_path>=g.low AND fe.relative_path<g.high "
            "WHERE g.scan_run_id=? AND g.directory=?)",
            (self.run_id, directory, self.run_id, directory),
        )
        connection.execute(
            "DELETE FROM scan_directory_work WHERE scan_run_id=? AND relative_path IN ("
            "SELECT w.relative_path FROM scan_reconcile_gone g CROSS JOIN scan_directory_work w "
            "ON w.scan_run_id=g.scan_run_id AND w.relative_path=g.path "
            "WHERE g.scan_run_id=? AND g.directory=? "
            "UNION ALL "
            "SELECT w.relative_path FROM scan_reconcile_gone g CROSS JOIN scan_directory_work w "
            "ON w.scan_run_id=g.scan_run_id "
            "AND w.relative_path>=g.low AND w.relative_path<g.high "
            "WHERE g.scan_run_id=? AND g.directory=?)",
            (self.run_id, self.run_id, directory, self.run_id, directory),
        )
        # The directory's staging rows have served their purpose; drop them so neither table grows.
        connection.execute(
            "DELETE FROM scan_reconcile_gone WHERE scan_run_id=? AND directory=?",
            (self.run_id, directory),
        )
        connection.execute(
            "DELETE FROM scan_reconcile_seen WHERE scan_run_id=? AND directory=?",
            (self.run_id, directory),
        )

    # ------------------------------------------------------------------- finish

    def outstanding(self) -> int:
        row = self.db.fetch_one(
            "SELECT COUNT(*) n FROM scan_directory_work WHERE scan_run_id=? "
            "AND state IN ('PENDING','LEASED')",
            (self.run_id,),
        )
        return int(row["n"]) if row else 0

    def root_enumerated(self) -> bool:
        """True once the root directory itself was read (its work row reached DONE).

        A run whose root could not be enumerated has no inventory at all — publishing it would make
        an empty snapshot current and lose the previous complete scan. The root's own row is the
        single durable witness that the top of the tree was actually listed.
        """
        row = self.db.fetch_one(
            "SELECT state FROM scan_directory_work WHERE scan_run_id=? AND relative_path=''",
            (self.run_id,),
        )
        return row is not None and row["state"] == "DONE"

    def verify_finished(self) -> None:
        """Refuse to finalise a run with unread directories or a root that could not be enumerated."""
        left = self.outstanding()
        if left:
            raise ScanIncomplete(f"scan walk ended with {left} directories still outstanding")
        if not self.root_enumerated():
            raise ScanIncomplete("scan root could not be enumerated; refusing to publish an empty inventory")

    def discard(self, connection) -> None:
        """Drop the finished run's DONE rows; FAILED rows stay as the record of what was unreadable."""
        connection.execute(
            "DELETE FROM scan_directory_work WHERE scan_run_id=? AND state='DONE'", (self.run_id,)
        )
        # The reconciliation staging rows are transient scratch for the walk; none are needed once
        # the run is finalised, so clear every one for this run regardless of how the walk ended.
        connection.execute(
            "DELETE FROM scan_reconcile_seen WHERE scan_run_id=?", (self.run_id,)
        )
        connection.execute(
            "DELETE FROM scan_reconcile_gone WHERE scan_run_id=?", (self.run_id,)
        )
        connection.execute(
            "DELETE FROM scan_reconcile_replay_all WHERE scan_run_id=?", (self.run_id,)
        )
