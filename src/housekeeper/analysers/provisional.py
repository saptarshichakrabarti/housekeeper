"""Opt-in progressive provisional reporting for standalone find-duplicates (PR 4).

As a one-drive duplicate search verifies content, this emits machine-readable JSONL progress to
stderr: the latency to the first verified duplicate group, and a verified-duplicate summary for
each size cohort the moment every candidate of that size has been resolved.

Everything reported here is *provisional* and purely informational. A provisional group is this
scan's verified-link evidence as it stands mid-run — never a durable duplicate group, and never
authority to move, delete, or decide anything. It writes nothing; it only reads committed links.

The numbers never overclaim. A size cohort is summarised only once all of its candidates are
resolved (verified link, read error, or sample-eliminated), so a reported verified group is a real
byte-for-byte duplicate. A file that could not be hashed is counted separately as ``errored_files``
and simply left out of the duplicate tally, which can only make the result a lower bound — never an
inflated one. Hard links to one inode count as a single physical copy, exactly as the final report
counts them, so ``redundant_bytes`` never claims space a delete would not actually free.

Scope: ``find_duplicates`` over a single scan run. The reporter reads only that run's entries via
one bounded, run-scoped aggregate per poll — it never scans the whole inventory and never issues a
separate query per size.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from typing import TextIO

from ..database import Database
from .sample_elimination import scope_key
from .scope import AnalyserScope

_LOG = logging.getLogger(__name__)

#: One run-scoped aggregate, grouped by size, computed per poll. ``cand`` resolves every candidate
#: entry (a file whose size is shared by at least one other file in the run) to verified / errored /
#: eliminated; ``per_content`` counts verified members and distinct physical files per content
#: object (hard-link mates collapse to one physical copy); the outer rows roll those up per size.
#: Named parameters are reused across the CTEs, so the scan run and scope key are bound once each.
_POLL_SQL = """
WITH cand AS (
  SELECT e.size_bytes AS size_bytes,
         e.id AS entry_id,
         e.device_id AS device_id,
         e.inode_or_file_id AS inode,
         l.content_object_id AS content_object_id,
         -- Grouping mirrors the final standalone report: a verified link on a cleanly-scanned file.
         CASE WHEN l.entry_id IS NOT NULL AND e.scan_status = 'OK' THEN 1 ELSE 0 END AS verified,
         CASE WHEN sig.entry_id IS NOT NULL THEN 1 ELSE 0 END AS errored,
         -- Resolution is broader than grouping: a hashed-but-not-OK file still counts as decided,
         -- so its cohort can complete rather than hang on it forever.
         CASE WHEN l.entry_id IS NOT NULL OR sig.entry_id IS NOT NULL OR se.entry_id IS NOT NULL
              THEN 1 ELSE 0 END AS resolved
  FROM filesystem_entries e
  LEFT JOIN entry_content_links l
         ON l.entry_id = e.id AND l.link_status = 'VERIFIED'
        AND l.hash_verified = 1 AND l.size_verified = 1
  LEFT JOIN file_signatures sig ON sig.entry_id = e.id AND sig.hash_status = 'ERROR'
  LEFT JOIN sample_eliminated se ON se.entry_id = e.id AND se.scope_key = :scope
  WHERE e.scan_run_id = :run AND e.entry_type = 'file'
    AND e.size_bytes IN (
      SELECT size_bytes FROM filesystem_entries
      WHERE scan_run_id = :run AND entry_type = 'file'
      GROUP BY size_bytes HAVING COUNT(*) > 1)
),
per_content AS (
  SELECT size_bytes, content_object_id,
         COUNT(*) AS verified_members,
         COUNT(DISTINCT CASE
                 WHEN device_id IS NOT NULL AND inode IS NOT NULL
                 THEN device_id || ':' || inode
                 ELSE 'entry:' || entry_id END) AS physical
  FROM cand
  WHERE verified = 1 AND content_object_id IS NOT NULL
  GROUP BY size_bytes, content_object_id
),
totals AS (
  SELECT size_bytes, COUNT(*) AS candidate_count,
         SUM(resolved) AS resolved_count, SUM(errored) AS errored_count
  FROM cand GROUP BY size_bytes
),
grp AS (
  SELECT size_bytes,
         SUM(CASE WHEN verified_members >= 2 THEN 1 ELSE 0 END) AS group_count,
         SUM(CASE WHEN verified_members >= 2 THEN verified_members ELSE 0 END) AS duplicate_files,
         SUM(CASE WHEN verified_members >= 2 THEN size_bytes * (physical - 1) ELSE 0 END)
             AS redundant_bytes
  FROM per_content GROUP BY size_bytes
)
SELECT t.size_bytes AS size_bytes,
       t.candidate_count AS candidate_count,
       t.resolved_count AS resolved_count,
       t.errored_count AS errored_count,
       COALESCE(g.group_count, 0) AS group_count,
       COALESCE(g.duplicate_files, 0) AS duplicate_files,
       COALESCE(g.redundant_bytes, 0) AS redundant_bytes
FROM totals t
LEFT JOIN grp g ON g.size_bytes = t.size_bytes
ORDER BY t.size_bytes
"""

#: ``data_version`` only advances when some *other* connection commits to the database. Sampled on
#: the loop's dedicated read connection, it tells us whether the inventory moved since the last poll,
#: so an unchanged drive never pays for a fresh inventory-sized aggregate.
_DATA_VERSION_SQL = "PRAGMA data_version"

#: How often (in VM opcodes) SQLite calls the progress handler mid-query. Small enough to notice a
#: stop request or a blown time budget promptly, large enough not to tax the aggregate itself.
_PROGRESS_OPS = 20000

_COHORT_COUNT_SQL = """
SELECT COUNT(*) AS cohorts, COALESCE(SUM(n), 0) AS candidates FROM (
  SELECT COUNT(*) AS n FROM filesystem_entries
  WHERE scan_run_id = :run AND entry_type = 'file'
  GROUP BY size_bytes HAVING COUNT(*) > 1)
"""

#: Attached to every terminal/summary event so a downstream reader can never mistake provisional
#: evidence for an authorised action.
_NOTE = (
    "provisional verified-duplicate evidence from this scan only; not a durable group and "
    "not authority to move, delete, or decide on any file"
)


class ProvisionalReporter:
    """Progressively report verified duplicates of one scan run as JSONL on stderr.

    Best-effort and read-only. Construct with the run id; call :meth:`start` just before hashing
    begins and :meth:`finish` once it returns (or rely on :meth:`close` to stop the poll thread on
    an error path). :meth:`poll` is also callable directly, which is how the tests drive it
    deterministically against an already-hashed run.
    """

    def __init__(
        self,
        database: Database,
        run_id: int,
        *,
        out: TextIO | None = None,
        poll_interval: float = 0.5,
        max_poll_interval: float = 4.0,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._database = database
        self._run_id = int(run_id)
        self._scope_key = scope_key(AnalyserScope.for_run(run_id))
        self._out = out
        self._poll_interval = max(0.0, float(poll_interval))
        # Adaptive backoff: an idle (unchanged) drive stretches the wait toward this ceiling instead
        # of re-polling at a fixed 0.5s, which on a large inventory is pure wasted aggregation.
        self._max_poll_interval = max(self._poll_interval, float(max_poll_interval))
        self._current_interval = self._poll_interval
        self._clock = clock
        self._params = {"run": self._run_id, "scope": self._scope_key}
        self._start_time = clock()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # Last inventory ``data_version`` observed by the loop connection, and the deadline enforced
        # by the progress handler for the poll currently in flight (None = no bound, e.g. finish()).
        self._last_data_version: int | None = None
        self._deadline: float | None = None
        self._reported_sizes: set[int] = set()
        self._first_group_emitted = False
        self._finished = False
        self._totals = {
            "duplicate_groups": 0,
            "duplicate_files": 0,
            "redundant_bytes": 0,
            "errored_files": 0,
            "cohorts_reported": 0,
        }

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Reset the clock, announce the cohorts to verify, and begin polling in the background."""
        self._start_time = self._clock()
        self._emit_started()
        if self._poll_interval > 0 and self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="provisional", daemon=True)
            self._thread.start()

    def finish(self) -> None:
        """Stop polling, flush any cohort that completed since the last poll, then summarise."""
        self._stop_thread()
        self.poll()
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._emit(
                {
                    "event": "provisional_complete",
                    "run_id": self._run_id,
                    "duplicate_groups": self._totals["duplicate_groups"],
                    "duplicate_files": self._totals["duplicate_files"],
                    "redundant_bytes": self._totals["redundant_bytes"],
                    "errored_files": self._totals["errored_files"],
                    "cohorts_reported": self._totals["cohorts_reported"],
                    "elapsed_seconds": self._elapsed(),
                    "provisional": True,
                    "note": _NOTE,
                }
            )

    def close(self) -> None:
        """Ensure the poll thread is stopped. Idempotent; safe on an exception path."""
        self._stop_thread()

    def _stop_thread(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)
            self._thread = None

    def _loop(self) -> None:
        # A poll failure here must never disturb the hashing it is observing, so the daemon thread
        # swallows transient read errors and tries again on the next tick. A single dedicated,
        # read-only connection is held for the lifetime of the loop: data_version comparisons on it
        # skip re-aggregation on an unchanged inventory, and its progress handler lets a long read be
        # interrupted the moment we are asked to stop or the per-poll time budget is spent.
        with self._database.read_connection() as conn:
            conn.set_progress_handler(self._progress, _PROGRESS_OPS)
            try:
                while not self._stop.wait(self._current_interval):
                    try:
                        changed = self._poll_background(conn)
                    except sqlite3.Error:
                        # A transient read error (busy/locked database) or a budget/stop interrupt
                        # must never disturb the hashing this observes. Back off and retry; the
                        # authoritative final poll in finish() guarantees completeness regardless.
                        _LOG.debug("provisional poll failed; backing off", exc_info=True)
                        self._back_off()
                        continue
                    if changed:
                        self._current_interval = self._poll_interval
                    else:
                        self._back_off()
            finally:
                conn.set_progress_handler(None, 0)

    def _back_off(self) -> None:
        self._current_interval = min(self._max_poll_interval, self._current_interval * 2 or 0.5)

    def _progress(self) -> int:
        # Returning non-zero interrupts the in-flight query. Keeps a growing aggregate from pinning a
        # reader indefinitely and makes stop requests take effect mid-query rather than after it.
        if self._stop.is_set():
            return 1
        deadline = self._deadline
        if deadline is not None and self._clock() >= deadline:
            return 1
        return 0

    def _poll_background(self, conn: sqlite3.Connection) -> bool:
        """One backoff-driven poll on the loop connection. Returns whether the inventory moved."""
        version = conn.execute(_DATA_VERSION_SQL).fetchone()[0]
        if self._last_data_version is not None and version == self._last_data_version:
            # Nothing committed since the last poll: the same aggregate would reproduce the same
            # rows, so skip it entirely and let the caller stretch the backoff.
            return False
        # Bound this concurrent read to the current interval; if it overruns, the progress handler
        # interrupts it and we retry (with a longer budget) on the next, backed-off tick.
        self._deadline = self._clock() + max(self._poll_interval, self._current_interval)
        try:
            self.poll(conn)
        finally:
            self._deadline = None
        self._last_data_version = version
        return True

    # -------------------------------------------------------------------- polling

    def poll(self, conn: sqlite3.Connection | None = None) -> None:
        """Read committed state once and emit any newly-earned events. Idempotent per cohort."""
        with self._lock:
            if conn is not None:
                self._poll_with(conn)
                return
            with self._database.read_connection() as owned:
                self._poll_with(owned)

    def _poll_with(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(_POLL_SQL, self._params).fetchall()
        for row in rows:
            size = int(row["size_bytes"])
            if row["group_count"] and not self._first_group_emitted:
                self._first_group_emitted = True
                self._emit(
                    {
                        "event": "first_verified_group",
                        "run_id": self._run_id,
                        "size_bytes": size,
                        "elapsed_seconds": self._elapsed(),
                        "provisional": True,
                    }
                )
            if size in self._reported_sizes:
                continue
            if int(row["resolved_count"]) < int(row["candidate_count"]):
                continue
            self._reported_sizes.add(size)
            self._emit_cohort(row, size)

    def _emit_cohort(self, row: sqlite3.Row, size: int) -> None:
        groups = int(row["group_count"])
        duplicate_files = int(row["duplicate_files"])
        redundant_bytes = int(row["redundant_bytes"])
        errored = int(row["errored_count"])
        self._totals["duplicate_groups"] += groups
        self._totals["duplicate_files"] += duplicate_files
        self._totals["redundant_bytes"] += redundant_bytes
        self._totals["errored_files"] += errored
        self._totals["cohorts_reported"] += 1
        event = {
            "event": "size_cohort_verified",
            "run_id": self._run_id,
            "size_bytes": size,
            "candidate_count": int(row["candidate_count"]),
            "duplicate_groups": groups,
            "duplicate_files": duplicate_files,
            "redundant_bytes": redundant_bytes,
            "errored_files": errored,
            "elapsed_seconds": self._elapsed(),
            "provisional": True,
        }
        if errored:
            # Unhashable files leave this cohort's duplicate count a lower bound, never an overcount.
            event["note"] = f"lower bound: {errored} file(s) of this size could not be hashed"
        self._emit(event)

    # --------------------------------------------------------------------- output

    def _emit_started(self) -> None:
        cohorts = 0
        candidates = 0
        try:
            with self._database.read_connection() as conn:
                row = conn.execute(_COHORT_COUNT_SQL, {"run": self._run_id}).fetchone()
            if row is not None:
                cohorts = int(row["cohorts"])
                candidates = int(row["candidates"])
        except sqlite3.Error:
            pass
        self._emit(
            {
                "event": "provisional_started",
                "run_id": self._run_id,
                "cohorts": cohorts,
                "candidate_files": candidates,
                "provisional": True,
            }
        )

    def _emit(self, event: dict[str, object]) -> None:
        stream = self._out if self._out is not None else sys.stderr
        with self._lock:
            print(json.dumps(event, sort_keys=True), file=stream, flush=True)

    def _elapsed(self) -> float:
        return round(max(0.0, self._clock() - self._start_time), 3)
