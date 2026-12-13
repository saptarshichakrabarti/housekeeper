"""Set-based identity writes: stage results, then resolve content IDs and upsert links in bulk.

The per-path reference writer costs four SQL operations per file (content insert, content ID select,
link upsert, signature upsert). This batch stages completed results in a private TEMP table on the
writer connection and finishes each batch with four *set* statements inside one transaction. Workers
never touch SQLite: they return immutable results and only the coordinator calls ``add_*``/``flush``.

Failure contract: ``flush`` is all-or-nothing. On any error or count mismatch the transaction is
rolled back and the pending rows are kept in memory, so ``flush`` can simply be called again. Callers
report progress only after ``flush`` returns, which is after COMMIT.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from typing import Any

from ..database import Database

#: Flush at whichever comes first. Rows raised from the plan's 1,000 start after a sweep on 100k synthetic
#: rows (250: 2.18 s, 1,000: 1.63 s, 4,000: 1.16 s, 16,000: 0.98 s); the byte and time caps still bound it.
DEFAULT_MAX_ROWS = 4_000
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_SECONDS = 0.25

_STAGING_COLUMNS = 9
_ROW_OVERHEAD_BYTES = 96  # tuple + ints + dict slack, so the budget is not just string length

_STAGING_DDL = """CREATE TEMP TABLE IF NOT EXISTS identity_done(
    entry_id INTEGER PRIMARY KEY, run_id INTEGER, algorithm TEXT NOT NULL, digest TEXT,
    size INTEGER, quick TEXT, status TEXT NOT NULL, error TEXT, fingerprint TEXT NOT NULL DEFAULT '')"""

_INSERT_CONTENT = """INSERT INTO content_objects(hash_algorithm,full_hash,size_bytes,created_by_scan_run_id)
    SELECT algorithm,digest,size,MIN(run_id) FROM temp.identity_done WHERE status='OK'
    GROUP BY algorithm,digest,size
    ON CONFLICT(hash_algorithm,full_hash,size_bytes) DO NOTHING"""

_RESOLVED = """SELECT COUNT(*) FROM temp.identity_done b CROSS JOIN content_objects c
    ON c.hash_algorithm=b.algorithm AND c.full_hash=b.digest AND c.size_bytes=b.size
    WHERE b.status='OK'"""

_UPSERT_LINKS = """INSERT INTO entry_content_links(entry_id,content_object_id,link_status,
        size_verified,hash_verified,entry_stat_fingerprint)
    SELECT b.entry_id,c.id,'VERIFIED',1,1,b.fingerprint
    FROM temp.identity_done b CROSS JOIN content_objects c
      ON c.hash_algorithm=b.algorithm AND c.full_hash=b.digest AND c.size_bytes=b.size
    WHERE b.status='OK'
    ON CONFLICT(entry_id) DO UPDATE SET content_object_id=excluded.content_object_id,
      link_status='VERIFIED',size_verified=1,hash_verified=1,
      entry_stat_fingerprint=excluded.entry_stat_fingerprint,linked_at=CURRENT_TIMESTAMP"""

# Same REPLACE semantics as the reference writer: file_signatures is a leaf, nothing references it.
_UPSERT_SIGNATURES = """INSERT OR REPLACE INTO file_signatures(entry_id,quick_hash,full_hash,
        hash_algorithm,hash_status,hash_error,full_hash_computed_at)
    SELECT entry_id,quick,digest,algorithm,status,error,CURRENT_TIMESTAMP FROM temp.identity_done"""


class IdentityBatch:
    """Accumulate completed identity results and publish them in bulk."""

    def __init__(
        self,
        database: Database,
        algorithm: str,
        *,
        max_rows: int = DEFAULT_MAX_ROWS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        fault_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.database = database
        self.algorithm = algorithm
        self.max_rows, self.max_bytes, self.max_seconds = max_rows, max_bytes, max_seconds
        self._clock = clock
        #: Test seam: called with "content", "links" or "signatures" after that step ran.
        self.fault_hook = fault_hook
        self._rows: list[tuple[Any, ...]] = []
        self._bytes = 0
        self._started = 0.0
        self.flushes = 0
        self.rows_per_statement = 0

    def __len__(self) -> int:
        return len(self._rows)

    @property
    def pending_bytes(self) -> int:
        return self._bytes

    def _add(self, row: tuple[Any, ...], weight: int) -> None:
        if not self._rows:
            self._started = self._clock()
        self._rows.append(row)
        self._bytes += weight + _ROW_OVERHEAD_BYTES

    def add_success(
        self,
        entry_id: int,
        run_id: int | None,
        size: int,
        digest: str,
        quick_digest: str | None,
        fingerprint: str = "",
    ) -> None:
        self._add(
            (entry_id, run_id, self.algorithm, digest, size, quick_digest, "OK", None, fingerprint),
            len(digest) + len(quick_digest or "") + len(fingerprint),
        )

    def add_error(self, entry_id: int, quick_digest: str | None, error: str | None) -> None:
        """Stage an ERROR signature. It never creates or changes a verified link."""
        self._add(
            (entry_id, None, self.algorithm, None, None, quick_digest, "ERROR", error, ""),
            len(quick_digest or "") + len(error or ""),
        )

    def due(self) -> bool:
        if not self._rows:
            return False
        return (
            len(self._rows) >= self.max_rows
            or self._bytes >= self.max_bytes
            or self._clock() - self._started >= self.max_seconds
        )

    def _stage(self, conn: sqlite3.Connection) -> None:
        limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        per_statement = max(1, min(500, limit // _STAGING_COLUMNS))
        self.rows_per_statement = per_statement
        conn.execute(_STAGING_DDL)
        conn.execute("DELETE FROM temp.identity_done")
        marks = "(" + ",".join("?" * _STAGING_COLUMNS) + ")"
        for start in range(0, len(self._rows), per_statement):
            chunk = self._rows[start : start + per_statement]
            conn.execute(
                "INSERT OR REPLACE INTO temp.identity_done VALUES " + ",".join([marks] * len(chunk)),
                [value for row in chunk for value in row],
            )

    def flush(self) -> int:
        """Publish every pending row in one transaction; returns rows committed (0 if empty).

        Raises, with the transaction rolled back and the rows still pending, on any failure or when
        the resolved-row count differs from the staged OK-row count.
        """
        if not self._rows:
            return 0
        conn = self.database.connect()
        try:
            self._stage(conn)
            ok = int(conn.execute("SELECT COUNT(*) FROM temp.identity_done WHERE status='OK'").fetchone()[0])
            total = int(conn.execute("SELECT COUNT(*) FROM temp.identity_done").fetchone()[0])
            conn.execute(_INSERT_CONTENT)
            self._fault("content")
            resolved = int(conn.execute(_RESOLVED).fetchone()[0])
            if resolved != ok:
                raise RuntimeError(f"identity batch resolved {resolved} of {ok} content objects")
            linked = conn.execute(_UPSERT_LINKS).rowcount
            self._fault("links")
            if linked != ok:
                raise RuntimeError(f"identity batch linked {linked} of {ok} entries")
            signed = conn.execute(_UPSERT_SIGNATURES).rowcount
            self._fault("signatures")
            if signed != total:
                raise RuntimeError(f"identity batch signed {signed} of {total} entries")
            conn.execute("DELETE FROM temp.identity_done")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        flushed = len(self._rows)
        self._rows.clear()
        self._bytes = 0
        self.flushes += 1
        return flushed

    def _fault(self, step: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(step)
