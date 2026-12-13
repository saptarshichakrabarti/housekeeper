import json
import os
from collections.abc import Iterable

from ..config import AppConfig
from ..database import Database
from ..path_utils import descendant_path_range
from ..relationships import upsert_relationship
from .directory_rollup import rollup_hash_sets, rollup_run
from .rollup_cache import apply_rollup_cache, plan_rollup_cache, spill_threshold
from .scope import AnalyserScope, resolve_scope


def calculate_containment(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a) if a else 0.0


def calculate_jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def get_directory_hash_set(directory_id: int, database: Database) -> set[str]:
    """One directory's verified-content hash set, over every run (its historical, run-agnostic set).

    A thin wrapper over the shared :func:`rollup_hash_sets` traversal with a single directory, so the
    descendant content is gathered by the one scoped pass both callers now share rather than a bespoke
    query. A missing or empty directory yields the empty set.
    """
    r = database.fetch_one(
        "SELECT relative_path FROM filesystem_entries WHERE id=?", (directory_id,)
    )
    if not r:
        return set()
    directory_id = int(directory_id)
    return rollup_hash_sets(database, [(directory_id, r["relative_path"])])[directory_id]


SUMMARY_BUILDER_ENV = "HOUSEKEEPER_DIRECTORY_SUMMARIES"
_SUMMARY_COLUMNS = (
    "entry_id,recursive_file_count,recursive_directory_count,recursive_size_bytes,"
    "unique_full_hash_count,duplicate_file_count,extension_distribution_json,"
    "earliest_modified_at,latest_modified_at,content_signature"
)


def build_directory_summaries(
    database: Database,
    config: AppConfig,
    scope: AnalyserScope | None = None,
    only_directory_ids: Iterable[int] | None = None,
) -> None:
    """Rebuild recursive summaries for the directories in scope with one ordered pass per scan run.

    ``HOUSEKEEPER_DIRECTORY_SUMMARIES=reference`` selects the old per-directory descendant scan.

    ``only_directory_ids`` (the delta fast path) rebuilds exactly those directory summaries and leaves
    every other directory's summary — including every root a rescan did not touch — in place. The whole
    run that owns a dirty directory is still streamed once (an exact root summary needs every descendant),
    but runs with no dirty directory are skipped entirely, which is the multiple-roots win.
    """
    if only_directory_ids is not None:
        _build_directory_summaries_incremental(database, only_directory_ids)
        return
    if os.environ.get(SUMMARY_BUILDER_ENV) == "reference":
        build_directory_summaries_reference(database, config, scope)
        return
    scope = resolve_scope(database, scope)
    entry_sql, params = scope.entry_id_sql("directory")
    wanted = {
        row["id"]: row["scan_run_id"]
        for row in database.fetch_all(
            "SELECT id,scan_run_id FROM filesystem_entries "
            f"WHERE entry_type='directory' AND id IN ({entry_sql})",
            params,
        )
    }
    connection = database.connect()
    connection.execute(f"DELETE FROM directory_summaries WHERE entry_id IN ({entry_sql})", params)
    for run_id in sorted(set(wanted.values())):
        # The whole run's directory tree is needed for true recursive directory counts; only the
        # directories in scope are written.
        directories = [
            (row["id"], row["relative_path"])
            for row in database.fetch_all(
                "SELECT id,relative_path FROM filesystem_entries "
                "WHERE scan_run_id=? AND entry_type='directory'",
                (run_id,),
            )
        ]
        rows = [
            r
            for r in rollup_run(database, directories, run_id, spill_threshold(config))
            if r[0] in wanted
        ]
        connection.executemany(
            f"INSERT INTO directory_summaries({_SUMMARY_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?)", rows
        )
    connection.commit()


def _build_directory_summaries_incremental(
    database: Database, only_directory_ids: Iterable[int]
) -> None:
    """Rebuild only the dirty directories' summaries, preserving every other summary row.

    Correct only when the dirty set is complete (every directory on the ancestor spine of a change) and
    unchanged directories kept stable ids — both guaranteed by the plan that produced ``only_directory_ids``.
    Grouped by run: a run with no dirty directory is never streamed, so an untouched root costs nothing.
    """
    ids = sorted({int(i) for i in only_directory_ids})
    if not ids:
        return
    ids_json = json.dumps(ids)
    wanted = {
        row["id"]: row["scan_run_id"]
        for row in database.fetch_all(
            "SELECT id,scan_run_id FROM filesystem_entries WHERE entry_type='directory' "
            "AND id IN (SELECT value FROM json_each(?))",
            (ids_json,),
        )
    }
    connection = database.connect()
    connection.execute(
        "DELETE FROM directory_summaries WHERE entry_id IN (SELECT value FROM json_each(?))",
        (ids_json,),
    )
    for run_id in sorted(set(wanted.values())):
        # The whole run's directory tree is needed for exact recursive counts; only the dirty ones are
        # written back.
        directories = [
            (row["id"], row["relative_path"])
            for row in database.fetch_all(
                "SELECT id,relative_path FROM filesystem_entries "
                "WHERE scan_run_id=? AND entry_type='directory'",
                (run_id,),
            )
        ]
        rows = [r for r in rollup_run(database, directories, run_id) if r[0] in wanted]
        connection.executemany(
            f"INSERT INTO directory_summaries({_SUMMARY_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?)", rows
        )
    connection.commit()


def build_directory_summaries_reference(
    database: Database, config: AppConfig, scope: AnalyserScope | None = None
) -> None:
    scope = resolve_scope(database, scope)
    entry_sql, params = scope.entry_id_sql("directory")
    # Only the summaries this run is about to rebuild are cleared. The old wholesale DELETE threw
    # away every other source's summaries too, so a scoped run silently emptied the rest.
    database.connect().execute(
        f"DELETE FROM directory_summaries WHERE entry_id IN ({entry_sql})", params
    )
    dirs = database.fetch_all(
        "SELECT id,scan_run_id,relative_path FROM filesystem_entries "
        f"WHERE entry_type='directory' AND id IN ({entry_sql})",
        params,
    )
    for directory in dirs:
        low, high = descendant_path_range(directory["relative_path"])
        files = database.fetch_all(
            """SELECT e.size_bytes,e.modified_at,s.full_hash,e.suffix FROM filesystem_entries e
            LEFT JOIN file_signatures s ON s.entry_id=e.id WHERE e.scan_run_id=? AND e.entry_type='file'
            AND e.relative_path>=? AND e.relative_path<?""",
            (directory["scan_run_id"], low, high),
        )
        hashes = {x["full_hash"] for x in files if x["full_hash"]}
        hashed = sum(1 for x in files if x["full_hash"])
        ext: dict[str, int] = {}
        for item in files:
            ext[item["suffix"] or ""] = ext.get(item["suffix"] or "", 0) + 1
        database.connect().execute(
            """INSERT INTO directory_summaries(entry_id,recursive_file_count,recursive_directory_count,recursive_size_bytes,unique_full_hash_count,duplicate_file_count,extension_distribution_json,earliest_modified_at,latest_modified_at,content_signature) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                directory["id"],
                len(files),
                0,
                sum(x["size_bytes"] or 0 for x in files),
                len(hashes),
                # Duplicates are verified copies beyond the first; unhashed files are unknowns,
                # never duplicates (``len(files) - len(hashes)`` miscounted every unhashed file).
                hashed - len(hashes),
                json.dumps(ext, sort_keys=True),
                min(
                    (x["modified_at"] for x in files if x["modified_at"] is not None), default=None
                ),
                max(
                    (x["modified_at"] for x in files if x["modified_at"] is not None), default=None
                ),
                __import__("hashlib").sha256("|".join(sorted(hashes)).encode()).hexdigest(),
            ),
        )
    database.connect().commit()


# A single hash shared by more directories than this is treated as non-discriminating and
# skipped for candidate generation to keep the pairwise fan-out bounded; any real backup
# relationship is still found through its more distinctive shared content.
MAX_SHARED_HASH_FANOUT = 64


def _candidate_directory_hash_sets(
    database: Database, config: AppConfig, scope: AnalyserScope
) -> dict[int, set[str]]:
    """Each candidate directory's verified-hash set, in one scoped rollup pass per run (not per dir).

    Directory selection is constrained to the scope's runs, and each directory's set is gathered by the
    shared :func:`rollup_hash_sets` traversal scoped to the directory's own run. Otherwise a folder in
    the current scan was compared against its own identical copy in a previous scan of the same drive
    (two snapshots are not two backups), and a stale summary left behind by an earlier current run
    re-entered the candidate set. The old code ran one descendant query per candidate directory; this
    streams each run's hashed files exactly once and answers every one of that run's directories from it.
    """
    runs = sorted(scope.scan_run_ids)
    if not runs and not scope.include_history:
        return {}
    run_filter = ""
    run_params: tuple = ()
    if runs:
        run_filter = " AND e.scan_run_id IN (" + ",".join("?" for _ in runs) + ")"
        run_params = tuple(runs)
    rows = database.fetch_all(
        f"""SELECT ds.entry_id,e.scan_run_id,e.relative_path
           FROM directory_summaries ds JOIN filesystem_entries e ON e.id=ds.entry_id
           WHERE ds.recursive_file_count>=?{run_filter}""",
        (config.section("directory_overlap")["minimum_files"], *run_params),
    )
    by_run: dict[int, list[tuple[int, str]]] = {}
    for row in rows:
        by_run.setdefault(int(row["scan_run_id"]), []).append(
            (int(row["entry_id"]), row["relative_path"])
        )
    result: dict[int, set[str]] = {}
    for run_id, directories in by_run.items():
        for entry_id, hashes in rollup_hash_sets(database, directories, run_id).items():
            if hashes:
                result[entry_id] = hashes
    return result


def generate_candidate_directory_pairs(
    dir_hashes: dict[int, set[str]],
) -> set[tuple[int, int]]:
    """Only directories that share at least one verified content hash are compared."""
    from collections import defaultdict

    hash_to_dirs: dict[str, list[int]] = defaultdict(list)
    for directory_id, hashes in dir_hashes.items():
        for content_hash in hashes:
            hash_to_dirs[content_hash].append(directory_id)
    pairs: set[tuple[int, int]] = set()
    for sharing in hash_to_dirs.values():
        if not 2 <= len(sharing) <= MAX_SHARED_HASH_FANOUT:
            continue
        ordered = sorted(sharing)
        for i, left in enumerate(ordered):
            for right in ordered[i + 1 :]:
                pairs.add((left, right))
    return pairs


def _is_nested(left: tuple[int, str], right: tuple[int, str]) -> bool:
    """True when both folders are in one scan run and one contains the other.

    A folder always overlaps its own subfolder, so such a pair says nothing about backups or copies.
    The same relative path in two different runs is not nested.
    """
    if left[0] != right[0]:
        return False
    a, b = left[1], right[1]
    return a == "" or b == "" or a.startswith(b + "/") or b.startswith(a + "/")


def run_directory_overlap_analysis(
    database: Database,
    config: AppConfig,
    scope: AnalyserScope | None = None,
    job_id: int | None = None,
) -> None:
    from ..jobs import checkpoint

    scope = resolve_scope(database, scope)
    # When the delta fast path is live for a single-run scope, refresh the summaries incrementally:
    # copy every unchanged directory's prior summary onto its new id and recompute only the dirty ones
    # (the ancestor spine of what changed). This works even though the scanner reallocates entry ids,
    # because the remap follows scan_entry_changes.prior_entry_id rather than assuming stable ids. An
    # unchanged rescan streams nothing. Any doubt falls back to a full rebuild — always correct.
    cache_plan = None
    if scope.single_run_id is not None:
        cache_plan = plan_rollup_cache(database, config, scope.single_run_id)
    if cache_plan is not None:
        apply_rollup_cache(database, config, cache_plan)
    else:
        build_directory_summaries(database, config, scope)
    threshold = config.section("directory_overlap")["containment_threshold"]
    dir_hashes = _candidate_directory_hash_sets(database, config, scope)
    location = {
        int(r["id"]): (int(r["scan_run_id"]), r["relative_path"])
        for r in database.fetch_all(
            "SELECT id,scan_run_id,relative_path FROM filesystem_entries "
            "WHERE entry_type='directory' AND id IN (SELECT entry_id FROM directory_summaries)"
        )
    }
    pairs = [
        pair
        for pair in sorted(generate_candidate_directory_pairs(dir_hashes))
        if not _is_nested(location[pair[0]], location[pair[1]])
    ]
    for index, (a_id, b_id) in enumerate(pairs, 1):
        checkpoint(database, job_id, processed_count=index, state={"last_pair": [a_id, b_id]})
        hashes_a, hashes_b = dir_hashes[a_id], dir_hashes[b_id]
        containment = max(
            calculate_containment(hashes_a, hashes_b), calculate_containment(hashes_b, hashes_a)
        )
        if containment >= threshold:
            # The smaller (more likely contained/predecessor) directory is the source.
            source_id, target_id = (a_id, b_id) if len(hashes_a) <= len(hashes_b) else (b_id, a_id)
            upsert_relationship(
                database,
                "DIRECTORY",
                source_id,
                "DIRECTORY",
                target_id,
                "MOSTLY_CONTAINED_IN",
                containment,
                {
                    "shared_hashes": len(hashes_a & hashes_b),
                    "source_hashes": len(dir_hashes[source_id]),
                    "target_hashes": len(dir_hashes[target_id]),
                },
                "1",
            )
    # This analyser is a stage: the write primitives no longer commit per row, so the one
    # commit that makes its work durable belongs here.
    database.connect().commit()
