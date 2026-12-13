"""Locality-sensitive hashing over MinHash signatures for candidate generation.

Candidate pairs are available two ways with identical membership:

``candidate_pairs`` materializes the whole set at once — convenient for small inputs and the
historical API. ``iter_candidate_pairs`` streams the same pairs in sorted, de-duplicated order
with a bounded memory footprint, spilling overflow to a temporary directory (external merge sort)
that is always removed, even when the consumer stops early or an exception unwinds the generator.
The production document-similarity path uses the streaming form so a corpus whose LSH buckets
imply tens of millions of candidate pairs never has to hold them all in memory at once.
"""

from __future__ import annotations

import hashlib
import heapq
import os
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Generator, Iterable, Iterator
from contextlib import ExitStack

# Soft cap on candidate pairs buffered in memory before a run is spilled to disk. A pair is two
# Python ints in a tuple (~100 bytes with object overhead), so this bounds the buffer near ~50 MB
# regardless of how many pairs the buckets ultimately produce. It is a ceiling, not a target:
# inputs below it never touch the disk.
DEFAULT_BUFFER_PAIRS = 500_000

# Largest LSH bucket that is allowed to emit pairs. A bucket of near-identical signatures is a hub
# that would emit O(n^2) mostly-spurious pairs; skipping oversized buckets keeps candidate
# generation honest and cheap. Shared by both the set and streaming producers so they agree.
_MAX_BUCKET_MEMBERS = 512

# Maximum number of run files merged at once (and thus open file descriptors held by the merge).
# With thousands of spills, merging every run in a single pass would open thousands of files and
# exhaust the process descriptor limit; instead runs are merged in bounded-fan-in passes until few
# enough remain for a final lazy merge. ~32 keeps the open-descriptor cost tiny while needing only
# log_32(runs) passes (e.g. 3 passes for ~32k runs).
_MERGE_FAN_IN = 32


def choose_bands(num_perm: int, threshold: float) -> tuple[int, int]:
    """Pick (bands, rows) minimizing the LSH error at the target Jaccard threshold."""
    best = (num_perm, 1)
    best_error = 1.0
    for rows in range(1, num_perm + 1):
        if num_perm % rows:
            continue
        bands = num_perm // rows
        # Probability two items with similarity == threshold become a candidate.
        probability = 1 - (1 - threshold**rows) ** bands
        error = abs(probability - 0.5)
        if error < best_error:
            best_error = error
            best = (bands, rows)
    return best


def _band_key(band: list[int]) -> str:
    return hashlib.blake2b(
        ",".join(str(v) for v in band).encode(), digest_size=12
    ).hexdigest()


def _iter_bucket_pairs(
    signatures: dict[int, list[int]], num_perm: int, threshold: float
) -> Iterator[tuple[int, int]]:
    """Yield every ``(a, b)`` with ``a < b`` that collides in at least one LSH band.

    The single source of truth for which pairs are candidates. Pairs may repeat (a pair can collide
    in several bands) and arrive in no particular order; both ``candidate_pairs`` and
    ``iter_candidate_pairs`` build on this, so they can never disagree about membership. Oversized
    buckets are dropped here, so the spurious-pair guard applies uniformly.
    """
    if not signatures:
        return
    bands, rows = choose_bands(num_perm, threshold)
    buckets: dict[tuple[int, str], list[int]] = defaultdict(list)
    for object_id, signature in signatures.items():
        for band_index in range(bands):
            band = signature[band_index * rows : (band_index + 1) * rows]
            buckets[(band_index, _band_key(band))].append(object_id)
    for members in buckets.values():
        unique = sorted(set(members))
        if not 2 <= len(unique) <= _MAX_BUCKET_MEMBERS:
            continue
        for i, a in enumerate(unique):
            for b in unique[i + 1 :]:
                yield (a, b)


def candidate_pairs(
    signatures: dict[int, list[int]], num_perm: int, threshold: float
) -> set[tuple[int, int]]:
    """Return candidate id pairs whose signatures collide in at least one band.

    Materializes every pair in memory. Preserved for callers that want the whole set at once;
    ``iter_candidate_pairs`` is the memory-bounded form with identical membership.
    """
    return set(_iter_bucket_pairs(signatures, num_perm, threshold))


def _spill_run(pairs: list[tuple[int, int]], directory: str, index: int) -> str:
    """Sort, de-duplicate, and write ``pairs`` to a run file; return its path.

    The file is written in ascending pair order so the merge step can treat it as a sorted stream.
    De-duplicating within the run shrinks the file and the later merge work.
    """
    pairs.sort()
    path = os.path.join(directory, f"run-{index:06d}")
    previous: tuple[int, int] | None = None
    with open(path, "w", encoding="ascii") as handle:
        for pair in pairs:
            if pair != previous:
                handle.write(f"{pair[0]} {pair[1]}\n")
                previous = pair
    return path


def _read_run(handle: Iterable[str]) -> Iterator[tuple[int, int]]:
    """Parse a run file (already in ascending order) back into integer pairs."""
    for line in handle:
        first, second = line.split()
        yield (int(first), int(second))


def iter_candidate_pairs(
    signatures: dict[int, list[int]],
    num_perm: int,
    threshold: float,
    *,
    buffer_pairs: int = DEFAULT_BUFFER_PAIRS,
    scratch_dir: str | os.PathLike[str] | None = None,
    stats: dict[str, int] | None = None,
) -> Generator[tuple[int, int], None, None]:
    """Stream candidate pairs in ascending, de-duplicated order with bounded memory.

    Equivalent in membership to ``sorted(candidate_pairs(...))`` but without ever holding the full
    pair set: candidates accumulate in a buffer of at most ``buffer_pairs`` entries; when it fills,
    the buffer is sorted and spilled to a run file under a private temporary directory, then the
    runs are merged lazily (external merge sort). To keep descriptor use bounded no matter how many
    runs were spilled, runs are merged in passes of at most ``_MERGE_FAN_IN`` files before a final
    lazy merge, so at most ~32 run files are ever open at once. An input small enough to fit the
    buffer never writes to disk. The temporary directory is removed in a ``finally`` block, cleaned up
    whether the stream is exhausted, abandoned mid-iteration (``GeneratorExit`` via ``close()``),
    or interrupted by an exception propagating through the consumer.

    ``scratch_dir`` chooses where run files are staged (default: the system temp location); pass the
    inventory's directory to keep spill traffic on the data volume. ``stats``, when given, is
    populated with ``spills``, ``runs``, ``buffered_peak`` and ``emitted`` for observability and
    tests; it is cleared on entry.
    """
    if stats is not None:
        stats.clear()
        stats.update({"spills": 0, "runs": 0, "buffered_peak": 0, "emitted": 0})
    if buffer_pairs < 1:
        raise ValueError("buffer_pairs must be at least 1")

    buffer: list[tuple[int, int]] = []
    run_paths: list[str] = []
    directory: str | None = None
    try:
        for pair in _iter_bucket_pairs(signatures, num_perm, threshold):
            buffer.append(pair)
            if stats is not None and len(buffer) > stats["buffered_peak"]:
                stats["buffered_peak"] = len(buffer)
            if len(buffer) >= buffer_pairs:
                if directory is None:
                    directory = tempfile.mkdtemp(prefix="hk-minhash-", dir=scratch_dir)
                run_paths.append(_spill_run(buffer, directory, len(run_paths)))
                buffer.clear()
                if stats is not None:
                    stats["spills"] += 1

        if not run_paths:
            # Everything fit in memory: no disk, no merge — sort and de-duplicate in place.
            buffer.sort()
            previous: tuple[int, int] | None = None
            for pair in buffer:
                if pair != previous:
                    previous = pair
                    if stats is not None:
                        stats["emitted"] += 1
                    yield pair
            return

        if stats is not None:
            stats["runs"] = len(run_paths)
        assert directory is not None
        buffer.sort()
        # Collapse spilled runs down to at most _MERGE_FAN_IN files, bounding open descriptors even
        # with thousands of spills: each pass merges groups of runs into one deduplicated run and
        # deletes the consumed inputs, so disk use never grows beyond the current level's runs.
        merge_index = len(run_paths)
        while len(run_paths) > _MERGE_FAN_IN:
            next_paths: list[str] = []
            for start in range(0, len(run_paths), _MERGE_FAN_IN):
                group = run_paths[start : start + _MERGE_FAN_IN]
                merged = os.path.join(directory, f"run-{merge_index:06d}")
                merge_index += 1
                previous = None
                with ExitStack() as handles, open(merged, "w", encoding="ascii") as out:
                    group_sources = [
                        _read_run(handles.enter_context(open(path, encoding="ascii")))
                        for path in group
                    ]
                    for pair in heapq.merge(*group_sources):
                        if pair != previous:
                            previous = pair
                            out.write(f"{pair[0]} {pair[1]}\n")
                for path in group:
                    os.remove(path)
                next_paths.append(merged)
            run_paths = next_paths

        # Final pass: at most _MERGE_FAN_IN run files plus the unspilled in-memory tail, which joins
        # as one more sorted source without being written out. Merge lazily and emit.
        with ExitStack() as handles:
            sources: list[Iterator[tuple[int, int]]] = [
                _read_run(handles.enter_context(open(path, encoding="ascii")))
                for path in run_paths
            ]
            if buffer:
                sources.append(iter(buffer))
            previous = None
            for pair in heapq.merge(*sources):
                if pair != previous:
                    previous = pair
                    if stats is not None:
                        stats["emitted"] += 1
                    yield pair
    finally:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
