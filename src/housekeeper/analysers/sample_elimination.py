"""Eliminate same-size files from full hashing by comparing small samples (PR 4, off by default).

**A sample can only prove two files differ; it never establishes equality.** A file is spared a full
read only when (a) it is the sole name of its physical file, (b) every independent physical file of
its size cohort in scope, linked or not, has a successfully read sample under the same scheme and
algorithm, and (c) no other physical file shares its sample digest. Anything else (a read error, a
file that changed while being sampled, a peer without a sample) leaves the whole cohort to the
normal full-hash path. Samples are never compared with full digests and never create content links.

Scope: standalone exact search (``find_duplicates``) over a plain single-snapshot scope only. Deep
analysis and ``--verify`` keep the full candidate path.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import AppConfig, performance_profile
from ..core import counters
from ..core.io_scheduler import device_key_for_entry, get_io_scheduler
from ..core.worker_pool import bounded_map
from ..database import Database
from ..hashing import _open_for_hash, new_hasher, workspace_hash_algorithm
from ..jobs import check_cancelled
from .scope import AnalyserScope

#: Storage classes for which sampling may be auto-enabled once an operator opts in. Rotational and
#: network storage are deliberately excluded: the PR 4 plan bars sampling from defaulting on there
#: until it has been measured on a real rotational disk. Listing an unsupported class has no effect.
_AUTO_ENABLE_SUPPORTED = frozenset({"ssd", "nvme"})


def scope_key(scope: AnalyserScope) -> str:
    return "runs:" + ",".join(str(r) for r in sorted(scope.scan_run_ids))


def _auto_enable_classes(settings: dict) -> frozenset[str]:
    """The opt-in storage classes that may auto-enable sampling, intersected with the supported set.

    Read with ``.get`` so an absent key (the default) leaves auto-enable off. ``enabled`` stays the
    explicit on/off switch; this only turns sampling on for a solid-state class the operator named.
    """
    configured = settings.get("auto_enable_storage_classes") or []
    if isinstance(configured, str):
        configured = [configured]
    try:
        names = {str(name).strip().lower() for name in configured}
    except TypeError:
        return frozenset()
    return frozenset(names & _AUTO_ENABLE_SUPPORTED)


def _plain(scope: AnalyserScope) -> bool:
    """Only a bare snapshot scope: filters change what counts as a cohort peer."""
    return scope.scan_run_ids != frozenset() and scope == AnalyserScope(scan_run_ids=scope.scan_run_ids)


def _scheme(prefix: int, tail: bool) -> str:
    return f"prefix{prefix}" + (f"+tail{prefix}" if tail else "")


def _version(stat_result) -> tuple[int, int, int, int]:
    """The trustworthy file-version key: ``(mtime_ns, ctime_ns, device, inode)``.

    ctime and inode are what an in-place rewrite or an atomic replace change even when the
    attacker (or a backup tool) copies the old mtime back, so a stale sample cannot be reused for
    a file whose bytes changed under a spoofed modification time.
    """
    return (stat_result.st_mtime_ns, stat_result.st_ctime_ns, stat_result.st_dev, stat_result.st_ino)


def read_sample(path: Path, expected_size: int, prefix: int, tail: bool, algorithm: str):
    """``(digest, sampled_bytes, version)``. Raises ``OSError``/``ValueError`` if unreadable or unstable.

    ``version`` is :func:`_version` of the opened file. Identity (device, inode), size, mtime and
    ctime are checked across open, read and close, and the path must still name the file that was read.
    """
    with _open_for_hash(path, sequential=False) as handle:
        before = os.fstat(handle.fileno())
        if before.st_size != expected_size:
            raise ValueError("size differs from the inventory")
        hasher = new_hasher(algorithm)
        head = handle.read(prefix)
        hasher.update(head)
        read = len(head)
        if tail and expected_size > prefix:
            start = max(prefix, expected_size - prefix)  # never re-read the prefix
            handle.seek(start)
            segment = handle.read(expected_size - start)
            hasher.update(segment)
            read += len(segment)
        after = os.fstat(handle.fileno())
        named = os.stat(path)
    if (
        (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino, before.st_dev)
        != (after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_ino, after.st_dev)
        or (named.st_ino, named.st_dev) != (before.st_ino, before.st_dev)
    ):
        raise ValueError("file changed while sampled")
    return hasher.hexdigest(), read, _version(before)


def _unit_key(entry: Mapping[str, Any]):
    nlink, device, inode = entry["nlink"], entry["device_id"], entry["inode_or_file_id"]
    if nlink and int(nlink) > 1 and device is not None and inode is not None:
        return ("inode", int(device), int(inode))
    return ("entry", int(entry["id"]))


def _empty(reason: str | None = None) -> dict[str, Any]:
    return {
        "enabled": reason is None,
        "skipped_reason": reason,
        "cohorts": 0,
        "cohorts_sampled": 0,
        "cohorts_bypassed": 0,
        "cohorts_unresolved": 0,
        "files_sampled": 0,
        "samples_reused": 0,
        "sampled_bytes": 0,
        "files_eliminated": 0,
        "bytes_not_read": 0,
        "errors": 0,
    }


def eliminate_by_sample(
    database: Database, config: AppConfig, scope: AnalyserScope, job_id: int | None = None
) -> dict[str, Any]:
    """Plan and record eliminations for ``scope``; returns statistics. Writes only derived tables."""
    settings = config.section("hashing")["sample_elimination"]
    auto_classes = _auto_enable_classes(settings)
    # Fast exit when sampling is neither forced on nor eligible for auto-enable: unchanged behaviour,
    # no source lookup, no scheduler.
    if not settings["enabled"] and not auto_classes:
        return _empty("disabled")
    if not _plain(scope):
        return _empty("scope has filters or no snapshot")
    algorithm = workspace_hash_algorithm(database, config.section("hashing")["algorithm"])
    prefix = int(settings["prefix_bytes"])
    key = scope_key(scope)
    where, params = scope.entry_query()
    workers = 1
    tail = bool(settings["sample_tail"])
    storage_class: str | None = None
    if scope.single_run_id is not None:
        row = database.fetch_one(
            "SELECT source_root,source_root_fingerprint FROM scan_runs WHERE id=?", (scope.single_run_id,)
        )
        if row:
            profile = performance_profile(
                config, Path(row["source_root"]), database.observed_hash_throughput(row["source_root_fingerprint"])
            )
            storage_class = str(profile["profile_name"])
            workers = max(1, int(profile["full_hash_workers"]))
            if storage_class == "hdd":
                tail = False  # extra seeks are only worth it on media that has been measured to like them
    # Auto-enable is honoured only for a supported solid-state class; everything else stays off until
    # explicitly enabled. An unresolved class (no single-run scope) can never auto-enable.
    if not settings["enabled"] and storage_class not in auto_classes:
        return _empty("disabled")
    scheduler = get_io_scheduler(config)
    stats = _empty()
    scheme = _scheme(prefix, tail)
    conn = database.connect()
    conn.execute("DELETE FROM sample_eliminated WHERE scope_key=?", (key,))
    conn.commit()

    sizes = database.fetch_all(
        f"""SELECT e.size_bytes size FROM filesystem_entries e WHERE {where} AND e.size_bytes>=?
            GROUP BY e.size_bytes HAVING COUNT(*)>1 ORDER BY e.size_bytes DESC""",
        (*params, int(settings["minimum_file_bytes"])),
    )
    stats["cohorts"] = len(sizes)
    for size_row in sizes:
        if job_id:
            check_cancelled(database, job_id)
        _plan_cohort(
            database, where, params, int(size_row["size"]), scheme, algorithm, prefix, tail,
            workers, key, settings, stats, scheduler, storage_class,
        )
    return stats


def _plan_cohort(
    database, where, params, size, scheme, algorithm, prefix, tail, workers, key, settings, stats,
    scheduler, storage_class,
) -> None:
    members = database.fetch_all(
        f"""SELECT e.id,e.absolute_path,e.device_id,e.inode_or_file_id,e.nlink FROM filesystem_entries e
            WHERE {where} AND e.size_bytes=? ORDER BY e.id""",
        (*params, size),
    )
    if len(members) > int(settings["maximum_cohort_files"]):
        stats["cohorts_bypassed"] += 1
        return
    units: dict[tuple, list[Mapping[str, Any]]] = {}
    for member in members:
        units.setdefault(_unit_key(member), []).append(member)
    if len(units) < 2:
        return  # one physical file: nothing to compare against
    stored = {
        int(r["entry_id"]): r
        for r in database.fetch_all(
            """SELECT entry_id,digest,size_bytes,mtime_ns,ctime_ns,device_id,inode_or_file_id
               FROM file_samples
               WHERE scheme=? AND algorithm=? AND entry_id IN (SELECT value FROM json_each(?))""",
            (scheme, algorithm, json.dumps([int(m["id"]) for m in members])),
        )
    }

    digests: dict[tuple, str] = {}
    pending: list[tuple[tuple, Mapping[str, Any]]] = []
    for ukey, names in units.items():
        representative = names[0]
        reused = None
        for name in names:
            record = stored.get(int(name["id"]))
            if record is not None:
                try:
                    live = os.stat(name["absolute_path"])
                except OSError:
                    break
                # The whole version key must match, not only size and mtime: an atomic replace
                # (new inode) or an in-place rewrite (new ctime) invalidates the cached sample even
                # when the modification time was copied back, so a changed file is resampled, never
                # eliminated on a stale digest.
                if live.st_size == size and _version(live) == (
                    record["mtime_ns"],
                    record["ctime_ns"],
                    record["device_id"],
                    record["inode_or_file_id"],
                ):
                    reused = record["digest"]
                break
        if reused is not None:
            digests[ukey] = reused
            stats["samples_reused"] += 1
        else:
            pending.append((ukey, representative))

    # A sample reads a header (and optionally a tail): bound its device as the full-hash stage does,
    # so a sampling pass and a hashing pass on the same drive share one reader budget.
    sample_bytes = prefix * (2 if tail else 1)

    def sample(item):
        ukey, entry = item
        reservation = scheduler.reserve(
            device_key_for_entry(entry, entry["absolute_path"]),
            sample_bytes,
            storage_class=storage_class,
            max_readers=workers,
        )
        try:
            with reservation:
                result = read_sample(Path(entry["absolute_path"]), size, prefix, tail, algorithm)
            return ukey, result, None
        except (OSError, ValueError) as exc:
            return ukey, None, str(exc)

    def run(batch) -> None:
        rows: list[tuple] = []
        for ukey, result, error in bounded_map(sample, batch, workers, max(1, workers) * 4):
            if result is None:
                stats["errors"] += 1
                continue
            digest, read, version = result
            mtime_ns, ctime_ns, device, inode = version
            digests[ukey] = digest
            stats["files_sampled"] += 1
            stats["sampled_bytes"] += read
            counters.count("sampled_bytes", read)
            # Every name of a unit shares one inode, so they all carry the representative's version.
            rows += [
                (int(n["id"]), scheme, algorithm, size, mtime_ns, ctime_ns, device, inode, digest, read)
                for n in units[ukey]
            ]
        if rows:
            database.connect().executemany(
                "INSERT OR REPLACE INTO file_samples(entry_id,scheme,algorithm,size_bytes,mtime_ns,"
                "ctime_ns,device_id,inode_or_file_id,digest,sampled_bytes) VALUES(?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            database.connect().commit()

    pilot_size = int(settings["pilot_files"])
    if len(pending) > pilot_size:
        run(pending[:pilot_size])
        known = [digests[u] for u, _ in pending[:pilot_size] if u in digests]
        unique = sum(1 for d in known if known.count(d) == 1)
        # The pilot only decides whether sampling is worth continuing; it never eliminates anything.
        if known and unique / len(known) < float(settings["pilot_minimum_elimination"]):
            stats["cohorts_bypassed"] += 1
            return
        run(pending[pilot_size:])
    elif pending:
        run(pending)

    if len(digests) != len(units):
        stats["cohorts_unresolved"] += 1  # an unread peer could match anything: eliminate nothing
        return
    stats["cohorts_sampled"] += 1
    counts: dict[str, int] = {}
    for digest in digests.values():
        counts[digest] = counts.get(digest, 0) + 1
    eliminated = [
        (key, int(names[0]["id"]))
        for ukey, names in units.items()
        if len(names) == 1 and counts[digests[ukey]] == 1
    ]
    if eliminated:
        database.connect().executemany(
            "INSERT OR IGNORE INTO sample_eliminated(scope_key,entry_id) VALUES(?,?)", eliminated
        )
        database.connect().commit()
        stats["files_eliminated"] += len(eliminated)
        stats["bytes_not_read"] += len(eliminated) * size


def clear_eliminations(database: Database, scope: AnalyserScope) -> None:
    database.connect().execute("DELETE FROM sample_eliminated WHERE scope_key=?", (scope_key(scope),))
    database.connect().commit()
