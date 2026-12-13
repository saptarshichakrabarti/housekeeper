"""Near-linear recursive directory summaries (PR 5).

The reference (``directory_overlap.build_directory_summaries_reference``) fetched every descendant file
of every directory: O(directories x depth x files) rows read and a sorted set rebuilt per directory.
This does one ordered pass per scan run:

  1. Stream the run's files in path order into packed arrays (size, mtime, suffix id, hash id) and
     merge the directories' range bounds against that stream, giving each directory a half-open
     interval ``[lo, hi)`` of file positions: its descendants are exactly those files, the same
     contiguous range the old SQL predicate selected.
  2. Build the directory tree from path components and accumulate counts, bytes, time bounds,
     directory counts and extension histograms bottom-up. Each file is read once, at its innermost
     directory; histograms merge small-to-large.
  3. Distinct verified-content counts use an offline range algorithm: sweep files once in position
     order, keep each content's last position in a Fenwick tree, subtract the old position and add
     the new one, and answer each directory's interval at its right endpoint. O((F + D) log F).
     Files without a verified hash contribute to coverage (file counts) and never to distinct counts.

``content_signature`` cannot be a sha256 over a sorted set without materialising every directory's set.
The same sweep therefore also sums a 128-bit mix of each distinct hash, giving an order-independent
set signature (``v2:`` prefix). Nothing reads the column except the writer; overlap candidates are always
verified against the actual hash sets before they are declared.

Memory is bounded by packed arrays (about 28 bytes per file), one Fenwick slot per hashed file and one
dictionary entry per distinct hash. For a run too large to hold those in RAM, ``rollup_run`` falls back
to a disk-backed variant (``_rollup_run_spilled``) that streams the run's files through a private
temporary SQLite database and answers each directory from an indexed range query. It keeps only
O(directories) state in Python, at the cost of the near-linear time guarantee — the honest memory/time
trade. The spill path produces byte-identical summary rows; it is triggered when the run's file count
exceeds ``rollup_run``'s ``spill_threshold`` (default: the automatic ``SPILL_THRESHOLD_FILES`` bound; ``0``
disables it) or forced with ``HOUSEKEEPER_DIRECTORY_ROLLUP=spill``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from array import array
from math import isnan
from pathlib import Path

from ..path_utils import descendant_path_range

#: Files in one run above which the in-memory packed arrays and Fenwick tree are judged too large to
#: hold, and the disk-backed spill path is used instead. Far above any test or ordinary workspace, so
#: normal runs always take the fast in-memory path; set deliberately high because the spill trades the
#: near-linear time bound for bounded memory.
SPILL_THRESHOLD_FILES = 50_000_000
ROLLUP_MODE_ENV = "HOUSEKEEPER_DIRECTORY_ROLLUP"

#: Count lives in the bits above the signature so one Fenwick tree carries both. 192 bits hold the
#: sum of up to 2**64 128-bit mixes without a carry into the count.
_COUNT_SHIFT = 192
_SIG_MASK = (1 << _COUNT_SHIFT) - 1
_NO_TIME = float("nan")


def _mix(digest: str) -> int:
    return int.from_bytes(hashlib.blake2b(digest.encode(), digest_size=16).digest(), "big")


class _Acc:
    __slots__ = ("count", "dirs", "ext", "ext_json", "hashed", "hi_time", "lo_time", "size")

    def __init__(self) -> None:
        self.count = 0
        self.size = 0
        self.dirs = 0
        #: Files carrying a verified content hash. Files without one are unknowns, counted toward
        #: ``count`` but never toward duplicates: an unhashed file is not evidence of a duplicate.
        self.hashed = 0
        self.lo_time: float | None = None
        self.hi_time: float | None = None
        #: Keyed by interned suffix id (both rollup paths intern suffixes identically).
        self.ext: dict[int, int] = {}
        self.ext_json = "{}"


def _directory_tree(
    directories: list[tuple[int, str]],
) -> tuple[list[tuple[str, ...]], list[int], list[int], dict[int, list[int]]]:
    """Parent/children of the directory forest from path components (shared by both rollup paths).

    A subtree is contiguous in component order (plain string order is not: ``"a b"`` sorts between
    ``"a"`` and ``"a/c"``). Returns ``(components, order, parent, children)``.
    """
    components = [tuple(p.split("/")) if p else () for _, p in directories]
    order = sorted(range(len(directories)), key=lambda i: components[i])
    parent = [-1] * len(directories)
    stack: list[int] = []
    for i in order:
        mine = components[i]
        while stack and not (
            len(components[stack[-1]]) < len(mine)
            and mine[: len(components[stack[-1]])] == components[stack[-1]]
        ):
            stack.pop()
        parent[i] = stack[-1] if stack else -1
        stack.append(i)
    children: dict[int, list[int]] = {}
    for i in order:
        if parent[i] >= 0:
            children.setdefault(parent[i], []).append(i)
    return components, order, parent, children


def rollup_hash_sets(
    database,
    directories: list[tuple[int, str]],
    scan_run_id: int | None = None,
) -> dict[int, set[str]]:
    """Each directory's verified-content hash set, from one ordered pass over the files.

    ``directories`` is ``(entry_id, relative_path)`` pairs that share one scan run when ``scan_run_id``
    is given; with ``scan_run_id=None`` the pass spans every run, so a directory's set folds in the
    same relative paths recorded by earlier snapshots — the historical, run-agnostic semantics the
    single-directory helper has always had.

    This replaces the per-directory descendant query. The run's hashed files are streamed once in path
    order, each directory is given its half-open ``[lo, hi)`` interval of stream positions (its
    descendants are exactly those files, the same contiguous range the old path-range predicate
    selected), and the sets are unioned bottom-up over the directory forest (children into parents,
    non-destructively, so every input directory keeps its own exact set). The work is
    one streaming query per call — not one per directory — and the streamed range is narrowed to the
    span the directories actually cover, so a single directory still rides its path index.

    Returns ``{entry_id: set[str]}`` for every input directory; a directory with no verified descendant
    file maps to an empty set (an empty or unknown directory). Duplicate hashes collapse in the set, so
    repeated content and the same content seen across several runs are counted once.
    """
    if not directories:
        return {}
    n = len(directories)
    bounds = [descendant_path_range(path) for _, path in directories]
    span_low = min(low for low, _ in bounds)
    span_high = max(high for _, high in bounds)
    lows = sorted(range(n), key=lambda i: bounds[i][0])
    highs = sorted(range(n), key=lambda i: bounds[i][1])
    lo = [0] * n
    hi = [0] * n
    next_low = next_high = 0
    hash_ids: array = array("l")
    hash_index: dict[str, int] = {}
    hash_names: list[str] = []

    where = "e.relative_path>=? AND e.relative_path<? AND s.full_hash IS NOT NULL"
    params: tuple = (span_low, span_high)
    if scan_run_id is not None:
        where = "e.scan_run_id=? AND " + where
        params = (scan_run_id, *params)
    rows = database.iter_rows(
        "SELECT e.relative_path,s.full_hash FROM filesystem_entries e "
        f"JOIN file_signatures s ON s.entry_id=e.id WHERE {where} ORDER BY e.relative_path",
        params,
        10_000,
    )
    position = 0
    for row in rows:
        path = row[0]
        while next_low < n and bounds[lows[next_low]][0] <= path:
            lo[lows[next_low]] = position
            next_low += 1
        while next_high < n and bounds[highs[next_high]][1] <= path:
            hi[highs[next_high]] = position
            next_high += 1
        digest = row[1]
        hid = hash_index.get(digest)
        if hid is None:
            hid = hash_index[digest] = len(hash_names)
            hash_names.append(digest)
        hash_ids.append(hid)
        position += 1
    total = position
    for i in lows[next_low:]:
        lo[i] = total
    for i in highs[next_high:]:
        hi[i] = total
    for i in range(n):
        hi[i] = max(hi[i], lo[i])  # an empty directory's bounds can sit between two files

    _, order, _, children = _directory_tree(directories)
    acc: list[set[int]] = [set() for _ in directories]
    # Children before parents (reverse pre-order); direct files are the gaps between child intervals.
    # Every input directory — nested candidate or parent — is returned with its own exact set, so the
    # child sets are unioned into the parent non-destructively (they are read again as results) rather
    # than consumed small-to-large, which previously emptied every nested directory that had a parent
    # in the input.
    for i in reversed(order):
        a = acc[i]
        cursor = lo[i]
        for child in sorted(children.get(i, ()), key=lambda c: (lo[c], hi[c])):
            if lo[child] > cursor:
                for p in range(cursor, lo[child]):
                    a.add(hash_ids[p])
            cursor = max(cursor, hi[child])
        if hi[i] > cursor:
            for p in range(cursor, hi[i]):
                a.add(hash_ids[p])
        for child in children.get(i, ()):
            a |= acc[child]
    return {
        int(directories[i][0]): {hash_names[h] for h in acc[i]} for i in range(n)
    }


def _should_spill(database, scan_run_id: int, spill_threshold: int | None = None) -> bool:
    """Decide whether one run's rollup takes the disk-backed spill path.

    ``ROLLUP_MODE_ENV`` wins when set (``spill`` forces disk, ``memory`` forces RAM). Otherwise the
    configured ``spill_threshold`` governs: ``None`` uses the automatic bound ``SPILL_THRESHOLD_FILES``,
    ``0`` (or any non-positive value) explicitly disables spilling, and a positive value is the file-count
    cutoff above which the run spills.
    """
    mode = os.environ.get(ROLLUP_MODE_ENV)
    if mode == "spill":
        return True
    if mode == "memory":
        return False
    threshold = SPILL_THRESHOLD_FILES if spill_threshold is None else spill_threshold
    if threshold <= 0:
        return False
    row = database.fetch_one(
        "SELECT COUNT(*) n FROM filesystem_entries WHERE scan_run_id=? AND entry_type='file'",
        (scan_run_id,),
    )
    return bool(row and int(row["n"]) > threshold)


def rollup_run(
    database,
    directories: list[tuple[int, str]],
    scan_run_id: int,
    spill_threshold: int | None = None,
) -> list[tuple]:
    """Rows for ``directory_summaries`` for every ``(entry_id, relative_path)`` of one scan run.

    ``spill_threshold`` selects the file-count cutoff for the disk-backed path (``None`` = the automatic
    ``SPILL_THRESHOLD_FILES`` bound, ``0`` disables it, a positive value is the cutoff); the
    ``ROLLUP_MODE_ENV`` override still wins over it.
    """
    if not directories:
        return []
    if _should_spill(database, scan_run_id, spill_threshold):
        return _rollup_run_spilled(database, directories, scan_run_id)
    bounds = [descendant_path_range(path) for _, path in directories]
    lows = sorted(range(len(directories)), key=lambda i: bounds[i][0])
    highs = sorted(range(len(directories)), key=lambda i: bounds[i][1])
    lo = [0] * len(directories)
    hi = [0] * len(directories)
    next_low = next_high = 0

    sizes: array = array("q")
    times: array = array("d")
    suffix_ids: array = array("l")
    hash_ids: array = array("l")
    suffix_index: dict[str, int] = {}
    suffix_names: list[str] = []
    hash_index: dict[str, int] = {}
    hash_names: list[str] = []

    rows = database.iter_rows(
        """SELECT e.relative_path,e.size_bytes,e.modified_at,e.suffix,s.full_hash
           FROM filesystem_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id
           WHERE e.scan_run_id=? AND e.entry_type='file' ORDER BY e.relative_path""",
        (scan_run_id,),
        10_000,
    )
    position = 0
    for row in rows:
        path = row[0]
        while next_low < len(lows) and bounds[lows[next_low]][0] <= path:
            lo[lows[next_low]] = position
            next_low += 1
        while next_high < len(highs) and bounds[highs[next_high]][1] <= path:
            hi[highs[next_high]] = position
            next_high += 1
        sizes.append(int(row[1] or 0))
        times.append(float(row[2]) if row[2] is not None else _NO_TIME)
        suffix = row[3] or ""
        sid = suffix_index.get(suffix)
        if sid is None:
            sid = suffix_index[suffix] = len(suffix_names)
            suffix_names.append(suffix)
        suffix_ids.append(sid)
        digest = row[4]
        if digest:
            hid = hash_index.get(digest)
            if hid is None:
                hid = hash_index[digest] = len(hash_names)
                hash_names.append(digest)
            hash_ids.append(hid)
        else:
            hash_ids.append(-1)
        position += 1
    total = position
    for i in lows[next_low:]:
        lo[i] = total
    for i in highs[next_high:]:
        hi[i] = total
    for i in range(len(directories)):
        hi[i] = max(hi[i], lo[i])  # an empty directory's bounds can sit between two files

    # Directory tree from path components: a subtree is contiguous in component order (plain string
    # order is not: "a b" sorts between "a" and "a/c").
    _, order, _, children = _directory_tree(directories)

    acc = [_Acc() for _ in directories]

    def take(a: _Acc, start: int, stop: int) -> None:
        for p in range(start, stop):
            a.count += 1
            if hash_ids[p] >= 0:
                a.hashed += 1
            a.size += sizes[p]
            t = times[p]
            if not isnan(t):
                if a.lo_time is None or t < a.lo_time:
                    a.lo_time = t
                if a.hi_time is None or t > a.hi_time:
                    a.hi_time = t
            a.ext[suffix_ids[p]] = a.ext.get(suffix_ids[p], 0) + 1

    # Children before parents: reverse pre-order. Direct files are the gaps between child intervals.
    for i in reversed(order):
        a = acc[i]
        cursor = lo[i]
        for child in sorted(children.get(i, ()), key=lambda c: (lo[c], hi[c])):
            if lo[child] > cursor:
                take(a, cursor, lo[child])
            cursor = max(cursor, hi[child])
        if hi[i] > cursor:
            take(a, cursor, hi[i])
        for child in children.get(i, ()):
            c = acc[child]
            a.count += c.count
            a.hashed += c.hashed
            a.size += c.size
            a.dirs += 1 + c.dirs
            if c.lo_time is not None and (a.lo_time is None or c.lo_time < a.lo_time):
                a.lo_time = c.lo_time
            if c.hi_time is not None and (a.hi_time is None or c.hi_time > a.hi_time):
                a.hi_time = c.hi_time
            big, small = (a.ext, c.ext) if len(a.ext) >= len(c.ext) else (c.ext, a.ext)
            for key, n in small.items():
                big[key] = big.get(key, 0) + n
            a.ext = big
            c.ext = {}  # its histogram now lives in the parent; the JSON below was taken already
        a.ext_json = json.dumps({suffix_names[k]: v for k, v in a.ext.items()}, sort_keys=True)

    distinct = _distinct(directories, lo, hi, hash_ids, hash_names)
    out = []
    for i, (entry_id, _path) in enumerate(directories):
        a = acc[i]
        unique, signature = distinct[i]
        out.append(
            (
                entry_id,
                a.count,
                a.dirs,
                a.size,
                unique,
                # Duplicates are verified copies beyond the first: hashed files minus distinct
                # hashes. Unknowns (a.count - a.hashed) are not duplicates.
                a.hashed - unique,
                a.ext_json,
                a.lo_time,
                a.hi_time,
                "v2:" + hashlib.sha256(f"hk-dirsig-v2|{unique}|{signature:x}".encode()).hexdigest(),
            )
        )
    return out


def _distinct(directories, lo, hi, hash_ids: array, hash_names: list[str]) -> list[tuple[int, int]]:
    """``(distinct verified content count, set signature)`` per directory via an offline Fenwick sweep."""
    result = [(0, 0)] * len(directories)
    total = len(hash_ids)
    queries = sorted((i for i in range(len(directories)) if hi[i] > lo[i]), key=lambda i: hi[i])
    if not queries or not hash_names:
        return result
    weights = [(1 << _COUNT_SHIFT) | _mix(name) for name in hash_names]
    tree = [0] * (total + 1)
    last = [-1] * len(hash_names)

    def add(position: int, value: int) -> None:
        position += 1
        while position <= total:
            tree[position] += value
            position += position & -position

    def prefix(position: int) -> int:
        out = 0
        while position > 0:
            out += tree[position]
            position -= position & -position
        return out

    q = 0
    for p in range(total):
        hid = hash_ids[p]
        if hid >= 0:
            if last[hid] >= 0:
                add(last[hid], -weights[hid])
            last[hid] = p
            add(p, weights[hid])
        while q < len(queries) and hi[queries[q]] == p + 1:
            i = queries[q]
            span = prefix(hi[i]) - prefix(lo[i])
            result[i] = (span >> _COUNT_SHIFT, span & _SIG_MASK)
            q += 1
    return result


def _spill_bounds(
    database, directories: list[tuple[int, str]], scan_run_id: int, conn: sqlite3.Connection
) -> tuple[list[int], list[int], int, list[str]]:
    """Stream the run's files into ``conn`` in path order and assign each directory its ``[lo, hi)``.

    Identical bound arithmetic and suffix interning to the in-memory path, but every file is written to
    the temporary table (keyed by its stream position) instead of to packed arrays, so Python holds only
    O(directories) + O(distinct suffixes). Returns the bounds, the file count and the interned suffix
    names (so the extension histograms serialise to the same strings).
    """
    n = len(directories)
    bounds = [descendant_path_range(path) for _, path in directories]
    lows = sorted(range(n), key=lambda i: bounds[i][0])
    highs = sorted(range(n), key=lambda i: bounds[i][1])
    lo = [0] * n
    hi = [0] * n
    next_low = next_high = 0
    suffix_index: dict[str, int] = {}
    suffix_names: list[str] = []
    rows = database.iter_rows(
        """SELECT e.relative_path,e.size_bytes,e.modified_at,e.suffix,s.full_hash
           FROM filesystem_entries e LEFT JOIN file_signatures s ON s.entry_id=e.id
           WHERE e.scan_run_id=? AND e.entry_type='file' ORDER BY e.relative_path""",
        (scan_run_id,),
        10_000,
    )
    position = 0
    batch: list[tuple] = []
    for row in rows:
        path = row[0]
        while next_low < n and bounds[lows[next_low]][0] <= path:
            lo[lows[next_low]] = position
            next_low += 1
        while next_high < n and bounds[highs[next_high]][1] <= path:
            hi[highs[next_high]] = position
            next_high += 1
        suffix = row[3] or ""
        sid = suffix_index.get(suffix)
        if sid is None:
            sid = suffix_index[suffix] = len(suffix_names)
            suffix_names.append(suffix)
        batch.append(
            (
                position,
                int(row[1] or 0),
                float(row[2]) if row[2] is not None else None,
                sid,
                row[4],
            )
        )
        if len(batch) >= 10_000:
            conn.executemany("INSERT INTO f(pos,size,mtime,suffix,hash) VALUES(?,?,?,?,?)", batch)
            batch.clear()
        position += 1
    if batch:
        conn.executemany("INSERT INTO f(pos,size,mtime,suffix,hash) VALUES(?,?,?,?,?)", batch)
    conn.commit()
    total = position
    for i in lows[next_low:]:
        lo[i] = total
    for i in highs[next_high:]:
        hi[i] = total
    for i in range(n):
        hi[i] = max(hi[i], lo[i])
    return lo, hi, total, suffix_names


def _rollup_run_spilled(
    database, directories: list[tuple[int, str]], scan_run_id: int
) -> list[tuple]:
    """Disk-backed equivalent of :func:`rollup_run` with O(directories) Python memory.

    Trades the near-linear time bound for bounded memory: each file is streamed once into a private
    temporary SQLite database, and every directory is answered by indexed range queries over it. The
    output rows are byte-identical to the in-memory path.
    """
    with tempfile.NamedTemporaryFile(
        prefix="hk-rollup-", suffix=".sqlite", delete=False
    ) as handle:
        temp_path = handle.name
    try:
        conn = sqlite3.connect(temp_path)
    except BaseException:
        Path(temp_path).unlink(missing_ok=True)
        raise
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute(
            "CREATE TABLE f(pos INTEGER PRIMARY KEY, size INTEGER, mtime REAL, suffix INTEGER, hash TEXT)"
        )
        lo, hi, _total, suffix_names = _spill_bounds(database, directories, scan_run_id, conn)
        _, order, _, children = _directory_tree(directories)
        acc = [_Acc() for _ in directories]

        def take(a: _Acc, start: int, stop: int) -> None:
            if stop <= start:
                return
            for size, mtime, sid, digest in conn.execute(
                "SELECT size,mtime,suffix,hash FROM f WHERE pos>=? AND pos<?", (start, stop)
            ):
                a.count += 1
                if digest is not None:
                    a.hashed += 1
                a.size += size
                if mtime is not None:
                    if a.lo_time is None or mtime < a.lo_time:
                        a.lo_time = mtime
                    if a.hi_time is None or mtime > a.hi_time:
                        a.hi_time = mtime
                a.ext[sid] = a.ext.get(sid, 0) + 1

        # Children before parents (reverse pre-order); direct files are the gaps between child intervals.
        for i in reversed(order):
            a = acc[i]
            cursor = lo[i]
            for child in sorted(children.get(i, ()), key=lambda c: (lo[c], hi[c])):
                if lo[child] > cursor:
                    take(a, cursor, lo[child])
                cursor = max(cursor, hi[child])
            if hi[i] > cursor:
                take(a, cursor, hi[i])
            for child in children.get(i, ()):
                c = acc[child]
                a.count += c.count
                a.hashed += c.hashed
                a.size += c.size
                a.dirs += 1 + c.dirs
                if c.lo_time is not None and (a.lo_time is None or c.lo_time < a.lo_time):
                    a.lo_time = c.lo_time
                if c.hi_time is not None and (a.hi_time is None or c.hi_time > a.hi_time):
                    a.hi_time = c.hi_time
                big, small = (a.ext, c.ext) if len(a.ext) >= len(c.ext) else (c.ext, a.ext)
                for key, count in small.items():
                    big[key] = big.get(key, 0) + count
                a.ext = big
                c.ext = {}
            a.ext_json = json.dumps(
                {suffix_names[k]: v for k, v in a.ext.items()}, sort_keys=True
            )

        out = []
        for i, (entry_id, _path) in enumerate(directories):
            a = acc[i]
            unique = 0
            signature = 0
            if hi[i] > lo[i]:
                # Distinct verified hashes in the subtree, one streamed pass; the signature is the
                # order-independent 128-bit mix sum, identical to the Fenwick weight sum.
                for (digest,) in conn.execute(
                    "SELECT DISTINCT hash FROM f WHERE pos>=? AND pos<? AND hash IS NOT NULL",
                    (lo[i], hi[i]),
                ):
                    unique += 1
                    signature = (signature + _mix(digest)) & _SIG_MASK
            out.append(
                (
                    entry_id,
                    a.count,
                    a.dirs,
                    a.size,
                    unique,
                    a.hashed - unique,
                    a.ext_json,
                    a.lo_time,
                    a.hi_time,
                    "v2:"
                    + hashlib.sha256(f"hk-dirsig-v2|{unique}|{signature:x}".encode()).hexdigest(),
                )
            )
        return out
    finally:
        try:
            conn.close()
        finally:
            Path(temp_path).unlink(missing_ok=True)
