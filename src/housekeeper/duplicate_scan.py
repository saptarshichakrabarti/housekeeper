"""Narrow, review-ready exact-duplicate pipeline for ONE selected source (plan ticket A4).

Stages, all under one durable ``DUPLICATE_REVIEW`` root job (pause/cancel/resume escalate to the
root exactly as for quickstart): scan -> verified candidate links -> exact-group publication ->
scoped classification (protections) -> summaries. Document parsing, image similarity, chunking,
project inference and reports are never run. Nothing is moved, deleted or approved here.

Scope. Publication (``publish_groups``) derives membership from the *whole* current inventory, so a
group can contain members of other sources and its stored keeper can live there. That global fact is
left untouched. Candidates are derived afterwards, read-only, for the selected run only:

* keeper in the selected run  -> its in-scope siblings are candidates, all-or-nothing per group
  (any protected / hard-linked / unreadable / unclassified sibling blocks the whole group, as the
  review wizard does);
* keeper outside the selected run, or no longer current -> ``conflict``: nothing is offered; the user
  must pick a valid in-scope keeper or skip. The global keeper is never rewritten.
* run had read errors and an unreadable entry shares the group's size -> ``uncertain``: unavailable.

A missing classification blocks (protections could not be evaluated); it is never read as "safe".
"""

from __future__ import annotations

from itertools import groupby
from pathlib import Path
from typing import Any

from .analysers.exact_duplicates import _ensure_candidate_links, _group_verified
from .analysers.scope import AnalyserScope
from .config import config_fingerprint
from .jobs import check_cancelled, tracked_job, update_job
from .path_utils import normalize_absolute_path

PROFILE = "duplicate-review"
ROOT_JOB_TYPE = "DUPLICATE_REVIEW"
#: Candidate rows embedded in the summary; the totals always cover every group.
MAX_LISTED = 200
_BLOCKING_CLASSES = {"PROTECTED", "ERROR", "UNKNOWN"}
_VERIFIED = "l.link_status='VERIFIED' AND l.hash_verified=1 AND l.size_verified=1"


def _stage(database, config, label: str, parent: int, callback):
    with tracked_job(
        database, "EXACT_DUPLICATES", {"duplicate_review": label}, config_fingerprint(config),
        parent_job_id=parent,
    ) as job:
        return callback(job)


def _resolve_run(database, scanner, root: Path) -> tuple[int, int]:
    """(scan_run_id, source_root_id) of the run the scanner actually completed or reused."""
    run_id = scanner.last_run_id
    row = None
    if run_id is not None:
        row = database.fetch_one(
            "SELECT id,latest_complete_scan_run_id run FROM source_roots "
            "WHERE latest_complete_scan_run_id=?", (int(run_id),),
        )
    if row is None:  # unchanged-inventory reuse generates no run and leaves last_run_id unset
        row = database.fetch_one(
            "SELECT id,latest_complete_scan_run_id run FROM source_roots "
            "WHERE last_mount_path=? AND latest_complete_scan_run_id IS NOT NULL",
            (str(root),),
        )
    if row is None:
        raise RuntimeError(f"scan of {root} did not produce a complete run")
    return int(row["run"]), int(row["id"])


def _candidates(database, run_id: int, errored_sizes: set[int], partial: bool) -> dict[str, Any]:
    rows = database.iter_rows(
        f"""SELECT g.id gid,g.size_bytes gsize,g.canonical_entry_id keeper,e.id eid,
                   e.relative_path,e.absolute_path,e.size_bytes,e.nlink,e.scan_status,
                   c.classification
            FROM exact_duplicate_groups g
            JOIN exact_duplicate_members m ON m.group_id=g.id
            JOIN filesystem_entries e ON e.id=m.entry_id
            JOIN entry_content_links l ON l.entry_id=e.id AND {_VERIFIED}
            LEFT JOIN classifications c ON c.entry_id=e.id
            WHERE e.scan_run_id=? AND e.entry_type='file' AND g.content_object_id IS NOT NULL
            ORDER BY g.id,e.id""",
        (run_id,),
    )
    eligible: list[dict] = []
    conflicts: list[dict] = []
    blocked: list[dict] = []
    uncertain: list[dict] = []
    totals = dict.fromkeys(("eligible", "conflicts", "blocked", "uncertain", "files", "bytes"), 0)
    for gid, batch in groupby(rows, key=lambda row: int(row["gid"])):
        members = list(batch)
        keeper = members[0]["keeper"]
        size = int(members[0]["gsize"] or 0)
        ids = {int(m["eid"]) for m in members}
        if keeper is None or int(keeper) not in ids:
            # Not provable from the selected run: the keeper is on another source, is no longer
            # current, or lacks verified evidence here. Report it; never rewrite it.
            info = database.fetch_one(
                "SELECT scan_run_id FROM filesystem_entries WHERE id=?", (keeper,)
            ) if keeper is not None else None
            reason = (
                "KEEPER_OUT_OF_SCOPE"
                if info and int(info["scan_run_id"]) != run_id
                and database.fetch_one(
                    "SELECT 1 FROM source_roots WHERE latest_complete_scan_run_id=?",
                    (int(info["scan_run_id"]),),
                )
                else "KEEPER_STALE"
            )
            totals["conflicts"] += 1
            if len(conflicts) < MAX_LISTED:
                conflicts.append({"group_id": gid, "reason": reason, "size_bytes": size,
                                  "paths": [m["relative_path"] for m in members[:5]]})
            continue
        siblings = [m for m in members if int(m["eid"]) != int(keeper)]
        if not siblings:
            continue  # the only in-scope copy is the keeper: nothing to offer from this source
        if partial and size in errored_sizes:
            totals["uncertain"] += 1
            if len(uncertain) < MAX_LISTED:
                uncertain.append({"group_id": gid, "reason": "UNREADABLE_SAME_SIZE", "size_bytes": size})
            continue
        problems: list[str] = []
        for m in members:
            if m["scan_status"] == "ERROR":
                problems.append("unreadable file")
            elif (m["nlink"] or 0) > 1:
                problems.append("hard-linked file")
            elif m["classification"] is None:
                problems.append("protections not evaluated")
            elif m["classification"] in _BLOCKING_CLASSES:
                problems.append(f"classification is {m['classification']}")
            elif m["eid"] != keeper and m["classification"] not in {"REVIEW_SAFE", "REVIEW_PROBABLE"}:
                problems.append("copy is not classified for review")
        if problems:
            totals["blocked"] += 1
            if len(blocked) < MAX_LISTED:
                blocked.append({"group_id": gid, "reasons": sorted(set(problems)), "size_bytes": size})
            continue
        totals["eligible"] += 1
        totals["files"] += len(siblings)
        totals["bytes"] += len(siblings) * size
        if len(eligible) >= MAX_LISTED:
            continue
        keeper_row = next(m for m in members if int(m["eid"]) == int(keeper))
        eligible.append(
            {
                "group_id": gid,
                "size_bytes": size,
                "keeper": {"entry_id": int(keeper), "relative_path": keeper_row["relative_path"]},
                "candidates": [
                    {"entry_id": int(m["eid"]), "relative_path": m["relative_path"],
                     "size_bytes": int(m["size_bytes"] or 0)}
                    for m in siblings
                ],
            }
        )
    return {"eligible": eligible, "conflicts": conflicts, "blocked": blocked,
            "uncertain": uncertain, "totals": totals}


def run_duplicate_scan(database, config, source_root, resumes: int | None = None, progress=None) -> dict:
    """Scan ``source_root`` and prepare review-ready exact groups. Returns a JSON-ready summary.

    ``errors`` (int) counts scan and hashing read errors; ``partial`` is true when it is non-zero.
    ``scan_run_id`` is the run the scanner really used (never ``MAX(id)``). Pause/cancel raise
    ``JobPaused``/``JobCancelled`` from the root job; ``resumes`` records which terminal run this one
    continues, and an interrupted scan is resumed by the scanner itself.
    """
    from .drives import check_saved_source
    from .scanner import DriveScanner

    root = Path(source_root)
    if not root.exists():
        raise FileNotFoundError(f"source path does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"source must be a directory, not a file: {root}")
    root = normalize_absolute_path(root)
    if config.workspace.resolve().is_relative_to(root.resolve()):
        raise ValueError("Choose a workspace outside the scanned folder")
    check_saved_source(database, root)
    scope_json: dict[str, Any] = {"source_root": str(root), "profile": PROFILE}
    if resumes is not None:
        scope_json["resumes"] = resumes

    with tracked_job(database, ROOT_JOB_TYPE, scope_json, config_fingerprint(config)) as pipeline:
        stages = 5
        done = 0

        def begin(label: str) -> None:
            nonlocal done
            if progress:
                progress(label, done + 1, stages)
            update_job(database, pipeline, processed_count=done, total_estimate=stages,
                       current_item=label)
            done += 1

        begin(f"scanning {root} (read-only; nothing is moved)")
        scanner = DriveScanner(database, config)
        counts = scanner.scan(root, parent_job_id=pipeline)
        scan_errors = int(counts.get("errors", 0)) if isinstance(counts, dict) else 0
        run_id, source_root_id = _resolve_run(database, scanner, root)
        reused = bool(getattr(scanner, "reused_unchanged_inventory", False))
        scope = AnalyserScope.for_run(run_id)
        update_job(database, pipeline, checkpoint={
            "profile": PROFILE, "source_root_id": source_root_id, "scan_run_id": run_id,
        })

        begin("verifying candidate duplicates")
        check_cancelled(database, pipeline)
        link_result = _stage(
            database, config, "candidate-links", pipeline,
            lambda job: _ensure_candidate_links(database, config, scope, job),
        )
        hash_errors = int(link_result.get("errors", 0))

        begin("publishing exact groups")
        _stage(database, config, "publish-groups", pipeline,
               lambda job: _group_verified(database, scope, job, config))

        begin("applying protections")
        from .policies import classify_all_entries

        _stage(database, config, "classify", pipeline,
               lambda job: classify_all_entries(database, config, job_id=job, scope=scope))

        begin("preparing review summary")
        database.refresh_materialized_summaries(run_id)

        errors = scan_errors + hash_errors
        errored_sizes = {
            int(r["s"]) for r in database.fetch_all(
                "SELECT DISTINCT size_bytes s FROM filesystem_entries e "
                "LEFT JOIN file_signatures f ON f.entry_id=e.id "
                "WHERE scan_run_id=? AND entry_type='file' AND (scan_status='ERROR' OR f.hash_status='ERROR') "
                "AND size_bytes IS NOT NULL", (run_id,))
        }
        found = _candidates(database, run_id, errored_sizes, partial=errors > 0)
        eligible = found["eligible"]
        files = database.fetch_one(
            "SELECT COUNT(*) n FROM filesystem_entries WHERE entry_type='file' AND scan_run_id=?",
            (run_id,),
        )
        totals = found["totals"]
        summary = {
            "profile": PROFILE,
            "source_root": str(root),
            "source_root_id": source_root_id,
            "scan_run_id": run_id,
            "root_job_id": pipeline,
            "resumes": resumes,
            "reused_inventory": reused,
            "files": int(files["n"]) if files else 0,
            "errors": errors,
            "partial": errors > 0,
            "deep_analysis": False,
            "groups": totals["eligible"],
            "candidate_files": totals["files"],
            "estimated_redundant_bytes": totals["bytes"],
            "exclusions": {
                "keeper_conflicts": totals["conflicts"],
                "blocked_groups": totals["blocked"],
                "uncertain_groups": totals["uncertain"],
            },
            "conflicts": found["conflicts"][:MAX_LISTED],
            "blocked": found["blocked"][:MAX_LISTED],
            "uncertain": found["uncertain"][:MAX_LISTED],
            "eligible": eligible[:MAX_LISTED],
            "eligible_truncated": totals["eligible"] > MAX_LISTED,
        }
        update_job(database, pipeline, processed_count=stages, error_count=errors,
                   current_item="complete",
                   checkpoint={k: v for k, v in summary.items()
                               if k not in {"conflicts", "blocked", "uncertain", "eligible"}})
        return summary
