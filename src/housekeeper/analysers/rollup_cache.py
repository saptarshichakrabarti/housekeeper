"""Incremental directory rollups that survive entry-id reallocation (PR 8).

The rollup writer (:mod:`directory_overlap`) can already rebuild only a *subset* of directory summaries
and keep the rest, but the fast path that chooses that subset
(:func:`incremental_analysis.plan_incremental`) gates on **stable entry ids**: every ``UNCHANGED`` row
must carry ``prior_entry_id == entry_id``. The real :class:`DriveScanner` allocates a fresh
``filesystem_entries`` row per run, so an unchanged file's id moves every scan, that check fails, and a
rescan rebuilds *every* summary from scratch — the incremental rollup never actually fires in production.

This module makes the incremental rollup work **without** stable ids. A rescan always records, per
current entry, ``scan_entry_changes.evidence_json.prior_entry_id`` — the previous run's row for the same
path. For a directory whose subtree did not change, last run's summary is still exact, so it is *copied
onto the new id* via that mapping instead of recomputed. Only directories on the ancestor spine of a
change (and changed directories themselves) are rebuilt.

Invalidation. A directory is dirty when **any** descendant appears in the change set with a status other
than ``UNCHANGED`` — a new, changed (including a file whose content hash changed), moved, errored or
missing path. The ancestor spine of every such path, plus the changed path itself, is marked dirty; a
directory outside that set is remapped untouched. This is exactly the membership a full rebuild would
produce: an unchanged subtree is byte-identical, so its prior summary is its current summary.

Safety. Every gate is conservative — on any doubt :func:`plan_rollup_cache` returns ``None`` and the
caller runs a full pass, which is always correct, only slower. It returns ``None`` when the delta
feature is off, the delta layer is not live for the run, the run is not the current inventory, no change
set was recorded (a first scan — no baseline), a clean directory has no prior id to map, or a clean
directory's prior summary is missing (an incomplete baseline). When nothing changed, the dirty set is
empty and :func:`apply_rollup_cache` streams *nothing*: it only remaps ids.

What it cannot avoid. An exact root summary needs every descendant's hash set (distinct and duplicate
counts are not derivable from child summaries), and the root sits on the ancestor spine of every change,
so *any* churn restreams that one run's files once. The guaranteed wins are therefore an unchanged
rescan (no stream at all) and, across a multi-root inventory, every root a rescan did not touch (never
streamed, its summaries left in place).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..config import AppConfig
from ..database import Database
from . import incremental_analysis
from .directory_rollup import SPILL_THRESHOLD_FILES, rollup_run
from .scope import current_inventory_runs

#: The non-key columns of ``directory_summaries`` in insert order, shared by the remap and the recompute.
_SUMMARY_VALUE_COLUMNS = (
    "recursive_file_count",
    "recursive_directory_count",
    "recursive_size_bytes",
    "unique_full_hash_count",
    "duplicate_file_count",
    "extension_distribution_json",
    "earliest_modified_at",
    "latest_modified_at",
    "content_signature",
)
_INSERT_SQL = (
    "INSERT INTO directory_summaries(entry_id," + ",".join(_SUMMARY_VALUE_COLUMNS) + ") "
    "VALUES(" + ",".join("?" for _ in range(len(_SUMMARY_VALUE_COLUMNS) + 1)) + ")"
)


def spill_threshold(config: AppConfig) -> int:
    """Per-file column spill threshold for the rollup, from ``[directory_overlap] rollup_spill_threshold``.

    When the setting is absent the automatic bound :data:`directory_rollup.SPILL_THRESHOLD_FILES` is
    returned, so ordinary runs stay in memory and only very large inventories spill; ``0`` explicitly
    disables spilling and a positive value is the file-count cutoff (see :mod:`directory_rollup`).
    """
    raw = config.section("directory_overlap").get("rollup_spill_threshold")
    if raw is None or raw == "":
        return SPILL_THRESHOLD_FILES
    return int(raw)


def _ancestor_paths(relative_path: str) -> set[str]:
    """Every directory that contains ``relative_path`` — its proper prefixes, including the root ``''``."""
    ancestors = {""}
    parts = relative_path.split("/")
    for depth in range(1, len(parts)):
        ancestors.add("/".join(parts[:depth]))
    return ancestors


def _dirty_paths(database: Database, run_id: int) -> set[str] | None:
    """Directory paths whose recursive summary a change could have altered, or ``None`` to fall back.

    Dirtiness has two sources, both dirtying a path's whole ancestor spine (and, for a directory, the
    path itself):

    * Every non-``UNCHANGED`` change (including a ``MISSING`` prior path, whose drive-relative ancestors
      are the same directories).
    * An ``UNCHANGED`` file whose verified content hash nonetheless differs from its prior run's —
      ``file_signatures.full_hash`` gained, lost or replaced. The change classifier looks only at
      metadata and so calls these rows unchanged, but the rollup summarises *content*: remapping such a
      directory would copy a stale hash set (and distinct/duplicate counts, and signature) forward.

    The hash comparison is streamed in SQL (``cur.full_hash IS NOT prior.full_hash``, NULL-safe), so only
    the genuinely differing rows cross into Python — never the whole run. Returns ``None`` when the
    evidence is ambiguous: an ``UNCHANGED`` file carries no ``prior_entry_id`` to compare against, so a
    content change cannot be ruled out and the caller must run a safe full pass.
    """
    paths: set[str] = set()
    changed = database.iter_rows(
        """SELECT ch.relative_path, e.entry_type FROM scan_entry_changes ch
           LEFT JOIN filesystem_entries e
             ON e.scan_run_id=ch.scan_run_id AND e.id=ch.entry_id
           WHERE ch.scan_run_id=? AND ch.change_status<>'UNCHANGED'""",
        (run_id,),
        10_000,
    )
    for row in changed:
        rel = row[0]
        paths |= _ancestor_paths(rel)
        if row[1] == "directory":
            paths.add(rel)

    # An UNCHANGED file lacking a prior_entry_id cannot be compared against the previous run: its content
    # may or may not have changed, so the evidence is ambiguous and the whole plan is abandoned.
    ambiguous = database.fetch_one(
        """SELECT 1 FROM scan_entry_changes ch
           JOIN filesystem_entries e
             ON e.scan_run_id=ch.scan_run_id AND e.id=ch.entry_id AND e.entry_type='file'
           WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
             AND json_extract(ch.evidence_json,'$.prior_entry_id') IS NULL
           LIMIT 1""",
        (run_id,),
    )
    if ambiguous is not None:
        return None

    # UNCHANGED files whose verified content hash differs from the prior run's (NULL-safe, so a gained or
    # lost hash counts). The LEFT JOINs and the IS NOT predicate run in SQLite; only differing rows stream.
    content_changed = database.iter_rows(
        """SELECT ch.relative_path FROM scan_entry_changes ch
           JOIN filesystem_entries e
             ON e.scan_run_id=ch.scan_run_id AND e.id=ch.entry_id AND e.entry_type='file'
           LEFT JOIN file_signatures cur ON cur.entry_id=ch.entry_id
           LEFT JOIN file_signatures prior
             ON prior.entry_id=json_extract(ch.evidence_json,'$.prior_entry_id')
           WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
             AND cur.full_hash IS NOT prior.full_hash""",
        (run_id,),
        10_000,
    )
    for row in content_changed:
        paths |= _ancestor_paths(row[0])
    return paths


@dataclass(frozen=True)
class RollupCachePlan:
    """How to refresh one run's directory summaries incrementally.

    ``remap`` maps each unchanged directory's *prior* entry id to its *new* id — its summary is copied
    across unchanged. ``dirty_ids`` are the new directory ids to recompute. ``directories`` is the whole
    run's ``(new id, relative_path)`` list, needed by :func:`rollup_run` to derive exact recursive
    counts for the dirty directories. An empty ``dirty_ids`` is a legitimate "remap only, stream
    nothing" plan.
    """

    run_id: int
    generation: int
    runs: frozenset[int]
    remap: dict[int, int]
    dirty_ids: frozenset[int]
    directories: list[tuple[int, str]]


def plan_rollup_cache(
    database: Database, config: AppConfig, run_id: int | None
) -> RollupCachePlan | None:
    """A remap-and-recompute plan for ``run_id``, or ``None`` when a full rebuild is the safe choice.

    Pure and side-effect free: it only reads the persisted change record and prior summaries.
    """
    if run_id is None or not incremental_analysis.delta_fast_path_enabled(config):
        return None
    generation = incremental_analysis._live_generation(database, config, run_id)
    if generation is None:
        return None
    run_id = int(run_id)
    runs = current_inventory_runs(database)
    if run_id not in runs:
        # The run must be the inventory overlap candidates will be derived over; otherwise a narrowed
        # refresh would describe a snapshot no reader sees.
        return None
    total = database.fetch_one(
        "SELECT COUNT(*) n FROM scan_entry_changes WHERE scan_run_id=?", (run_id,)
    )
    if not total or not int(total["n"]):
        # No change set: a first scan with nothing to diff against. No baseline to remap from.
        return None

    dirty_paths = _dirty_paths(database, run_id)
    if dirty_paths is None:
        return None
    rows = database.fetch_all(
        """SELECT e.id AS id, e.relative_path AS rel,
                  json_extract(ch.evidence_json,'$.prior_entry_id') AS prior
           FROM filesystem_entries e
           LEFT JOIN scan_entry_changes ch
             ON ch.scan_run_id=e.scan_run_id AND ch.entry_id=e.id
           WHERE e.scan_run_id=? AND e.entry_type='directory'""",
        (run_id,),
    )
    directories = [(int(row["id"]), row["rel"]) for row in rows]
    remap: dict[int, int] = {}
    dirty_ids: set[int] = set()
    for row in rows:
        new_id = int(row["id"])
        if row["rel"] in dirty_paths:
            dirty_ids.add(new_id)
            continue
        prior = row["prior"]
        if prior is None:
            # A clean directory the rescan did not map to a prior row: the baseline is incomplete, so
            # a remap could not reproduce its summary. Fall back to a full rebuild.
            return None
        remap[int(prior)] = new_id

    if remap:
        present = {
            int(r["entry_id"])
            for r in database.fetch_all(
                "SELECT entry_id FROM directory_summaries "
                "WHERE entry_id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(remap)),),
            )
        }
        if present != set(remap):
            # A clean directory whose prior summary was never written (e.g. a scoped earlier run):
            # incomplete baseline, so rebuild everything rather than leave a hole.
            return None

    return RollupCachePlan(
        run_id=run_id,
        generation=int(generation),
        runs=runs,
        remap=remap,
        dirty_ids=frozenset(dirty_ids),
        directories=directories,
    )


def apply_rollup_cache(database: Database, config: AppConfig, plan: RollupCachePlan) -> None:
    """Materialise ``plan``: copy unchanged summaries onto new ids, recompute only the dirty ones.

    When ``plan.dirty_ids`` is empty no file is streamed — the whole refresh is an id remap. The commit
    belongs to the caller's stage, but this writes its rows and commits so the summary table is
    consistent before overlap candidates are read from it.
    """
    connection = database.connect()
    all_ids = [new_id for new_id, _path in plan.directories]
    # Idempotence: clear any summary already present for this run's directories (a re-run of the stage).
    connection.execute(
        "DELETE FROM directory_summaries WHERE entry_id IN (SELECT value FROM json_each(?))",
        (json.dumps(all_ids),),
    )

    if plan.remap:
        prior = database.fetch_all(
            "SELECT entry_id," + ",".join(_SUMMARY_VALUE_COLUMNS) + " FROM directory_summaries "
            "WHERE entry_id IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(plan.remap)),),
        )
        remapped = [
            (plan.remap[int(row["entry_id"])], *(row[column] for column in _SUMMARY_VALUE_COLUMNS))
            for row in prior
        ]
        connection.executemany(_INSERT_SQL, remapped)

    if plan.dirty_ids:
        threshold = spill_threshold(config)
        recomputed = [
            row
            for row in rollup_run(database, plan.directories, plan.run_id, threshold)
            if row[0] in plan.dirty_ids
        ]
        connection.executemany(_INSERT_SQL, recomputed)

    connection.commit()
