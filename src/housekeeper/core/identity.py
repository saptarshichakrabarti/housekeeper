"""Parallel content-identity: hash candidates once; link and sign on the caller thread.

One sequential read yields full and quick digests. Workers hash across ``full_hash_workers``;
DB writes stay on the caller thread. ``record_errors`` controls whether failed reads get ERROR
signature rows. Streams candidates (bounded queue). Hard-link reuse when ``nlink > 1`` and
inode-mates are adjacent — best-effort, not required for correctness.
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ..config import AppConfig, performance_profile
from ..database import Database, _keyset_pages
from ..hashing import (
    IDENTITY_MANY_MAX_ITEMS,
    IDENTITY_MANY_MAX_PAYLOAD_BYTES,
    compute_identity,
    compute_identity_many,
    native_identity_many_available,
    workspace_hash_algorithm,
)
from ..jobs import JobCancelled, JobPaused, check_cancelled, update_job
from .identity_writer import IdentityBatch
from .io_scheduler import device_key_for_entry, get_io_scheduler
from .worker_pool import bounded_map

#: Identity writes per transaction. Bounded so an interrupted run loses at most this much work.
IDENTITY_BATCH_SIZE = 500

#: Hard-link names that share one hash read. A longer inode run starts a new representative, so a
#: forest of millions of links to one inode costs one extra read per this many names, not a list of
#: every name in memory.
FOLLOWER_RUN_CAP = 4_096

#: Followers of failed representatives are retried in chunks of this size, never as one giant list.
ORPHAN_RETRY_CHUNK = 1_000

#: ``HOUSEKEEPER_IDENTITY_WRITER=reference`` selects the per-path writer (diagnostics and parity).
IDENTITY_WRITER_ENV = "HOUSEKEEPER_IDENTITY_WRITER"

#: Files at or below this size are batched into one native ``identity_many`` request.
SMALL_FILE_BYTES = 1 << 20

#: Below this the elapsed time is dominated by pool startup rather than by the storage, so the
#: quotient says nothing about the drive and is not recorded as a throughput observation.
THROUGHPUT_SAMPLE_MINIMUM_BYTES = 32 * 1024 * 1024


def _field(row: Mapping[str, Any], key: str) -> Any:
    """Read ``key`` from a dict or a ``sqlite3.Row``, returning ``None`` when it is absent.

    Callers stream rows of different shapes (some select ``scan_run_id``, some do not); a tolerant
    accessor lets the one service consume all of them without each caller normalising first.
    """
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def record_identity_throughput(
    database: Database, hashed_bytes: int, seconds: float, scan_run_id: int | None = None
) -> None:
    """Only a measured single-source stage can inform a drive's next worker count."""
    if scan_run_id is None or hashed_bytes < THROUGHPUT_SAMPLE_MINIMUM_BYTES or seconds <= 0:
        return
    row = database.fetch_one(
        "SELECT source_fingerprint FROM source_roots WHERE latest_complete_scan_run_id=?",
        (scan_run_id,),
    )
    if row:
        database.record_hash_throughput(str(row["source_fingerprint"]), hashed_bytes / seconds)


# The identity-candidate ordering: inode-mates adjacent (for hard-link reuse), tail-broken on id.
# COALESCE so NULL device/inode sort deterministically and the keyset row-value comparison is
# well-defined — st_dev/st_ino are never negative, so -1 is a safe sentinel below every real value.
_IDENTITY_KEY_EXPRS = ("COALESCE(e.device_id,-1)", "COALESCE(e.inode_or_file_id,-1)", "e.id")


def _identity_boundary(row: Mapping[str, Any]) -> tuple[int, int, int]:
    device = _field(row, "device_id")
    inode = _field(row, "inode_or_file_id")
    return (
        device if device is not None else -1,
        inode if inode is not None else -1,
        int(row["id"]),
    )


_WORK_PAGE = """SELECT e.id,e.scan_run_id,e.absolute_path,e.suffix,e.size_bytes,
                       e.device_id,e.inode_or_file_id,e.nlink,
                       w.device AS work_device,w.inode AS work_inode
                FROM temp.identity_work w CROSS JOIN filesystem_entries e ON e.id=w.entry
                WHERE 1 {keyset}"""


def stream_identity_candidates(
    database: Database,
    sql: str,
    params: tuple,
    batch_size: int = 5_000,
    *,
    job_id: int | None = None,
    phase: str = "identity",
):
    """Plan once per stage, then seek through only the remaining keys.

    The dedicated connection opens the inventory with mode=ro. Its private scratch
    table can spill to disk, disappears on close and holds no WAL snapshot across
    pages. A restart regenerates it from committed links, so there is no second
    durable progress cursor to keep in sync with the writer.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    with database.read_connection() as conn:
        # query_only also disallows TEMP writes. The main database stays read-only
        # at the SQLite file level, and this connection is never returned to the pool.
        conn.execute("PRAGMA query_only=OFF")
        conn.execute("PRAGMA temp_store=FILE")
        conn.execute("""CREATE TEMP TABLE identity_work(
                        device INTEGER, inode INTEGER, entry INTEGER,
                        PRIMARY KEY(device,inode,entry)) WITHOUT ROWID""")
        total = conn.execute(
            f"""INSERT INTO identity_work SELECT COALESCE(device_id,-1),
                COALESCE(inode_or_file_id,-1),id FROM ({sql})""",
            params,
        ).rowcount
        conn.commit()
        if job_id:
            update_job(database, job_id, total_estimate=total, current_item=phase)
            database.connect().commit()
            check_cancelled(database, job_id)
        if total:
            yield from _keyset_pages(
                conn.execute,
                _WORK_PAGE,
                (),
                ("w.device", "w.inode", "w.entry"),
                lambda row: (row["work_device"], row["work_inode"], row["id"]),
                batch_size,
            )


def _live_identity(entry: Mapping[str, Any]) -> tuple[int, int] | None:
    """The file's current ``(device, inode)`` by a live ``stat``, or ``None`` if it cannot be read.

    Used to confirm a hard-link alias still shares its representative's physical file before the
    representative's digest is shared with it — a stat, never a read.
    """
    try:
        info = os.stat(str(entry["absolute_path"]))
    except OSError:
        return None
    return (info.st_dev, info.st_ino)


def _inode_key(entry: Mapping[str, Any]) -> tuple[int, int] | None:
    """The ``(device, inode)`` identity of a file with more than one hard link, or ``None``.

    ``None`` for anything that is not provably a hard link to shared storage — a single-link file, or
    one whose device/inode the scan could not read — so those always hash on their own.
    """
    nlink = _field(entry, "nlink")
    device = _field(entry, "device_id")
    inode = _field(entry, "inode_or_file_id")
    if not nlink or int(nlink) <= 1 or device is None or inode is None:
        return None
    return (int(device), int(inode))


def _grouped(
    candidates: Iterable[Mapping[str, Any]], hardlink_reuse: bool
) -> Iterator[tuple[Mapping[str, Any], list[Mapping[str, Any]]]]:
    """Stream ``(representative, followers)`` units, holding at most one inode run in memory.

    Inode-mates that are adjacent in ``candidates`` share the representative's hash; every other
    entry is its own unit with no followers. Because a run is emitted only when the next
    non-matching entry arrives, the followers of a representative are always complete before that
    unit is yielded — which is what makes the reuse safe under the out-of-order worker pool.
    """
    run_key: tuple[int, int] | None = None
    representative: Mapping[str, Any] | None = None
    followers: list[Mapping[str, Any]] = []
    for entry in candidates:
        key = _inode_key(entry) if hardlink_reuse else None
        if (
            key is not None
            and key == run_key
            and representative is not None
            and len(followers) < FOLLOWER_RUN_CAP
        ):
            followers.append(entry)
            continue
        if representative is not None:
            yield representative, followers
        representative, run_key, followers = entry, key, []
    if representative is not None:
        yield representative, followers


def _batch_device_key(entry: Mapping[str, Any]) -> Any:
    """A cheap device discriminator for batching, from the recorded ``device_id`` alone.

    Every unit of a native batch shares one reservation keyed on the first entry's device, so a batch
    must not span devices. The scan's recorded ``device_id`` answers this without a per-path
    ``os.stat`` — only entries whose device the scan never captured (``None``) fall into a shared
    bucket, matching the ``device_key_for_entry`` fallback that the reservation itself uses.
    """
    device = _field(entry, "device_id")
    if device is None:
        return None
    try:
        return int(device)
    except (TypeError, ValueError):
        return None


def _batches(
    units: Iterable[tuple[Mapping[str, Any], list[Mapping[str, Any]]]],
    max_items: int = IDENTITY_MANY_MAX_ITEMS,
    max_payload: int = IDENTITY_MANY_MAX_PAYLOAD_BYTES,
) -> Iterator[list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]]]:
    """Group consecutive small-file units into request-sized batches; a large file is its own batch.

    A batch never spans devices: the whole batch is reserved under one device gate (see
    ``hash_batch``), so a device change — even within an otherwise contiguous small-file run — closes
    the current batch and opens a new one. The split uses the recorded ``device_id`` only, so it costs
    no extra ``stat`` per path.
    """
    batch: list = []
    payload = 0
    batch_device: Any = None
    for unit in units:
        entry = unit[0]
        size = _field(entry, "size_bytes")
        if size is None or int(size) > SMALL_FILE_BYTES:
            if batch:
                yield batch
                batch, payload = [], 0
            yield [unit]
            continue
        cost = len(str(entry["absolute_path"])) + 64
        device = _batch_device_key(entry)
        if batch and (
            len(batch) >= max_items
            or payload + cost > max_payload
            or device != batch_device
        ):
            yield batch
            batch, payload = [], 0
        if not batch:
            batch_device = device
        batch.append(unit)
        payload += cost
    if batch:
        yield batch


def ensure_content_identity(
    database: Database,
    config: AppConfig,
    candidates: Iterable[Mapping[str, Any]],
    job_id: int | None = None,
    *,
    workers: int | None = None,
    scan_run_id: int | None = None,
    record_errors: bool = False,
    record_throughput: bool = True,
    hardlink_reuse: bool | None = None,
    drop_cache: Callable[[Mapping[str, Any]], bool] | None = None,
    progress_phase: str = "hashing",
    writer: str | None = None,
) -> dict[str, int]:
    """Hash every candidate once, link and sign it, and return ``{hashed, errors, bytes, reused}``.

    ``candidates`` yields mappings with at least ``id`` and ``absolute_path``; ``scan_run_id``,
    ``device_id``, ``inode_or_file_id`` and ``nlink`` are used when present. Every database write
    happens on the caller thread. Results are staged and published in set-based batches
    (:class:`~.identity_writer.IdentityBatch`: 1,000 paths, 4 MiB or 250 ms), so an interruption
    loses at most one batch. ``writer="reference"`` (or ``HOUSEKEEPER_IDENTITY_WRITER=reference``)
    selects the original per-path writer, committed every :data:`IDENTITY_BATCH_SIZE` files. To benefit from hard-link reuse the caller must order the
    stream so inode-mates are adjacent (``ORDER BY device_id, inode_or_file_id``).
    """
    hashing = config.section("hashing")
    algorithm = workspace_hash_algorithm(database, hashing["algorithm"])
    source = None
    measured = None
    if scan_run_id is not None:
        row = database.fetch_one(
            "SELECT source_root,source_root_fingerprint FROM scan_runs WHERE id=?",
            (scan_run_id,),
        )
        if row:
            source = Path(row["source_root"])
            measured = database.observed_hash_throughput(row["source_root_fingerprint"])
    # The profile gives both the worker count and the storage class the device scheduler keys its
    # per-device read budget on. It is resolved even when ``workers`` was supplied (an orphan retry),
    # so the retry reserves against the same drive's gate as the run it recovers.
    profile = performance_profile(config, source, measured)
    if workers is None:
        workers = int(profile["full_hash_workers"])
    storage_class = str(profile["profile_name"])
    # One per-device reader budget for the whole process, so this stage, a later stage, and any
    # other source root on the same drive share it rather than each reading at full width.
    scheduler = get_io_scheduler(config)
    # Bound the native core's per-file BLAKE3 threads so file-level workers and intra-file threads
    # together stay near the core count; core processes are spawned by the workers below.
    from ..hashing import bound_native_parallelism

    bound_native_parallelism(workers)
    queue_size = min(
        1_000, max(1, int(config.section("performance")["database_writer_queue_size"]))
    )
    if hardlink_reuse is None:
        hardlink_reuse = bool(hashing.get("hardlink_identity_reuse", True))

    def _reserve(entry: Mapping[str, Any], nbytes: int):
        """Admit a read of ``nbytes`` on this file's device before it opens; released on exit."""
        return scheduler.reserve(
            device_key_for_entry(entry, _field(entry, "absolute_path")),
            nbytes,
            storage_class=storage_class,
            max_readers=workers,
        )

    def hash_unit(unit: tuple[Mapping[str, Any], list[Mapping[str, Any]]]):
        entry, followers = unit
        try:
            with _reserve(entry, int(_field(entry, "size_bytes") or 0)):
                full, quick = compute_identity(
                    Path(str(entry["absolute_path"])),
                    algorithm,
                    hashing["full_hash_block_bytes"],
                    hashing["quick_hash_chunk_bytes"],
                    hashing["quick_hash_middle_samples"],
                    drop_cache=bool(drop_cache(entry)) if drop_cache is not None else False,
                )
            return entry, followers, quick, full
        except OSError:
            return entry, followers, None, None

    def hash_batch(batch):
        """Hash one batch: a single native request for many small files, else one file at a time."""
        if len(batch) == 1:
            return [hash_unit(batch[0])]
        # The whole batch is one native read on one device: reserve its combined bytes under a single
        # reader slot (all items share a device — the stream is ordered by device, inode).
        batch_bytes = sum(int(_field(unit[0], "size_bytes") or 0) for unit in batch)
        reservation = scheduler.reserve(
            device_key_for_entry(batch[0][0], _field(batch[0][0], "absolute_path")),
            batch_bytes,
            storage_class=storage_class,
            max_readers=workers,
        )
        with reservation:
            outcomes = compute_identity_many(
                [Path(str(unit[0]["absolute_path"])) for unit in batch],
                algorithm,
                hashing["full_hash_block_bytes"],
                hashing["quick_hash_chunk_bytes"],
                hashing["quick_hash_middle_samples"],
            )
        return [
            (entry, followers, None, None) if outcome is None else (entry, followers, outcome[1], outcome[0])
            for (entry, followers), outcome in zip(batch, outcomes, strict=True)
        ]

    # Batching only pays when the native core negotiated ``identity_many``; otherwise every unit
    # stays its own task, so Python-only runs keep per-file parallelism.
    batching = drop_cache is None and native_identity_many_available()
    counts = {"hashed": 0, "errors": 0, "bytes": 0, "reused": 0}
    # Followers whose hard-link representative failed to hash. They cannot inherit a digest that was
    # never computed, so re-attempt each on its own path rather than dropping it — a per-path
    # permission or transient error on the representative need not doom its inode-mates, and even a
    # genuinely unreadable inode must leave every follower with an error signature, not silence.
    # Retried in bounded chunks (ORPHAN_RETRY_CHUNK) so a failed giant inode run never builds a list.
    orphaned_followers: list[Mapping[str, Any]] = []
    started = time.perf_counter()
    use_batch = (writer or os.environ.get(IDENTITY_WRITER_ENV) or "batch") != "reference"
    batch = IdentityBatch(database, algorithm) if use_batch else None

    def quick_digest(quick) -> str | None:
        return quick.digest if quick and quick.stable else None

    def write_signature(entry_id: int, quick, hashed, status: str, error: str | None) -> None:
        database.connect().execute(
            "INSERT OR REPLACE INTO file_signatures(entry_id,quick_hash,full_hash,hash_algorithm,"
            "hash_status,hash_error,full_hash_computed_at) VALUES(?,?,?,?,?,?,CURRENT_TIMESTAMP)",
            (
                entry_id,
                quick_digest(quick),
                hashed.digest if hashed and hashed.stable else None,
                algorithm,
                status,
                error,
            ),
        )

    def link_success(entry: Mapping[str, Any], quick, hashed) -> None:
        """Record one verified path: staged for a set-based flush, or the per-path reference."""
        if batch is not None:
            batch.add_success(
                int(entry["id"]),
                _field(entry, "scan_run_id"),
                int(hashed.size),
                hashed.digest,
                quick_digest(quick),
            )
            return
        content_id = database.get_or_create_content_object(
            algorithm, hashed.digest, hashed.size, _field(entry, "scan_run_id")
        )
        database.link_entry_content(int(entry["id"]), content_id, "")
        write_signature(int(entry["id"]), quick, hashed, "OK", None)

    def record_error(entry: Mapping[str, Any], quick, hashed, error: str) -> None:
        if batch is not None:
            batch.add_error(int(entry["id"]), quick_digest(quick), error)
        else:
            write_signature(int(entry["id"]), quick, hashed, "ERROR", error)

    last_item = ""

    def publish_progress() -> None:
        """Commit the pending batch, then report: progress is only ever shown for durable work."""
        if batch is not None:
            batch.flush()
        else:
            database.connect().commit()
        if job_id:
            update_job(
                database,
                job_id,
                processed_count=counts["hashed"] + counts["reused"],
                current_item=f"{progress_phase} · {last_item}",
            )

    def drain_orphans() -> None:
        """Re-hash stranded followers standalone; their totals fold into this run's counters."""
        chunk = list(orphaned_followers)
        orphaned_followers.clear()
        if batch is not None:
            batch.flush()  # keep commit order: the representative outcomes first
        recovered = ensure_content_identity(
            database,
            config,
            chunk,
            job_id,
            workers=workers,
            record_errors=record_errors,
            record_throughput=False,
            hardlink_reuse=False,
            drop_cache=drop_cache,
            progress_phase=progress_phase,
            writer=writer,
        )
        for key in counts:
            counts[key] += recovered[key]

    try:
        grouped = _grouped(candidates, hardlink_reuse)
        stream: Iterable[Any]
        if batching:
            stream = (
                result
                for results in bounded_map(
                    hash_batch,
                    _batches(grouped),
                    workers,
                    max(2, queue_size // IDENTITY_MANY_MAX_ITEMS),
                )
                for result in results
            )
        else:
            stream = bounded_map(hash_unit, grouped, workers, queue_size)
        for entry, followers, quick, hashed in stream:
            if job_id:
                check_cancelled(database, job_id)
            try:
                if hashed is None or not hashed.stable or not hashed.digest:
                    counts["errors"] += 1
                    if record_errors:
                        record_error(
                            entry, quick, hashed, hashed.error if hashed is not None else "unreadable"
                        )
                    # The representative failed, so its inode-mates have no digest to inherit; re-hash
                    # them individually rather than let them fall out of the run unsigned.
                    orphaned_followers.extend(followers)
                    if len(orphaned_followers) >= ORPHAN_RETRY_CHUNK:
                        drain_orphans()
                    continue
                link_success(entry, quick, hashed)
                counts["hashed"] += 1
                counts["bytes"] += int(hashed.size or 0)
                # A follower never read its own bytes; it may share the representative's digest only
                # if it still shares the representative's *live* physical identity. Revalidate each
                # against the representative's inode as it is right now — an alias that was replaced
                # or rewritten since the scan (a different inode, or an unreadable path) must not
                # inherit a digest it no longer has. Changed aliases are re-hashed independently via
                # the orphan path, so they get fresh evidence or an error, never stale evidence.
                if followers:
                    # Only a representative with inode-mates needs its live identity: a lone file
                    # read its own bytes and shares nothing, so it is never stat'd here.
                    representative_identity = _live_identity(entry)
                    for follower in followers:
                        if (
                            representative_identity is not None
                            and _live_identity(follower) == representative_identity
                        ):
                            link_success(follower, quick, hashed)
                            counts["reused"] += 1
                        else:
                            orphaned_followers.append(follower)
                    if len(orphaned_followers) >= ORPHAN_RETRY_CHUNK:
                        drain_orphans()
                last_item = str(entry["absolute_path"])
                if batch is not None:
                    if batch.due():
                        publish_progress()
                elif counts["hashed"] % IDENTITY_BATCH_SIZE == 0:
                    publish_progress()
            except OSError:
                counts["errors"] += 1
    except (JobCancelled, JobPaused):
        # A safe stop: finish what is already verified so a restart regenerates work from
        # committed links instead of redoing it. A failed flush must not mask the stop.
        if batch is not None:
            with contextlib.suppress(Exception):  # rolled back; the stop request must propagate
                batch.flush()
        raise
    if record_throughput:
        record_identity_throughput(database, counts["bytes"], time.perf_counter() - started, scan_run_id)
    if batch is not None:
        batch.flush()
    database.connect().commit()
    if orphaned_followers:
        # hardlink_reuse=False in the retry, so each is hashed standalone with no second orphaning
        # tier; throughput was recorded above.
        drain_orphans()
    return counts
