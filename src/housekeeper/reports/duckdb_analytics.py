"""Optional DuckDB analytical reporting over a consistent read-only inventory snapshot.

This is the opt-in reporting engine for comparing analytical query engines. It never touches the
authoritative database and never
moves data. Every report is run against a *copy* of the inventory:

1. A consistent SQLite snapshot is taken with the online backup API, so the live database is
   neither locked for the duration nor modified.
2. Selected columns of two tables are streamed in bounded batches into a throwaway DuckDB
   database (the "native copy" from the benchmark). No SQLite extension is attached, so DuckDB
   never needs to install or load anything — there is no runtime internet or extension install.
   DuckDB is given a memory ceiling and a temp directory so large aggregations spill to disk
   rather than exhausting memory.
3. The *same* SQL runs on either engine, so the DuckDB answer and the SQLite reference answer are
   identical by construction. ``engine="sqlite"`` is both the reference implementation and the
   fallback when DuckDB is not installed.

Scope is the current inventory by default (the latest COMPLETE scan of every source root), never
accumulated history. Output is deterministic: every ranked report carries explicit tie-breakers.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..analysers.scope import AnalyserScope
from ..database import Database
from ..path_utils import descendant_path_range

#: Columns streamed into the native copy. Only what the reports below read — the benchmark's
#: observation that copying narrow projections is cheap depends on not copying the whole row.
#:
#: ``device_id`` and ``inode_or_file_id`` are carried as VARCHAR, not BIGINT: a physical file id can
#: be an opaque non-numeric token (Windows 128-bit file ids, for instance, arrive as strings) that a
#: BIGINT column could not hold. They are only ever string-concatenated into a physical-copy key, so
#: the text form is both lossless and exactly what the ``||`` expression already produces on SQLite
#: for text and integer ids — keeping the two engines bit-for-bit identical.
#:
#: The one value SQLite cannot preserve is a *numeric* id too large for a signed 64-bit integer: the
#: column has INTEGER affinity, so such a decimal string is coerced to REAL and silently rounded
#: (two distinct ids can collapse onto the same double). That rounded evidence is unrecoverable, so
#: ``_columnar_batch`` drops a REAL physical id to NULL and the physical-copy key (below) treats a
#: REAL id as unknown — each such entry is conservatively its own copy rather than being claimed
#: identical to another on a rounded match. Genuinely huge ids should therefore be stored as opaque
#: non-numeric tokens, which keep text affinity and round-trip exactly.
_TABLES: dict[str, list[tuple[str, str]]] = {
    "filesystem_entries": [
        ("id", "BIGINT"),
        ("scan_run_id", "BIGINT"),
        ("source_root_id", "BIGINT"),
        ("entry_type", "VARCHAR"),
        ("size_bytes", "BIGINT"),
        ("suffix", "VARCHAR"),
        ("absolute_path", "VARCHAR"),
        ("modified_at", "DOUBLE"),
        ("device_id", "VARCHAR"),
        ("inode_or_file_id", "VARCHAR"),
    ],
    "entry_content_links": [
        ("entry_id", "BIGINT"),
        ("content_object_id", "BIGINT"),
        ("link_status", "VARCHAR"),
        ("size_verified", "BIGINT"),
        ("hash_verified", "BIGINT"),
    ],
}

#: Rows streamed per batch between SQLite and DuckDB. Bounds the Python-side working set during the
#: copy independently of DuckDB's own ``memory_limit``.
_LOAD_BATCH = 20_000

_VERIFIED = "l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1"

#: Independent-copy counting, shared verbatim by both engines so the DuckDB answer and the SQLite
#: reference answer are identical by construction. This mirrors ``current_exact_duplicate_groups``
#: (see reports/contexts.py): redundant space is counted per *physical* copy, not per entry. Hard
#: links that share one inode collapse to a single physical copy and waste nothing; an entry whose
#: inode is unknown (NULL device or inode) is conservatively treated as its own physical copy, keyed
#: on the entry id so two such entries never merge by accident. ``e.id`` is cast explicitly so the
#: concatenation is defined on both engines regardless of implicit-cast rules.
#:
#: A physical id that SQLite stored as REAL (a numeric id that overflowed signed 64-bit integer
#: affinity and was lossily rounded) is likewise treated as unknown: the rounding is unrecoverable,
#: so claiming two such entries share an inode would overclaim a physical identity that may not hold.
#: The ``typeof(...)<>'real'`` guard excludes those on SQLite; on DuckDB the native copy has already
#: nulled a REAL id during load (see ``_columnar_batch``), and ``typeof`` there returns ``'VARCHAR'``
#: so the guard is simply always true — both engines fall through to the per-entry key identically.
_PHYSICAL = (
    "COUNT(DISTINCT CASE "
    "WHEN e.device_id IS NOT NULL AND e.inode_or_file_id IS NOT NULL "
    "AND typeof(e.device_id)<>'real' AND typeof(e.inode_or_file_id)<>'real' "
    "THEN e.device_id || ':' || e.inode_or_file_id "
    "ELSE 'entry:' || CAST(e.id AS VARCHAR) END)"
)


@dataclass(frozen=True)
class AnalyticsResult:
    """A rendered analytical report plus the timings needed to judge the engine."""

    report: str
    engine: str
    rows: list[dict[str, Any]]
    columns: list[str]
    prep_seconds: float
    query_seconds: float
    scope_runs: list[int]
    row_limit: int
    #: Set only when ``engine='auto'`` silently fell back to SQLite because DuckDB is absent.
    fallback_reason: str | None = None


@dataclass
class _Report:
    """One named report: an SQL template over ``{where}`` and whether it ranks/limits rows."""

    description: str
    entry_type: str | None
    sql: str
    limited: bool = False


# The projections and predicates mirror the authoritative analysers (see analysers/scope.py and
# analysers/exact_duplicates.py); they are expressed with only the streamed columns so the identical
# text runs on both engines. A single-engine report would defeat the whole point — parity is the
# property under test.
REPORTS: dict[str, _Report] = {
    "summary": _Report(
        "Entry, file and byte totals for the current inventory",
        None,
        """SELECT
             count(*) AS entries,
             COALESCE(sum(CASE WHEN e.entry_type='file' THEN 1 ELSE 0 END),0) AS files,
             COALESCE(sum(CASE WHEN e.entry_type='directory' THEN 1 ELSE 0 END),0) AS directories,
             COALESCE(sum(CASE WHEN e.entry_type='file' THEN e.size_bytes ELSE 0 END),0) AS file_bytes
           FROM filesystem_entries e
           WHERE {where}""",
    ),
    "duplicates": _Report(
        "Verified exact-duplicate group count and redundant bytes",
        "file",
        f"""SELECT
             count(*) AS duplicate_groups,
             COALESCE(sum(copies),0) AS duplicate_files,
             COALESCE(sum(redundant),0) AS redundant_bytes
           FROM (
             SELECT l.content_object_id AS cid, count(*) AS copies,
                    ({_PHYSICAL}-1)*min(e.size_bytes) AS redundant
             FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
             WHERE {_VERIFIED} AND {{where}}
             GROUP BY l.content_object_id HAVING count(*)>1
           ) grouped""",
    ),
    "largest-groups": _Report(
        "The duplicate groups wasting the most space",
        "file",
        f"""SELECT l.content_object_id AS content_object_id,
                   count(*) AS copies,
                   min(e.size_bytes) AS size_bytes,
                   ({_PHYSICAL}-1)*min(e.size_bytes) AS redundant_bytes
           FROM entry_content_links l JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE {_VERIFIED} AND {{where}}
           GROUP BY l.content_object_id HAVING count(*)>1
           ORDER BY redundant_bytes DESC, content_object_id
           LIMIT ?""",
        limited=True,
    ),
    "extensions": _Report(
        "File count and bytes per extension",
        "file",
        """SELECT COALESCE(e.suffix,'') AS suffix,
                  count(*) AS files,
                  COALESCE(sum(e.size_bytes),0) AS total_bytes
           FROM filesystem_entries e
           WHERE {where}
           GROUP BY COALESCE(e.suffix,'')
           ORDER BY total_bytes DESC, files DESC, suffix
           LIMIT ?""",
        limited=True,
    ),
    "repeated-sizes": _Report(
        "Size cohorts with more than one file (exact-duplicate candidates)",
        "file",
        """SELECT count(*) AS repeated_sizes,
                  COALESCE(sum(n),0) AS files,
                  COALESCE(sum(n*size_bytes),0) AS bytes
           FROM (
             SELECT e.size_bytes AS size_bytes, count(*) AS n
             FROM filesystem_entries e
             WHERE {where}
             GROUP BY e.size_bytes HAVING count(*)>1
           ) cohorts""",
    ),
}

REPORT_NAMES: tuple[str, ...] = tuple(REPORTS)


class DuckDBUnavailable(RuntimeError):
    """Raised when DuckDB was explicitly requested but is not installed."""


class ScanRunNotComplete(ValueError):
    """Raised when a requested scan run is missing or not in COMPLETE status.

    The guard runs against the consistent snapshot *before* either engine reads a row, so a run
    that vanished between scope resolution and the backup, an id that never existed, or a scan that
    was interrupted and never finished all surface here as a single friendly refusal rather than as
    a silently partial or empty report over data the caller never meant to trust.
    """


def _validate_runs(snapshot: Path, run_ids: list[int]) -> None:
    """Fail fast unless every requested run exists in the snapshot and is COMPLETE.

    Checked on the copied SQLite snapshot so the verdict is taken against exactly the rows the
    report would read, and before any engine opens them. Raises :class:`ScanRunNotComplete` with a
    message naming the offending runs; the caller's ``finally`` still discards the snapshot, so a
    refusal leaves nothing behind.
    """
    if not run_ids:
        return
    conn = _read_only_connection(snapshot)
    try:
        placeholders = ",".join("?" for _ in run_ids)
        rows = conn.execute(
            f"SELECT id, status FROM scan_runs WHERE id IN ({placeholders})", run_ids
        ).fetchall()
    finally:
        conn.close()
    status_by_id = {int(row["id"]): row["status"] for row in rows}
    missing = sorted(run for run in run_ids if run not in status_by_id)
    incomplete = sorted(
        run for run in run_ids if run in status_by_id and status_by_id[run] != "COMPLETE"
    )
    if not missing and not incomplete:
        return
    parts: list[str] = []
    if missing:
        parts.append("unknown or vanished: " + ", ".join(str(run) for run in missing))
    if incomplete:
        parts.append(
            "not COMPLETE: "
            + ", ".join(f"{run} ({status_by_id[run]})" for run in incomplete)
        )
    raise ScanRunNotComplete(
        "analytics requires COMPLETE scan runs; refusing to report over " + "; ".join(parts)
    )


def _scope_clause(scope: AnalyserScope, entry_type: str | None) -> tuple[str, list[Any]]:
    """The subset of :meth:`AnalyserScope.entry_query` expressible over the streamed columns.

    Facets that require joins the copy does not carry (mime, classification, uniqueness,
    content-id lists) are intentionally not supported here; the CLI does not expose them for this
    command. An empty current inventory yields ``1=0`` so no report ever reads prior snapshots.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if entry_type is not None:
        clauses.append("e.entry_type=?")
        params.append(entry_type)
    runs = sorted(scope.scan_run_ids)
    if runs:
        clauses.append("e.scan_run_id IN (" + ",".join("?" for _ in runs) + ")")
        params.extend(runs)
    elif not scope.include_history:
        clauses.append("1=0")
    if scope.source_id is not None:
        clauses.append("e.source_root_id=?")
        params.append(scope.source_id)
    if scope.under:
        low, high = descendant_path_range(scope.under)
        clauses.append("e.absolute_path>=? AND e.absolute_path<?")
        params.extend((low, high))
    if scope.extensions:
        exts = sorted(scope.extensions)
        clauses.append("e.suffix IN (" + ",".join("?" for _ in exts) + ")")
        params.extend(exts)
    if scope.size_min is not None:
        clauses.append("e.size_bytes>=?")
        params.append(scope.size_min)
    if scope.size_max is not None:
        clauses.append("e.size_bytes<=?")
        params.append(scope.size_max)
    if scope.older_than:
        clauses.append("e.modified_at<?")
        params.append(datetime.fromisoformat(scope.older_than).timestamp())
    if scope.newer_than:
        clauses.append("e.modified_at>?")
        params.append(datetime.fromisoformat(scope.newer_than).timestamp())
    return " AND ".join(clauses) if clauses else "1=1", params


def _build_query(report: _Report, scope: AnalyserScope, limit: int) -> tuple[str, list[Any]]:
    where, params = _scope_clause(scope, report.entry_type)
    sql = report.sql.format(where=where)
    if report.limited:
        params = [*params, limit]
    return sql, params


def _rows_from(cursor: Any, columns: list[str]) -> list[dict[str, Any]]:
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _snapshot(database: Database, directory: Path) -> Path:
    """A consistent, read-only copy of the authoritative database. The live file is untouched."""
    target = directory / "snapshot.sqlite"
    database.backup(target)
    return target


def _read_only_connection(snapshot: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _scan_filter(table: str, run_ids: list[int]) -> str:
    """Restrict a streamed table to the requested scan runs only.

    The copy must carry *only* the selected runs, never accumulated history: loading every prior
    snapshot would both be ruinously slow on a long-lived inventory and let a report accidentally
    read scans the scope never asked for. ``filesystem_entries`` is filtered on ``scan_run_id``
    directly; ``entry_content_links`` has no run column, so it is filtered to the entries that
    survive the same restriction. An empty ``run_ids`` means an all-history request, which streams
    the whole table unfiltered.
    """
    if not run_ids:
        return ""
    in_list = ",".join(str(int(r)) for r in run_ids)
    if table == "filesystem_entries":
        return f" WHERE scan_run_id IN ({in_list})"
    return f" WHERE entry_id IN (SELECT id FROM filesystem_entries WHERE scan_run_id IN ({in_list}))"


def _stream_rows(
    conn: sqlite3.Connection, table: str, run_ids: list[int]
) -> Iterator[list[tuple[Any, ...]]]:
    columns = ",".join(name for name, _ in _TABLES[table])
    cursor = conn.execute(f"SELECT {columns} FROM {table}{_scan_filter(table, run_ids)}")
    while batch := cursor.fetchmany(_LOAD_BATCH):
        yield [tuple(row) for row in batch]
    cursor.close()


def _columnar_batch(
    batch: list[tuple[Any, ...]], spec: list[tuple[str, str]]
) -> list[list[Any]]:
    """Transpose a row batch into one typed array per column for a single bulk insert.

    VARCHAR columns receive the text form of any non-string value: a physical id arrives from SQLite
    as a Python ``str`` (a non-numeric opaque token) or ``int`` (an id within signed 64-bit range),
    both of which round-trip exactly. A ``float`` means SQLite coerced a too-large numeric id to REAL
    and rounded it; that evidence is unrecoverable, so the value is dropped to ``None`` (unknown
    identity) rather than frozen as a lossy text form that could spuriously match another rounded id.
    Every other value is bound verbatim. Binding through parameter arrays means paths with arbitrary
    punctuation are never interpolated into SQL, so no escaping is required and none can be got wrong.
    """
    arrays: list[list[Any]] = [[] for _ in spec]
    for row in batch:
        for index, (_, sql_type) in enumerate(spec):
            value = row[index]
            if sql_type == "VARCHAR" and value is not None and not isinstance(value, str):
                value = None if isinstance(value, float) else str(value)
            arrays[index].append(value)
    return arrays


def _load_native_copy(duck: Any, snapshot: Path, run_ids: list[int]) -> None:
    """Stream the selected runs' columns of the snapshot into DuckDB tables of the same name.

    Done by vectorised bulk inserts rather than by attaching the SQLite file, so DuckDB never needs
    its sqlite extension and therefore never attempts a network install. Each bounded batch is
    transposed into one typed array per column and inserted in a single ``UNNEST`` statement, so the
    entire batch crosses into DuckDB as a set of columnar vectors instead of one parameterised
    ``executemany`` round trip per row — the row-at-a-time path the benchmark found dominated by
    per-row binding overhead.
    """
    conn = _read_only_connection(snapshot)
    try:
        for table, spec in _TABLES.items():
            columns = ", ".join(f"{name} {sql_type}" for name, sql_type in spec)
            duck.execute(f"CREATE TABLE {table} ({columns})")
            names = ", ".join(name for name, _ in spec)
            unnests = ", ".join(f"UNNEST(?::{sql_type}[])" for _, sql_type in spec)
            insert = f"INSERT INTO {table} ({names}) SELECT {unnests}"
            for batch in _stream_rows(conn, table, run_ids):
                duck.execute(insert, _columnar_batch(batch, spec))
    finally:
        conn.close()


def _run_sqlite(snapshot: Path, sql: str, params: list[Any]) -> tuple[list[dict[str, Any]], float]:
    conn = _read_only_connection(snapshot)
    try:
        start = time.perf_counter()
        cursor = conn.execute(sql, params)
        columns = [description[0] for description in cursor.description]
        rows = _rows_from(cursor, columns)
        return rows, time.perf_counter() - start
    finally:
        conn.close()


def _run_duckdb(
    snapshot: Path,
    directory: Path,
    sql: str,
    params: list[Any],
    run_ids: list[int],
    *,
    threads: int,
    memory_limit: str,
) -> tuple[list[dict[str, Any]], float, float]:
    import duckdb

    temp_dir = directory / "duckdb-temp"
    temp_dir.mkdir(exist_ok=True)
    duck = duckdb.connect(
        str(directory / "analytics.duckdb"),
        config={
            "threads": threads,
            "memory_limit": memory_limit,
            # Bounded memory: aggregations beyond the ceiling spill here instead of failing or
            # ballooning resident memory.
            "temp_directory": str(temp_dir),
            # Offline by contract: never reach out to install or autoload an extension.
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
        },
    )
    try:
        load_start = time.perf_counter()
        _load_native_copy(duck, snapshot, run_ids)
        load_seconds = time.perf_counter() - load_start
        query_start = time.perf_counter()
        cursor = duck.execute(sql, params)
        columns = [description[0] for description in cursor.description]
        rows = _rows_from(cursor, columns)
        query_seconds = time.perf_counter() - query_start
        return rows, load_seconds, query_seconds
    finally:
        duck.close()


def duckdb_available() -> bool:
    """Whether the optional DuckDB dependency can be imported."""
    try:
        import duckdb  # noqa: F401
    except ImportError:
        return False
    return True


def run_analytics(
    database: Database,
    scope: AnalyserScope,
    report: str,
    *,
    engine: str = "auto",
    limit: int = 50,
    scratch_dir: Path | None = None,
    threads: int = 4,
    memory_limit: str = "1GB",
    require_complete: bool = False,
) -> AnalyticsResult:
    """Run one aggregate ``report`` over ``scope`` and return rows plus prep/query timings.

    ``engine`` is ``"auto"`` (DuckDB if installed, otherwise the SQLite reference), ``"duckdb"``
    (require DuckDB; raise :class:`DuckDBUnavailable` if absent) or ``"sqlite"`` (the reference and
    fallback). The authoritative database is never modified: all work runs on a consistent,
    read-only snapshot that is discarded on return.

    ``require_complete`` gates a status check of the explicitly requested scan runs against the
    snapshot before either engine reads a row: a missing, vanished or non-COMPLETE run raises
    :class:`ScanRunNotComplete`. It defaults to ``False`` so this low-level API retains synthetic
    testing and intentional provisional snapshots; the CLI passes ``True``.
    """
    if report not in REPORTS:
        raise ValueError(f"unknown report {report!r}; choose from {', '.join(REPORT_NAMES)}")
    if limit < 1:
        raise ValueError("limit must be positive")
    if engine not in {"auto", "duckdb", "sqlite"}:
        raise ValueError(f"unknown engine {engine!r}")

    fallback_reason: str | None = None
    resolved = engine
    if engine == "auto":
        if duckdb_available():
            resolved = "duckdb"
        else:
            resolved = "sqlite"
            fallback_reason = "duckdb is not installed; using the SQLite reference engine"
    elif engine == "duckdb" and not duckdb_available():
        raise DuckDBUnavailable(
            "duckdb is not installed. Install the optional dependency "
            "(pip install 'housekeeper[duckdb]') or use --engine sqlite."
        )

    spec = REPORTS[report]
    sql, params = _build_query(spec, scope, limit)
    scope_runs = sorted(scope.scan_run_ids)
    # Which runs the copy must carry. An explicit scope loads exactly its runs; an all-history
    # request loads everything (empty filter); an empty current inventory (no runs, no history,
    # the ``1=0`` scope clause) must read no prior snapshot at all, so it loads a non-existent run
    # and copies nothing.
    if scope_runs:
        load_runs = scope_runs
    elif scope.include_history:
        load_runs = []
    else:
        load_runs = [-1]

    directory = Path(tempfile.mkdtemp(prefix="hk-analytics-", dir=scratch_dir))
    try:
        prep_start = time.perf_counter()
        snapshot = _snapshot(database, directory)
        snapshot_seconds = time.perf_counter() - prep_start
        if require_complete:
            _validate_runs(snapshot, scope_runs)
        if resolved == "sqlite":
            rows, query_seconds = _run_sqlite(snapshot, sql, params)
            prep_seconds = snapshot_seconds
        else:
            rows, load_seconds, query_seconds = _run_duckdb(
                snapshot,
                directory,
                sql,
                params,
                load_runs,
                threads=threads,
                memory_limit=memory_limit,
            )
            prep_seconds = snapshot_seconds + load_seconds
    finally:
        shutil.rmtree(directory, ignore_errors=True)

    return AnalyticsResult(
        report=report,
        engine=resolved,
        rows=rows,
        columns=list(rows[0].keys()) if rows else _result_columns(spec),
        prep_seconds=prep_seconds,
        query_seconds=query_seconds,
        scope_runs=scope_runs,
        row_limit=limit,
        fallback_reason=fallback_reason,
    )


def _result_columns(spec: _Report) -> list[str]:
    """Best-effort column names for an empty result, parsed from the report's SELECT aliases.

    A single-row aggregate (``summary``, ``duplicates``, ``repeated-sizes``) always returns one
    row, so this only matters for the ranked reports when nothing matched; its sole use is giving
    the caller stable headers for an otherwise empty table.
    """
    # A dependency-free scan: collect every identifier that follows a standalone ' AS '.
    sql = spec.sql
    aliases: list[str] = []
    upper = sql.upper()
    index = 0
    while True:
        found = upper.find(" AS ", index)
        if found == -1:
            break
        rest = sql[found + 4 :].lstrip()
        name = ""
        for char in rest:
            if char.isalnum() or char == "_":
                name += char
            else:
                break
        if name:
            aliases.append(name)
        index = found + 4
    return aliases
