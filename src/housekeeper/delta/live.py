"""Production integration of the PR 6 shadow inventory: fold completed scans, read them back safely.

This is the seam between the live scanner and the change-proportional ``DeltaStore``. The scanner
keeps writing its full legacy inventory exactly as before; when ``incremental.delta_enabled`` is set it
*additionally* calls :func:`fold_completed_run` once a run is COMPLETE, which folds that run into a
per-workspace sidecar store as one generation. Nothing here is ever on the scan's critical path: the
fold runs after every legacy write has committed, in its own connection to a separate file, and the
scanner wraps the call so that no failure here can touch the scan or the legacy inventory.

Reader contract (fail closed)
-----------------------------
The legacy inventory is always authoritative. :func:`live_generation` hands back the delta generation for
a run *only* when, cross-checked against the legacy database itself, the run is still COMPLETE with a
matching durable identity and still the source's current inventory, *and* the sidecar's current pointer
and revision still equal the values recorded when that run was folded, *and* the delta generation still
hashes to the parity digest captured from the legacy run at fold time. Any doubt — the feature disabled,
the sidecar absent or unreadable, no mapping, a reused run id from a purged-and-recreated workspace, a run
no longer current, an incomplete subtree, a newer fold, a rollback, a prune, a diverged sidecar, or a
crash that left the mapping unwritten — returns ``None`` and :func:`iter_live_entries` falls back to
reading the run straight from ``filesystem_entries``. So the live reader can only ever agree with legacy
or defer to it; it can never serve a stale, reused, incomplete or half-written generation.

Durable correlation
--------------------
Each fold records a mapping ``run_id -> (source_id, generation, revision, run_identity, parity_digest)``
in the sidecar, keyed to the source's monotonic revision counter. ``promote`` bumps the revision and
``rollback_to`` bumps it again, so any movement of the current pointer invalidates a stale mapping. The
run id alone is not a durable key — a purged and recreated workspace reuses low ids for unrelated content
— so the mapping also stores a digest of the legacy run's immutable metadata and refuses to serve a run
whose identity no longer matches. The mapping is written in its own short transaction right after
promotion; the parity digest it stores is hashed from the legacy run *before* that transaction, so the
writer lock covers only a few indexed writes, not a full inventory hash. A crash in the gap leaves no
mapping (reader falls back), never a wrong one.

Opt-out
-------
Setting ``incremental.delta_enabled`` back to false is a complete rollback to legacy: readers stop
consulting the sidecar and every path reads the legacy inventory again, with nothing to migrate because
legacy was never stopped. :func:`verify_parity` is the gate for the opposite direction — it recomputes
both digests and must agree before any caller trusts the live reader over legacy.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..core import counters
from .store import DeltaStore
from .walk import delta_scan

#: Errors from the sidecar connection or its backing file that a reader treats as "cannot trust the
#: shadow": a corrupt or locked database, a vanished or unreadable file. Every one of them routes to the
#: conservative fallback (legacy inventory / legacy token) rather than propagating into a caller that only
#: ever wanted an optional optimisation.
_FALLBACK_ERRORS = (sqlite3.Error, OSError)

#: Key namespaced inside the *legacy* ``source_roots.device_metadata_json`` holding the random marker a
#: fold mints for the run it promotes. The run id, its second-granularity timestamps and the source
#: fingerprint are all reproducible by a purge-and-restore, so none of them — alone or together — is a
#: durable witness that *this* sidecar folded *this* legacy inventory. The marker is: it is drawn at
#: random, stored in the mapping, and written into the legacy metadata only by the opt-in fold (never by a
#: plain scan, which replaces the whole field and so erases it). A restored or rescanned legacy database
#: therefore cannot carry a marker the sidecar's mapping also holds, so a reused run id is caught even when
#: everything else about the run matches. It is set with ``json_set`` so it coexists with the storage
#: profile and observed-throughput keys the scanner already keeps there, and needs no schema migration.
_LEGACY_MARKER_KEY = "hk_live_run_marker"

#: Private bookkeeping the integration layer keeps inside the sidecar, alongside the store's own
#: schema.
#:
#: ``live_run_map`` — ``run_id`` is the legacy ``scan_runs`` id this generation was folded from.
#: ``revision`` is the source's promotion counter at fold time and ``generation`` the number promoted;
#: together with the sidecar's current pointer they detect any movement of the shadow. ``run_identity``
#: is a durable digest of the *legacy run's* stable metadata (its id alone is not durable — a purged and
#: recreated workspace reuses low ids for unrelated content), so a reader can tell a reused id from the
#: run that was actually folded. ``parity_digest`` is the legacy inventory's digest captured at fold
#: time; because a COMPLETE run's rows never change, re-hashing the delta generation and comparing to
#: this proves the shadow still reproduces that run — the parity gate, checked before any entry read.
#: ``incomplete`` marks a run that could not read part of its tree, which is never served live.
#:
#: ``live_token`` carries the reuse snapshot token per source: a ``epoch`` drawn once at random (so a
#: rebuilt sidecar that reuses a low ``source_id`` cannot collide with a token minted by the old one)
#: and ``change_generation``, the newest generation that recorded an actual change. It is stored, not
#: derived from ``delta_change``, so pruning history (which deletes old change rows) cannot regress it,
#: and an unchanged refold leaves it untouched.
_MAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_run_map(
  run_id INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  generation INTEGER NOT NULL,
  revision INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,
  run_identity TEXT NOT NULL DEFAULT '',
  parity_digest TEXT NOT NULL,
  incomplete INTEGER NOT NULL DEFAULT 0,
  marker TEXT NOT NULL DEFAULT '',
  folded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS live_token(
  source_id INTEGER PRIMARY KEY,
  epoch TEXT NOT NULL,
  change_generation INTEGER NOT NULL DEFAULT 0);
"""

#: Genuine captured nanoseconds, with the seconds fallback for inventories written before those columns
#: existed. Identical to the expressions in ``delta/walk.py`` and the parity fixture, so a legacy digest
#: computed here equals the delta digest of the generation folded from the same run.
_MTIME_NS = "COALESCE(modified_at_ns, CAST(ROUND(modified_at*1000000000.0) AS INTEGER), 0)"
_CTIME_NS = "COALESCE(metadata_changed_at_ns, CAST(ROUND(metadata_changed_at*1000000000.0) AS INTEGER), 0)"


def delta_enabled(config) -> bool:
    """Whether the opt-in shadow inventory is turned on for this workspace."""
    return bool(config.section("incremental").get("delta_enabled", False))


def store_path(database) -> Path:
    """Stable path to the sidecar store for ``database``.

    Derived from the workspace database path (``inventory.sqlite`` -> ``inventory.sqlite.delta``) so it
    is the same file for every caller and lives beside the inventory it shadows, never overwriting it.
    """
    path = Path(database.path)
    return path.with_name(path.name + ".delta")


def _open_store(database) -> DeltaStore:
    """Open (creating if needed) the sidecar and ensure the integration bookkeeping tables exist.

    A sidecar written by an earlier build of this layer has a ``live_run_map`` without the durable
    ``run_identity`` or the ``incomplete`` flag; add them in place rather than rejecting the store, so an
    upgrade keeps reading its existing folds. The added columns default to the conservative value (empty
    identity, which no live run matches, and not-incomplete), so a pre-upgrade mapping simply stops being
    trusted until it is refolded — fail closed, never a wrong live read.
    """
    path = store_path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    store = DeltaStore(path)
    store.conn.executescript(_MAP_SCHEMA)
    columns = {r[1] for r in store.conn.execute("PRAGMA table_info(live_run_map)")}
    if "run_identity" not in columns:
        store.conn.execute("ALTER TABLE live_run_map ADD COLUMN run_identity TEXT NOT NULL DEFAULT ''")
    if "incomplete" not in columns:
        store.conn.execute("ALTER TABLE live_run_map ADD COLUMN incomplete INTEGER NOT NULL DEFAULT 0")
    if "marker" not in columns:
        # An empty marker never equals the legacy metadata's (fold always mints a non-empty one), so a
        # pre-upgrade mapping stops being trusted until it is refolded — fail closed, never a wrong read.
        store.conn.execute("ALTER TABLE live_run_map ADD COLUMN marker TEXT NOT NULL DEFAULT ''")
    return store


def _run_identity(run_id: int, fingerprint: str, started_at, completed_at) -> str:
    """A durable digest of the legacy run's stable metadata.

    The run *id* alone is not a durable identity: purge a workspace and rescan and the same low ids come
    back for unrelated content. Folding in the source fingerprint and the run's immutable start/finish
    timestamps makes the identity move whenever the id is reused for a different run, so a reader can
    refuse a mapping whose stored identity no longer matches the run now wearing that id.
    """
    raw = f"{int(run_id)}\0{fingerprint}\0{started_at}\0{completed_at}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _legacy_marker(metadata_json) -> str:
    """The fold marker stored in a source root's ``device_metadata_json``, or ``''`` if none/unreadable.

    A missing key, malformed JSON, or a non-string value all read as ``''`` — the conservative value no
    fold ever writes, so a restored or rescanned legacy database (whose metadata the scan replaced wholesale
    and the fold has not yet re-marked) can never match a mapping's marker.
    """
    try:
        data = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    value = data.get(_LEGACY_MARKER_KEY)
    return value if isinstance(value, str) else ""


def _write_legacy_marker(database, fingerprint: str, marker: str) -> None:
    """Record ``marker`` under the namespaced key, preserving every other metadata the scanner keeps.

    ``json_set`` on the existing column adds one key beside the storage profile and observed throughput
    without a schema change; a later plain scan replaces the whole column and so drops the marker, which is
    exactly what makes a reused run id fail validation after a purge/restore.
    """
    database.connect().execute(
        "UPDATE source_roots SET device_metadata_json="
        f"json_set(COALESCE(device_metadata_json,'{{}}'),'$.{_LEGACY_MARKER_KEY}',?) "
        "WHERE source_fingerprint=?",
        (marker, fingerprint),
    )
    database.connect().commit()


def _main_run_identity(database, run_id: int) -> tuple[str, str] | None:
    """``(fingerprint, run_identity)`` for a COMPLETE ``run_id`` in the legacy database, else ``None``."""
    row = database.fetch_one(
        "SELECT source_root_fingerprint AS fp,started_at,completed_at,status "
        "FROM scan_runs WHERE id=?",
        (run_id,),
    )
    if row is None or row["status"] != "COMPLETE":
        return None
    fingerprint = str(row["fp"])
    return fingerprint, _run_identity(run_id, fingerprint, row["started_at"], row["completed_at"])


# ------------------------------------------------------------------------ folding


def fold_completed_run(database, config, run_id: int) -> int | None:
    """Fold COMPLETE scan run ``run_id`` into the sidecar as one generation; return its number.

    Returns ``None`` — folding nothing — when the feature is off, the run is not complete, or the run is
    not the source's current legacy inventory (its ``latest_complete_scan_run_id``). That last check is
    the durable source-continuity guard: folding a resumed-older or otherwise non-current run would make
    the sidecar's current generation disagree with the legacy current inventory and break parity, so it
    is refused rather than allowed to corrupt the shadow.

    This never raises on an expected condition; the scanner additionally wraps the call so that even an
    unexpected failure here cannot disturb the completed scan.
    """
    if not delta_enabled(config):
        return None
    record = database.fetch_one(
        "SELECT status, source_root_fingerprint AS fp, source_root AS root, started_at, completed_at "
        "FROM scan_runs WHERE id=?",
        (run_id,),
    )
    if record is None or record["status"] != "COMPLETE":
        return None
    fingerprint, root = str(record["fp"]), str(record["root"])
    source = database.fetch_one(
        "SELECT latest_complete_scan_run_id AS latest FROM source_roots WHERE source_fingerprint=?",
        (fingerprint,),
    )
    if source is None or source["latest"] is None or int(source["latest"]) != int(run_id):
        # Not the current inventory of this source: folding it would retire or resurrect paths the
        # legacy current view still shows. Leave the shadow where it is.
        return None
    identity = _run_identity(run_id, fingerprint, record["started_at"], record["completed_at"])
    store = _open_store(database)
    try:
        result = delta_scan(
            store, database, run_id, fingerprint=fingerprint, root_path=root, promote=True
        )
        if not result.promoted:
            return None
        # Capture parity against the legacy run *outside* the writer lock: a COMPLETE run's rows never
        # change, so its digest is a fixed value we can hash once here, not work to hold a lock through.
        parity_digest = legacy_digest(database, run_id)
        # Mint a random marker, stamp it into the legacy metadata (surviving only until the next scan
        # replaces the column) and store the same value in the mapping, so validation can prove this
        # sidecar folded this very legacy inventory and refuse a reused run id a restore brought back.
        marker = secrets.token_hex(16)
        _write_legacy_marker(database, fingerprint, marker)
        _record_mapping(store, run_id, fingerprint, identity, parity_digest, marker, result)
        return result.generation
    finally:
        store.close()


def _record_mapping(
    store: DeltaStore,
    run_id: int,
    fingerprint: str,
    run_identity: str,
    parity_digest: str,
    marker: str,
    result,
) -> None:
    """Correlate ``run_id`` with the generation just promoted, keyed to the source's revision.

    Written in its own short transaction after the promotion commit; the expensive digests were taken
    before the lock, so this holds it only for a handful of indexed writes. The mapping (and the reuse
    token it advances) is recorded only if the promoted generation is still the source's current one at
    the revision we read here: if anything moved the pointer in between, we leave no mapping so a reader
    falls back to legacy rather than trusting a fold the store has already moved past.
    """
    incomplete = 1 if result.unreadable else 0
    changed = (result.added + result.changed + result.removed) > 0
    with store.write_transaction():
        source = store.source(result.source_id)
        if source is None or int(source["current_generation"]) != int(result.generation):
            return
        revision = int(source["revision"])
        store.conn.execute(
            "INSERT INTO live_run_map"
            "(run_id,source_id,generation,revision,fingerprint,run_identity,parity_digest,incomplete,marker) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET source_id=excluded.source_id,"
            "generation=excluded.generation,revision=excluded.revision,fingerprint=excluded.fingerprint,"
            "run_identity=excluded.run_identity,parity_digest=excluded.parity_digest,"
            "incomplete=excluded.incomplete,marker=excluded.marker,folded_at=CURRENT_TIMESTAMP",
            (
                run_id,
                result.source_id,
                result.generation,
                revision,
                fingerprint,
                run_identity,
                parity_digest,
                incomplete,
                marker,
            ),
        )
        _advance_token(store, int(result.source_id), int(result.generation), changed)


def _advance_token(store: DeltaStore, source_id: int, generation: int, changed: bool) -> None:
    """Persist the reuse snapshot token for ``source_id`` in the sidecar.

    The first fold of a source mints a random ``epoch`` that keys the token forever after, so a sidecar
    rebuilt from scratch — reusing the same low ``source_id`` — cannot mint a token that collides with one
    a prior sidecar already handed out. ``change_generation`` moves to this generation only when the fold
    recorded a change, and only ever forward; an unchanged refold leaves it where it was, so the token is
    identical across unchanged rescans and advances solely on real change. Storing it (rather than
    deriving ``MAX(generation)`` from ``delta_change``) is what lets it survive pruning the change rows.
    """
    row = store.conn.execute(
        "SELECT epoch,change_generation FROM live_token WHERE source_id=?", (source_id,)
    ).fetchone()
    if row is None:
        store.conn.execute(
            "INSERT INTO live_token(source_id,epoch,change_generation) VALUES(?,?,?)",
            (source_id, secrets.token_hex(8), generation if changed else 0),
        )
    elif changed and generation > int(row["change_generation"]):
        store.conn.execute(
            "UPDATE live_token SET change_generation=? WHERE source_id=?",
            (generation, source_id),
        )


# ------------------------------------------------------------------------ reading


def _validate_live(
    store: DeltaStore, database, run_id: int, *, check_parity: bool = True
) -> tuple[int, int] | None:
    """``(source_id, generation)`` the live reader may serve for ``run_id``, or ``None`` (fail closed).

    The sidecar is never trusted on its own word. A mapping is served only when every one of these holds:

    * the legacy database still has this ``run_id`` COMPLETE, its durable identity matches the one
      recorded at fold time (a reused id after a purge/recreate, or a deleted run, fails here), and it is
      still the source's current inventory (``latest_complete_scan_run_id``) — the live reader may only
      ever agree with the legacy current view, never a historical or superseded one;
    * the random fold marker the sidecar recorded still equals the one in the legacy source's
      ``device_metadata_json`` — a restored or rescanned legacy database replaces that column wholesale and
      so loses the marker, catching a reused run id even when its id, fingerprint and timestamps all match;
    * the sidecar's current generation and the source's revision still equal what the fold recorded, so a
      newer fold, a rollback or a prune that moved the pointer drops the mapping; and
    * the run did not fail to list part of its tree (an incomplete subtree is never served on *any* path,
      including the token path), and — with ``check_parity`` (every entry read) — the delta generation must
      still hash to the parity digest captured at fold time, so a silently corrupted or diverged sidecar is
      caught *before* a byte is served rather than trusted on its stored pointers alone.

    A crash before the mapping was written leaves no row, which also returns ``None``. The token path
    passes ``check_parity=False``: it needs the same durable-identity, marker, pointer and incompleteness
    guards, but the token is an opaque content key the caller compares for equality, not an inventory to
    be re-hashed.
    """
    identity = _main_run_identity(database, run_id)
    if identity is None:
        return None
    fingerprint, run_identity = identity
    source_row = database.fetch_one(
        "SELECT latest_complete_scan_run_id AS latest,device_metadata_json AS meta "
        "FROM source_roots WHERE source_fingerprint=?",
        (fingerprint,),
    )
    if source_row is None or source_row["latest"] is None or int(source_row["latest"]) != int(run_id):
        return None
    legacy_marker = _legacy_marker(source_row["meta"])

    row = store.conn.execute(
        "SELECT source_id,generation,revision,fingerprint,run_identity,parity_digest,incomplete,marker "
        "FROM live_run_map WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    if str(row["fingerprint"]) != fingerprint or str(row["run_identity"]) != run_identity:
        return None
    # The durable marker: the fold wrote this random value into both the mapping and the legacy metadata,
    # so a purged-and-restored (or rescanned) legacy database — whose metadata lost the marker — fails
    # here even when its run id, fingerprint and second-granularity timestamps all happen to match. The
    # empty default never matches a minted marker, so a pre-upgrade or un-marked mapping fails closed too.
    if not legacy_marker or str(row["marker"]) != legacy_marker:
        return None
    source = store.source(int(row["source_id"]))
    if source is None:
        return None
    if int(source["current_generation"]) != int(row["generation"]):
        return None
    if int(source["revision"]) != int(row["revision"]):
        return None
    # An incomplete subtree is never served live by any path: the token path (``check_parity=False``)
    # must not hand out a content key for a generation that could not list part of its tree either.
    if int(row["incomplete"]):
        return None
    if check_parity and store.digest(int(row["source_id"]), int(row["generation"])) != str(
        row["parity_digest"]
    ):
        return None
    return int(row["source_id"]), int(row["generation"])


def live_generation(database, config, run_id: int) -> int | None:
    """The delta generation the live reader may use for ``run_id``, or ``None`` to use legacy.

    ``None`` is the safe default and is returned whenever the feature is off, the sidecar is absent or
    unreadable, or the mapping for ``run_id`` no longer validates (identity, current legacy run, store
    pointer, revision, parity). Any expected sidecar or filesystem error is swallowed into ``None``.
    """
    if not delta_enabled(config) or not store_path(database).exists():
        return None
    try:
        store = _open_store(database)
    except _FALLBACK_ERRORS:
        return None
    try:
        validated = _validate_live(store, database, run_id)
        return validated[1] if validated else None
    except _FALLBACK_ERRORS:
        return None
    finally:
        store.close()


def iter_live_entries(database, config, run_id: int) -> Iterator[dict[str, Any]]:
    """Yield the inventory of ``run_id`` — from the sidecar when it is a validated live generation,
    otherwise straight from ``filesystem_entries``.

    Every row is the same shape regardless of backend (``relative_path``, ``entry_type``, ``size_bytes``,
    ``mtime_ns``, ``ctime_ns``, ``device_id``, ``inode_or_file_id``, ``nlink``) and is yielded in path
    order, so this is a drop-in reader whose answer never depends on whether the shadow is in use.

    The live rows are *streamed*, not materialised: a validated generation is read one row at a time under a
    single pinned read snapshot (opened at validation and held, through the parity check, to the last row),
    so a million-row inventory never becomes a million-dict Python list. The snapshot makes the stream
    consistent even against a concurrent fold or prune. Two rules keep the fallback exactly as safe as a
    full read would be: the fallback to legacy may only happen *before the first row is yielded* — once a
    live row has been emitted, a later sidecar fault is re-raised, never papered over by topping up from
    legacy, so half a live generation can never be spliced in front of a full legacy read and duplicate
    paths. Abandoning the stream early (the caller stops iterating) runs the ``finally`` that rolls back and
    closes the pinned snapshot, so no read transaction is ever left open.
    """
    opened = _open_live_stream(database, config, run_id)
    if opened is None:
        yield from _iter_legacy_entries(database, run_id)
        return
    store, source_id, generation = opened
    fell_back = False
    try:
        yielded = False
        try:
            for row in store.entries(source_id, generation):
                record = _live_record(row)
                yielded = True
                yield record
        except _FALLBACK_ERRORS:
            # A fault after the first live row cannot be reconciled with a fresh legacy read without
            # duplicating paths, so propagate it; before the first row, nothing was emitted and legacy is
            # still a clean, complete answer.
            if yielded:
                raise
            fell_back = True
    finally:
        _close_live_stream(store)
    if fell_back:
        yield from _iter_legacy_entries(database, run_id)


def _live_record(row) -> dict[str, Any]:
    """One sidecar entry row in the backend-independent shape :func:`iter_live_entries` yields."""
    return {
        "relative_path": row["path"],
        "entry_type": row["entry_type"],
        "size_bytes": int(row["size_bytes"]),
        "mtime_ns": int(row["mtime_ns"]),
        "ctime_ns": int(row["ctime_ns"]),
        "device_id": int(row["device_id"]),
        "inode_or_file_id": int(row["file_id"]),
        "nlink": int(row["nlink"]),
    }


def _open_live_stream(database, config, run_id: int) -> tuple[DeltaStore, int, int] | None:
    """Open the sidecar, pin a read snapshot and validate ``run_id`` under it, or ``None`` for fallback.

    The returned store is left *inside a read transaction*: the snapshot is taken at validation (which
    reads the store, including the parity re-hash) and must be held — not reopened — for the streamed read
    that follows, so every row the caller sees belongs to the one generation that validated. The caller
    owns closing it (see :func:`iter_live_entries`'s ``finally``). Any failure here closes the store and
    returns ``None`` so the caller reads legacy instead.
    """
    if not delta_enabled(config) or not store_path(database).exists():
        return None
    try:
        store = _open_store(database)
    except _FALLBACK_ERRORS:
        return None
    try:
        # A deferred BEGIN whose snapshot is fixed at the first read below (the validation), held open
        # until the stream is exhausted or abandoned. On WAL this lets a concurrent fold keep writing
        # while this reader keeps seeing the generation it validated.
        store.conn.execute("BEGIN")
        validated = _validate_live(store, database, run_id)
        if validated is None:
            _close_live_stream(store)
            return None
        source_id, generation = validated
        return store, source_id, generation
    except _FALLBACK_ERRORS:
        _close_live_stream(store)
        return None


def _close_live_stream(store: DeltaStore) -> None:
    """Roll back the pinned read snapshot and close the sidecar, swallowing shutdown faults."""
    try:
        store.rollback()
    except _FALLBACK_ERRORS:
        pass
    try:
        store.close()
    except _FALLBACK_ERRORS:
        pass


def _iter_legacy_entries(database, run_id: int) -> Iterator[dict[str, Any]]:
    """The fail-closed fallback: the run's inventory read directly from the legacy table, in path order."""
    for row in database.fetch_all(
        "SELECT relative_path,entry_type,COALESCE(size_bytes,0) AS size_bytes,"
        f"{_MTIME_NS} AS mtime_ns,{_CTIME_NS} AS ctime_ns,"
        "COALESCE(device_id,-1) AS device_id,COALESCE(inode_or_file_id,-1) AS inode_or_file_id,"
        "COALESCE(nlink,1) AS nlink FROM filesystem_entries "
        "WHERE scan_run_id=? AND relative_path<>'' ORDER BY relative_path",
        (run_id,),
    ):
        yield {
            "relative_path": row["relative_path"],
            "entry_type": row["entry_type"],
            "size_bytes": int(row["size_bytes"]),
            "mtime_ns": int(row["mtime_ns"]),
            "ctime_ns": int(row["ctime_ns"]),
            "device_id": int(row["device_id"]),
            "inode_or_file_id": int(row["inode_or_file_id"]),
            "nlink": int(row["nlink"]),
        }


# ------------------------------------------------------------------- parity guard


def legacy_digest(database, run_id: int) -> str:
    """Order-independent digest of run ``run_id``'s legacy inventory, in the delta store's encoding.

    The same per-entry digest ``DeltaStore.digest`` builds, computed straight from ``filesystem_entries``,
    so a generation that reproduces the legacy inventory hashes to the same value.
    """
    h = hashlib.sha256()
    for row in database.fetch_all(
        "SELECT relative_path,entry_type,COALESCE(size_bytes,0) AS size_bytes,"
        f"{_MTIME_NS} AS mtime_ns,{_CTIME_NS} AS ctime_ns,"
        "device_id,inode_or_file_id,nlink FROM filesystem_entries "
        "WHERE scan_run_id=? AND relative_path<>'' ORDER BY relative_path",
        (run_id,),
    ):
        device = int(row["device_id"]) if row["device_id"] is not None else -1
        file_id = int(row["inode_or_file_id"]) if row["inode_or_file_id"] is not None else -1
        nlink = int(row["nlink"]) if row["nlink"] is not None else 1
        h.update(
            f"{row['relative_path']}\0{row['entry_type']}\0{int(row['size_bytes'])}\0"
            f"{int(row['mtime_ns'])}\0{int(row['ctime_ns'])}\0{device}\0{file_id}\0{nlink}\n".encode()
        )
    return h.hexdigest()


def verify_parity(database, config, run_id: int) -> bool:
    """Whether the sidecar's live generation for ``run_id`` reproduces its legacy inventory exactly.

    The cutover gate: it recomputes both digests rather than trusting the evidence stored at fold time, so
    a sidecar that has silently diverged fails the check. A run with no validated live generation is not
    in parity and returns ``False`` (fail closed). Note that files whose physical identity the scanner
    could not read are not byte-comparable and so read as non-parity — the conservative direction.
    """
    if not delta_enabled(config) or not store_path(database).exists():
        return False
    try:
        store = _open_store(database)
    except _FALLBACK_ERRORS:
        return False
    try:
        validated = _validate_live(store, database, run_id)
        if validated is None:
            return False
        source_id, generation = validated
        return store.digest(source_id, generation) == legacy_digest(database, run_id)
    except _FALLBACK_ERRORS:
        return False
    finally:
        store.close()


# -------------------------------------------------------------- reuse snapshot token


def live_snapshot_token(database, run_id: int) -> str | None:
    """A monotonic content token for ``run_id`` from the sidecar, or ``None`` to use the legacy token.

    The token is ``delta:<epoch>:<change_generation>`` read straight from the persisted ``live_token``
    row: ``change_generation`` is the newest generation that recorded an actual change, held across
    unchanged rescans and advanced only on real change, and ``epoch`` is the random key minted at the
    source's first fold. Persisting both — rather than recomputing ``MAX(generation)`` from the change
    rows — is what makes the token survive pruning (which deletes old change rows and would otherwise make
    the token regress) and makes it safe against a rebuilt sidecar reusing the same ``source_id``.

    Returns ``None`` unless the run is the sidecar's validated current generation (durable identity, legacy
    current run, store pointer and revision all agreeing), so a historical run, a sidecar left behind by a
    now-disabled feature, a reused id after a purge, or any un-folded run defers to the legacy derivation.
    Any expected sidecar/OS error also returns ``None`` — the legacy token is always a safe answer.
    """
    if not store_path(database).exists():
        return None
    try:
        store = _open_store(database)
    except _FALLBACK_ERRORS:
        return None
    try:
        validated = _validate_live(store, database, run_id, check_parity=False)
        if validated is None:
            return None
        source_id, _generation = validated
        row = store.conn.execute(
            "SELECT epoch,change_generation FROM live_token WHERE source_id=?", (source_id,)
        ).fetchone()
        if row is None:
            return None
        return f"delta:{row['epoch']}:{int(row['change_generation'])}"
    except _FALLBACK_ERRORS:
        return None
    finally:
        store.close()


def note_fold_error() -> None:
    """Record that a shadow fold was skipped. Called by the scanner's guard; kept here so the counter
    name lives with the integration it describes."""
    counters.count("delta_shadow_fold_errors")
