"""Change-proportional downstream analysis (PR 7).

Exact-duplicate publication and directory rollup both normally rebuild their output against the whole
current inventory. When the delta inventory is live and a rescan reused *stable* entry ids, almost all
of that output is already correct: a content object whose membership a change could not have touched,
and a directory no change sits under, do not need rebuilding. This module derives that **dirty set**
from the one thing a rescan always records — ``scan_entry_changes`` — and hands the analysers a narrowed
plan. Everything here is advisory: a caller that cannot build a plan falls back to a full pass, which is
always correct, only slower.

Gating (all required; any miss ⇒ ``None`` ⇒ full pass):
  * ``[incremental] delta_enabled`` is true — the feature is off by default;
  * ``delta.live.live_generation(database, config, run_id)`` returns an int — the delta shadow store is
    live and in parity for this run (imported lazily; its absence is just "no fast path");
  * ``run_id`` is a single current-inventory run with a recorded change set (a baseline existed);
  * **stable ids**: every ``UNCHANGED`` row carries ``prior_entry_id == entry_id``. The legacy scanner
    allocates a fresh ``filesystem_entries`` row per run, so an unchanged file's id moves every scan;
    reusing a group's old member ids would then publish stale ids. This check reads straight from the
    change record, so the fast path turns itself off under the legacy scanner without trusting the delta
    layer blindly, and turns on only when ids are genuinely carried forward.

Dirty set. For the content objects a group is keyed on:
  * **gained/new** — content linked by a current-run entry that is not ``UNCHANGED``/``MISSING``: a new
    copy, a changed copy, a move target;
  * **vacated** — content linked by the *prior* entry of a changed or missing row: the copy that left or
    changed, so a group that lost its second copy is retired and a decremented one is rewritten.
Membership for that content is still rederived against the complete current inventory by the publisher,
so a subset scope can never drop a peer on another drive. Directories dirty the ancestor spine of every
changed path (and changed directories themselves), which — across multiple roots — skips every root a
rescan did not touch.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..config import AppConfig
from ..database import Database
from .scope import current_inventory_runs

#: Current-run statuses whose entry contributes a *current* content object to the dirty set. Everything
#: a rescan records except an untouched file and a vanished one (which has no current entry at all).
_GAINED_STATUSES = (
    "NEW",
    "CONTENT_POSSIBLY_CHANGED",
    "METADATA_CHANGED",
    "MOVED_OR_RENAMED_CANDIDATE",
    "ERROR",
)
#: Statuses whose *prior* entry's content left the current inventory or was replaced.
_VACATED_STATUSES = (
    "MISSING",
    "CONTENT_POSSIBLY_CHANGED",
    "METADATA_CHANGED",
    "MOVED_OR_RENAMED_CANDIDATE",
    "ERROR",
)


def delta_fast_path_enabled(config: AppConfig) -> bool:
    """The operator opt-in. Off by default until the delta inventory is proven at parity."""
    return bool(config.section("incremental").get("delta_enabled", False))


def _live_generation(database: Database, config: AppConfig, run_id: int) -> int | None:
    """The live delta generation for ``run_id``, or ``None`` when the delta layer is absent/not live.

    Imported lazily and defensively: the function is provided by ``housekeeper.delta.live`` (a separate
    unit). If that module does not exist yet, raises, or returns a non-int, the fast path is simply not
    available and the caller runs a full pass.
    """
    try:
        from ..delta.live import live_generation  # type: ignore[attr-defined]
    except ImportError:
        return None
    try:
        generation = live_generation(database, config, run_id)
    except (LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None
    if generation is None:
        return None
    try:
        return int(generation)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class IncrementalPlan:
    """What a rescan actually needs to recompute, and nothing else.

    ``content_ids`` is the dirty content-object set for exact-duplicate publication; ``directory_ids`` is
    the dirty directory-entry set for the rollup. Both are frozensets, bounded by what changed, so a run
    with no churn yields empty sets (a legitimate "publish nothing / rebuild nothing" plan) and a small
    churn yields small sets. ``generation`` and ``changed_entries`` are diagnostics for callers/tests.
    """

    run_id: int
    generation: int
    runs: frozenset[int]
    content_ids: frozenset[int]
    directory_ids: frozenset[int]
    changed_entries: int


def _baseline_and_stable(database: Database, run_id: int) -> int | None:
    """Row count of the run's change set if it has a baseline and reused stable ids, else ``None``.

    ``None`` means fall back: either no change set was recorded (a first scan — nothing to diff against),
    or at least one unchanged entry's id was reallocated this run (the legacy per-run row allocation), so
    previously published member ids cannot be trusted to still be current.
    """
    total = database.fetch_one(
        "SELECT COUNT(*) n FROM scan_entry_changes WHERE scan_run_id=?", (run_id,)
    )
    if not total or not int(total["n"]):
        return None
    reallocated = database.fetch_one(
        """SELECT COUNT(*) n FROM scan_entry_changes
           WHERE scan_run_id=? AND change_status='UNCHANGED'
             AND (json_extract(evidence_json,'$.prior_entry_id') IS NULL
                  OR json_extract(evidence_json,'$.prior_entry_id')<>entry_id)""",
        (run_id,),
    )
    if reallocated and int(reallocated["n"]):
        return None
    return int(total["n"])


def _dirty_content_ids(database: Database, run_id: int) -> frozenset[int]:
    """Content objects whose current membership this run could have changed (gained ∪ vacated)."""
    gained_marks = ",".join("?" for _ in _GAINED_STATUSES)
    vacated_marks = ",".join("?" for _ in _VACATED_STATUSES)
    rows = database.fetch_all(
        f"""SELECT DISTINCT l.content_object_id cid FROM scan_entry_changes ch
              JOIN entry_content_links l ON l.entry_id=ch.entry_id
            WHERE ch.scan_run_id=? AND ch.change_status IN ({gained_marks})
              AND l.content_object_id IS NOT NULL
            UNION
            SELECT DISTINCT l.content_object_id cid FROM scan_entry_changes ch
              JOIN entry_content_links l ON l.entry_id=COALESCE(
                 json_extract(ch.evidence_json,'$.prior_entry_id'),
                 json_extract(ch.evidence_json,'$.previous_entry_id'),
                 ch.entry_id)
            WHERE ch.scan_run_id=? AND ch.change_status IN ({vacated_marks})
              AND l.content_object_id IS NOT NULL""",
        (run_id, *_GAINED_STATUSES, run_id, *_VACATED_STATUSES),
    )
    return frozenset(int(row["cid"]) for row in rows)


def _ancestor_paths(relative_path: str) -> set[str]:
    """Every directory that contains ``relative_path`` — its proper prefixes, including the root ``''``."""
    ancestors = {""}
    parts = relative_path.split("/")
    for depth in range(1, len(parts)):
        ancestors.add("/".join(parts[:depth]))
    return ancestors


def _dirty_directory_ids(database: Database, run_id: int) -> frozenset[int]:
    """Directory entries that sit on the ancestor spine of a change, or that changed themselves."""
    changed = database.fetch_all(
        "SELECT relative_path,change_status FROM scan_entry_changes "
        "WHERE scan_run_id=? AND change_status<>'UNCHANGED'",
        (run_id,),
    )
    if not changed:
        return frozenset()
    paths: set[str] = set()
    for row in changed:
        rel = row["relative_path"]
        paths |= _ancestor_paths(rel)
        # A directory recorded as changed (e.g. METADATA_CHANGED on a folder whose child set moved) is
        # itself dirty, not only its ancestors.
        paths.add(rel)
    rows = database.fetch_all(
        """SELECT id FROM filesystem_entries
           WHERE scan_run_id=? AND entry_type='directory'
             AND relative_path IN (SELECT value FROM json_each(?))""",
        (run_id, json.dumps(sorted(paths))),
    )
    return frozenset(int(row["id"]) for row in rows)


#: The verified-evidence predicate, as a bare condition over an ``entry_content_links`` alias ``l``.
_VERIFIED = "l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1"


@dataclass(frozen=True)
class ExactRemapPlan:
    """The exact-duplicate publisher's dirty set *plus* the run whose id remap must be applied.

    Unlike :class:`IncrementalPlan`, this plan does **not** require the scanner to carry entry ids
    forward. The real scanner allocates a fresh ``filesystem_entries`` row per run, so every unchanged
    file's id moves every scan and the stable-id fast path never engaged. Here the publisher instead
    reconciles the previous publication onto the current run's ids with the ``prior_entry_id → entry_id``
    map the change record already holds (``run_id`` names the run that carries it), and refreshes only
    the content whose membership could actually have changed (``content_ids``).

    Correctness is guarded up front: a plan is produced only when the previous publication is complete
    and current as of the run just before this one, so the bulk remap can never leave a stale member
    behind. On any doubt ``plan_exact_remap`` returns ``None`` and the publisher runs a full pass.
    """

    run_id: int
    generation: int
    runs: frozenset[int]
    content_ids: frozenset[int]
    changed_entries: int


def _newly_verified_content_ids(database: Database, run_id: int) -> frozenset[int]:
    """Content whose unchanged copy only became verified *this* run.

    A file can be ``UNCHANGED`` by metadata yet join a group for the first time: its prior snapshot was
    never hashed (so no verified link was carried forward) and this run's candidate pass hashed it. Its
    membership changed without a non-``UNCHANGED`` status, so the status-based dirty set misses it; this
    catches it, and the publisher then rederives every peer of that content against the full inventory.
    """
    rows = database.fetch_all(
        f"""SELECT DISTINCT l.content_object_id cid FROM scan_entry_changes ch
              JOIN entry_content_links l ON l.entry_id=ch.entry_id
            WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
              AND l.content_object_id IS NOT NULL AND {_VERIFIED}
              AND NOT EXISTS (SELECT 1 FROM entry_content_links pl
                WHERE pl.entry_id=json_extract(ch.evidence_json,'$.prior_entry_id')
                  AND pl.link_status='VERIFIED' AND pl.hash_verified=1 AND pl.size_verified=1)""",
        (run_id,),
    )
    return frozenset(int(row["cid"]) for row in rows)


def _lost_verification_content_ids(database: Database, run_id: int) -> frozenset[int]:
    """Content whose unchanged copy *stopped* being verified this run.

    The mirror of :func:`_newly_verified_content_ids`: a file can be ``UNCHANGED`` by metadata yet have
    the verified link its prior snapshot carried fail to carry forward (the link was downgraded, dropped,
    or the fresh entry row never had hash/size reconfirmed). Its membership shrank without a
    non-``UNCHANGED`` status, so the status dirty set misses it — and the bulk remap would otherwise
    repoint the published member onto the current entry, which no longer carries a verified link: a stale,
    unverifiable member a full pass would have retired. Marking the content dirty routes it through the
    full membership derivation instead, which drops the unverified copy. Keyed on the *prior* entry's
    verified link because the current entry may carry no usable link at all.
    """
    rows = database.fetch_all(
        f"""SELECT DISTINCT pl.content_object_id cid FROM scan_entry_changes ch
              JOIN entry_content_links pl
                ON pl.entry_id=json_extract(ch.evidence_json,'$.prior_entry_id')
            WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
              AND pl.content_object_id IS NOT NULL
              AND pl.link_status='VERIFIED' AND pl.hash_verified=1 AND pl.size_verified=1
              AND NOT EXISTS (SELECT 1 FROM entry_content_links l
                WHERE l.entry_id=ch.entry_id AND l.content_object_id=pl.content_object_id
                  AND {_VERIFIED})""",
        (run_id,),
    )
    return frozenset(int(row["cid"]) for row in rows)


def _override_content_ids(database: Database) -> frozenset[int]:
    """Content carrying a user canonical override.

    Overrides pin the keeper and are user data the remap cannot safely re-rank; refreshing their content
    through the publisher re-applies the override against the current entries, so a changed or stale
    override always falls back to the authoritative full keeper selection instead of being remapped.
    """
    rows = database.fetch_all(
        """SELECT g.content_object_id cid FROM canonical_overrides o
           JOIN exact_duplicate_groups g ON g.id=o.duplicate_group_id
           WHERE g.content_object_id IS NOT NULL"""
    )
    return frozenset(int(row["cid"]) for row in rows)


#: Sentinel from :func:`_previous_run_id` when unchanged entries diff against more than one baseline run.
#: Distinct from ``None`` (no unchanged entries at all) so the caller can fall back rather than guess.
_PRIOR_RUN_AMBIGUOUS = -1


def _previous_run_id(database: Database, run_id: int) -> int | None:
    """The run this scan diffed against — the run every ``prior_entry_id`` belongs to.

    A single-run scope is one source root, so there is normally exactly one such baseline run; it is the
    only run the published members of a fresh prior publication may legitimately reference. Returns
    ``None`` when nothing is unchanged (no baseline to check against), the single baseline run id, or
    :data:`_PRIOR_RUN_AMBIGUOUS` when the prior ids span several runs (an ambiguous partial result).
    """
    rows = database.fetch_all(
        """SELECT DISTINCT fe.scan_run_id r FROM scan_entry_changes ch
           JOIN filesystem_entries fe ON fe.id=json_extract(ch.evidence_json,'$.prior_entry_id')
           WHERE ch.scan_run_id=? AND ch.change_status='UNCHANGED'
             AND json_extract(ch.evidence_json,'$.prior_entry_id') IS NOT NULL""",
        (run_id,),
    )
    runs = {int(row["r"]) for row in rows}
    if len(runs) > 1:
        # Ambiguous baseline: the unchanged entries' prior ids span more than one run. The currency
        # check below assumes a single baseline (one source root diffed against one prior snapshot), so
        # ``_PRIOR_RUN_AMBIGUOUS`` forces a conservative full pass rather than remapping against the
        # wrong baseline.
        return _PRIOR_RUN_AMBIGUOUS
    return next(iter(runs)) if runs else None


def _remap_is_complete(
    database: Database,
    current_runs: frozenset[int],
    dirty_ids: frozenset[int],
    previous_id: int | None,
) -> bool:
    """Whether the previous publication can be remapped without leaving a stale membership.

    Two conditions, both read-only:
      * **completeness** — every content duplicated in the current inventory that this run does *not*
        refresh must already own a published group. Otherwise an earlier analysis never published it
        (a first scan, or exact analysis skipped last time) and the remap has nothing to carry forward,
        which would silently drop a live group the full pass would create.
      * **currency** — no live group's published member may come from a run other than the one this scan
        diffed against. A member from an older run means the previous analysis ran before the last scan,
        so the ``prior_entry_id`` map (which spans only the last scan) cannot reach it.
    Either failing ⇒ fall back to a full pass, which is always correct.
    """
    run_list = ",".join(str(r) for r in sorted(current_runs))  # schema ids, never user input
    missing = database.fetch_one(
        f"""SELECT 1 FROM (
              SELECT l.content_object_id cid FROM entry_content_links l
              JOIN filesystem_entries e ON e.id=l.entry_id
              WHERE {_VERIFIED} AND e.entry_type='file' AND e.scan_run_id IN ({run_list})
              GROUP BY l.content_object_id HAVING COUNT(*)>1) cur
            WHERE cur.cid NOT IN (SELECT value FROM json_each(?))
              AND cur.cid NOT IN (SELECT content_object_id FROM exact_duplicate_groups
                                  WHERE content_object_id IS NOT NULL)
            LIMIT 1""",
        (json.dumps(sorted(dirty_ids)),),
    )
    if missing:
        return False
    if previous_id is None:
        # Nothing is unchanged, so there is no live group to remap and no currency to check.
        return True
    stale = database.fetch_one(
        f"""SELECT 1 FROM exact_duplicate_members m
            JOIN filesystem_entries e ON e.id=m.entry_id
            JOIN exact_duplicate_groups g ON g.id=m.group_id
            WHERE e.scan_run_id<>? AND e.scan_run_id NOT IN ({run_list})
              AND EXISTS (SELECT 1 FROM entry_content_links l
                JOIN filesystem_entries fe ON fe.id=l.entry_id
                WHERE l.content_object_id=g.content_object_id AND fe.scan_run_id IN ({run_list})
                  AND {_VERIFIED})
            LIMIT 1""",
        (int(previous_id),),
    )
    return not stale


def plan_exact_remap(
    database: Database, config: AppConfig, run_id: int | None
) -> ExactRemapPlan | None:
    """A remap plan for the exact-duplicate publisher, or ``None`` to publish the whole scope.

    Pure and side-effect free. Gating (any miss ⇒ ``None``):
      * the operator opt-in ``[incremental] delta_enabled``;
      * ``_live_generation`` returns an int — the delta shadow store is live and at parity;
      * ``run_id`` is a current-inventory run (the publisher rederives membership over that inventory);
      * a change set was recorded for it (a baseline existed — a first scan has nothing to remap from);
      * the unchanged entries diff against a *single* baseline run (:func:`_previous_run_id` does not
        report ``_PRIOR_RUN_AMBIGUOUS``);
      * the previous publication is complete and current (:func:`_remap_is_complete`).

    The dirty set unions status-based churn with content that only became verified this run, content
    that *lost* its verified copy this run, and override-pinned content, so a membership change that is
    invisible to the change status alone still routes through the full membership derivation instead of
    the bulk id remap.
    """
    if run_id is None or not delta_fast_path_enabled(config):
        return None
    generation = _live_generation(database, config, run_id)
    if generation is None:
        return None
    runs = current_inventory_runs(database)
    rid = int(run_id)
    if rid not in runs:
        return None
    total = database.fetch_one(
        "SELECT COUNT(*) n FROM scan_entry_changes WHERE scan_run_id=?", (rid,)
    )
    if not total or not int(total["n"]):
        return None
    previous_id = _previous_run_id(database, rid)
    if previous_id == _PRIOR_RUN_AMBIGUOUS:
        return None
    dirty = (
        _dirty_content_ids(database, rid)
        | _newly_verified_content_ids(database, rid)
        | _lost_verification_content_ids(database, rid)
        | _override_content_ids(database)
    )
    if not _remap_is_complete(database, runs, dirty, previous_id):
        return None
    return ExactRemapPlan(
        run_id=rid,
        generation=generation,
        runs=runs,
        content_ids=dirty,
        changed_entries=int(total["n"]),
    )


def plan_incremental(
    database: Database, config: AppConfig, run_id: int | None
) -> IncrementalPlan | None:
    """A dirty-set plan for ``run_id``, or ``None`` when a full pass is the safe choice.

    Pure and side-effect free: it only reads the already-persisted change record and content links. The
    conservative answer is always ``None`` — on any doubt the caller rebuilds everything.
    """
    if run_id is None or not delta_fast_path_enabled(config):
        return None
    generation = _live_generation(database, config, run_id)
    if generation is None:
        return None
    runs = current_inventory_runs(database)
    if int(run_id) not in runs:
        # The run must be part of the inventory the publisher will rederive membership over; otherwise a
        # narrowed refresh would describe a snapshot no reader sees.
        return None
    changed_entries = _baseline_and_stable(database, int(run_id))
    if changed_entries is None:
        return None
    return IncrementalPlan(
        run_id=int(run_id),
        generation=generation,
        runs=runs,
        content_ids=_dirty_content_ids(database, int(run_id)),
        directory_ids=_dirty_directory_ids(database, int(run_id)),
        changed_entries=changed_entries,
    )
