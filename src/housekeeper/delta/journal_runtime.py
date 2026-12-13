"""Process-lifetime management of change journals, and a persistent external change-feed adapter.

:func:`get_journal` is the one entry point a scanner needs. It returns a :class:`ChangeJournal` for a
root and keeps one live session per root for the life of the process, so repeated scans share the same
continuous coverage. On Linux that is a recursive ``inotify`` session (see :mod:`.linux_journal`);
everywhere else, or if a session cannot be started, it is a :class:`NullJournal` (every scan is a full
walk). An optional persistent change feed, when configured and valid, is preferred because — unlike
``inotify`` — it can account for changes that happened while no process was running.

Cursor storage (for the scanner / integrator)
----------------------------------------------
The shadow store already carries a ``journal_cursor`` column and a ``volume_json`` blob on
``delta_source``; persist the journal's identity and position there, per source:

* ``volume_id()`` captured at scan time (store it, e.g. as ``volume_json['journal_volume']``), and
* a cursor from ``current_cursor()`` captured **before** the walk begins, written to ``journal_cursor``
  only after the walk has completed and been verified.

On the next scan, read both back and pass them through
:func:`housekeeper.delta.journal.directories_to_visit`::

    journal = get_journal(root)
    stored_volume = source["volume_json"].get("journal_volume")
    stored_cursor = source["journal_cursor"]
    before = journal.current_cursor()            # capture BEFORE walking
    narrowed = directories_to_visit(
        journal, stored_volume, stored_cursor, full_verification=opts.full
    )
    # narrowed is None  -> full metadata walk (also records the fresh volume/cursor)
    # narrowed is a set -> re-enumerate only those directories (plus a full walk is always allowed)
    # ... run the walk ...  then, only if it completed and verified:
    store_cursor(before); store_volume(journal.volume_id())

Capturing the cursor before the walk guarantees a change that races the walk is re-reported next scan
rather than lost. ``directories_to_visit`` already falls back to a full walk on an explicit
``full_verification``, a missing journal or cursor, a volume mismatch, or any :class:`JournalGap`.
"""

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ..path_utils import normalize_absolute_path
from .journal import (
    ChangeJournal,
    JournalCapabilities,
    JournalGap,
    NullJournal,
    encode_cursor,
    split_cursor,
)

#: Environment variable naming a persistent change feed to prefer when ``get_journal`` is not given an
#: explicit ``feed_path``. A feed that fails to validate (or names a different root) is ignored and the
#: factory falls back to an in-process session.
FEED_ENV_VAR = "HOUSEKEEPER_CHANGE_FEED"

_FEED_MAGIC = "HKFEED1"

_LOG = logging.getLogger(__name__)

_lock = threading.Lock()
_sessions: dict[str, ChangeJournal] = {}
_atexit_registered = False


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


# =========================================================================== factory


def get_journal(root: Path | str, *, feed_path: Path | str | None = None) -> ChangeJournal:
    """Return the change journal to use for ``root``.

    Preference order: a valid persistent change feed (``feed_path`` or the ``HOUSEKEEPER_CHANGE_FEED``
    environment variable) if one applies to this root; otherwise a running ``housekeeper watch``
    daemon serving this root over its user-private socket (shared, cross-process ``inotify``
    coverage); otherwise, on Linux, a shared process-lifetime in-process ``inotify`` session;
    otherwise a :class:`NullJournal`. Never raises: any failure degrades to a journal that forces a
    full walk.
    """
    normalized = normalize_absolute_path(Path(root))

    # The feed is matched against the lexically normalized root (as an external producer would name
    # it); the inotify session is keyed by the real path so watches follow a symlinked root.
    feed = feed_path if feed_path is not None else _feed_from_env()
    if feed is not None:
        feed_journal = _try_external_feed(normalized, feed)
        if feed_journal is not None:
            return feed_journal

    # A foreground `housekeeper watch ROOT` daemon, if one is running for this root, lets this process
    # share its live inotify coverage instead of starting a second session. Discovery is best-effort
    # and verified (it confirms the daemon serves exactly this resolved root); anything unreachable or
    # mismatched falls through to an in-process session.
    daemon_journal = _try_watch_daemon(normalized)
    if daemon_journal is not None:
        return daemon_journal

    if not _is_linux():
        return NullJournal()
    return _inotify_session(Path(os.path.realpath(normalized)))


def _try_watch_daemon(normalized: Path) -> ChangeJournal | None:
    try:
        from .watch import discover

        return discover(normalized)
    except Exception:  # noqa: BLE001 - discovery is a best-effort optimisation; never let it break get_journal
        _LOG.debug("watch-daemon discovery failed", exc_info=True)
        return None


def _feed_from_env() -> Path | None:
    value = os.environ.get(FEED_ENV_VAR)
    return Path(value) if value else None


def _try_external_feed(root: Path, feed_path: Path | str) -> ChangeJournal | None:
    try:
        return open_feed_journal(root, feed_path)
    except FeedError:
        return None


def _inotify_session(resolved: Path) -> ChangeJournal:
    key = str(resolved)
    with _lock:
        existing = _sessions.get(key)
        if existing is not None and not existing.closed:  # type: ignore[attr-defined]
            return existing
        try:
            from .linux_journal import InotifyJournal

            journal: ChangeJournal = InotifyJournal(resolved)
        except OSError:
            # inotify unavailable (e.g. the per-user instance limit) -> full walks via NullJournal.
            return NullJournal()
        _sessions[key] = journal
        _ensure_atexit()
        return journal


# ========================================================================= lifecycle


def _ensure_atexit() -> None:
    global _atexit_registered
    if not _atexit_registered:
        atexit.register(close_all)
        _atexit_registered = True


def close_journal(root: Path | str) -> None:
    """Stop and forget the cached session for ``root`` (if any)."""
    key = str(Path(os.path.realpath(normalize_absolute_path(Path(root)))))
    with _lock:
        journal = _sessions.pop(key, None)
    if journal is not None:
        _close_quietly(journal)


def close_all() -> None:
    """Stop and forget every cached session. Registered to run at interpreter exit."""
    with _lock:
        journals = list(_sessions.values())
        _sessions.clear()
    for journal in journals:
        _close_quietly(journal)


def _close_quietly(journal: ChangeJournal) -> None:
    close = getattr(journal, "close", None)
    if callable(close):
        try:
            close()
        except (OSError, RuntimeError, ValueError):
            # Tearing down a cached journal session: releasing an inotify/file descriptor can only
            # fail in ways that no longer matter once the session is being discarded. Note and move on.
            _LOG.debug("change journal close failed during teardown", exc_info=True)


# ================================================================ persistent feed


class FeedError(Exception):
    """A change feed could not be read, parsed or trusted. Callers fall back to a full walk."""


@dataclass(frozen=True)
class _FeedHeader:
    volume: str
    epoch: str
    base_seq: int


def _safe_feed_rel(raw: str) -> str:
    """Validate one feed path, returning a ``/``-separated relative path (``""`` for the root).

    A feed is an external input, so the raw field is applied to the tree *verbatim* — its exact
    whitespace is preserved (a directory may legitimately be named ``"my dir"`` or even ``" "``) — but
    anything that could reach outside the root or is not already in canonical ``/``-separated relative
    form is rejected outright rather than normalised:

    * a NUL byte (a truncation/injection marker that no real path component contains);
    * a Windows drive, UNC or backslash form (``C:\\``, ``\\\\host``, any ``\\`` or ``:``);
    * an absolute path (leading ``/``);
    * a ``..`` parent-directory escape, a ``.`` component, or an empty component (a leading, trailing
      or doubled ``/``) — i.e. any non-canonical relative form.

    The whole field being ``""`` or ``.`` names the root.
    """
    rel = raw
    if "\x00" in rel:
        raise FeedError(f"feed path contains a NUL byte: {rel!r}")
    if "\\" in rel:
        raise FeedError(f"feed contains a backslash (drive/UNC path): {rel!r}")
    if ":" in rel:
        raise FeedError(f"feed contains a drive-letter separator: {rel!r}")
    if rel in ("", "."):
        return ""
    if rel.startswith("/"):
        raise FeedError(f"feed contains an absolute path: {rel!r}")
    parts = rel.split("/")
    if any(part == ".." for part in parts):
        raise FeedError(f"feed contains a parent-directory escape: {rel!r}")
    if any(part == "." for part in parts):
        raise FeedError(f"feed contains a non-canonical '.' component: {rel!r}")
    if any(part == "" for part in parts):
        raise FeedError(f"feed path has an empty component: {rel!r}")
    return rel


def _parse_header(line: str, root_norm: str) -> _FeedHeader:
    parts = line.split()
    if not parts or parts[0] != _FEED_MAGIC:
        raise FeedError("not an HKFEED1 change feed")
    fields: dict[str, str] = {}
    for token in parts[1:]:
        key, separator, value = token.partition("=")
        if not separator or not key:
            raise FeedError(f"malformed header field: {token!r}")
        if key in fields:
            # A repeated key is ambiguous: we cannot tell which value the producer meant.
            raise FeedError(f"duplicate header field: {key!r}")
        fields[key] = value
    for required in ("root", "volume", "epoch", "base"):
        if required not in fields:
            raise FeedError(f"feed header is missing {required!r}")
    if fields["root"] != root_norm:
        raise FeedError("feed header names a different root")
    volume = fields["volume"]
    if not volume or ":" in volume:
        # The volume id is round-tripped through cursor/volume storage; reject an empty or
        # ambiguous identifier rather than trust a feed that cannot name its own volume.
        raise FeedError(f"invalid feed volume: {volume!r}")
    epoch = fields["epoch"]
    if not epoch or ":" in epoch:
        raise FeedError(f"invalid feed epoch: {epoch!r}")
    try:
        base = int(fields["base"])
    except ValueError as exc:
        raise FeedError(f"invalid feed base sequence: {fields['base']!r}") from exc
    return _FeedHeader(volume=volume, epoch=epoch, base_seq=base)


def _parse_feed(root: Path, feed_path: Path) -> tuple[_FeedHeader, dict[str, int], int]:
    """Read and validate a feed. Returns ``(header, latest, max_seq)`` or raises :class:`FeedError`.

    Records must be *contiguous*: the first sequence is ``base + 1`` and each later one is exactly one
    more than the last. A break means the producer dropped a record, which is a gap we cannot see
    across — so it is rejected and the caller does a full walk.

    The feed is append-only, so the whole file must end with a newline: a dangling final line with no
    terminator is a record the writer is still appending, and reading it would risk acting on a
    half-written path. Such a truncated tail is rejected so the caller falls back to a full walk until
    the producer completes the record.

    Duplicate directory records are collapsed: ``latest`` maps each relative directory to the *highest*
    sequence at which it appeared, so a single ``changed_directories`` comparison against the cursor
    reports a directory exactly once, at its most recent position.
    """
    root_norm = str(normalize_absolute_path(root))
    try:
        with open(feed_path, encoding="utf-8") as handle:
            content = handle.read()
    except FileNotFoundError as exc:
        raise FeedError(f"feed not found: {feed_path}") from exc
    except OSError as exc:
        raise FeedError(f"cannot read feed {feed_path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise FeedError(f"feed is not valid UTF-8: {exc}") from exc

    if content == "":
        raise FeedError("feed is empty")
    if not content.endswith("\n"):
        raise FeedError("feed ends with a truncated record (writer in progress)")

    lines = content.split("\n")
    lines.pop()  # the final element is the empty string after the trailing newline
    header = _parse_header(lines[0], root_norm)

    latest: dict[str, int] = {}
    expected = header.base_seq
    max_seq = header.base_seq
    for line in lines[1:]:
        if line == "":
            continue
        seq_text, tab, rel_raw = line.partition("\t")
        if not tab:
            raise FeedError(f"feed record has no tab separator: {line!r}")
        try:
            seq = int(seq_text)
        except ValueError as exc:
            raise FeedError(f"feed record sequence is not an integer: {seq_text!r}") from exc
        expected += 1
        if seq != expected:
            raise FeedError(f"non-contiguous feed at {seq} (expected {expected})")
        rel = _safe_feed_rel(rel_raw)
        latest[rel] = seq  # a later record for the same directory supersedes any earlier one
        max_seq = seq
    return header, latest, max_seq


def open_feed_journal(root: Path | str, feed_path: Path | str) -> ExternalFeedJournal:
    """Validate ``feed_path`` against ``root`` and return a reader, or raise :class:`FeedError`."""
    root_path = Path(root)
    path = Path(feed_path)
    header, latest, max_seq = _parse_feed(root_path, path)
    return ExternalFeedJournal(root_path, path, header, latest, max_seq)


class ExternalFeedJournal:
    """A change journal backed by a persistent, append-only change feed produced by an external agent.

    Unlike the in-process ``inotify`` session, the feed survives a restart, so it can account for
    changes that happened while the tool was not running — *provided* it can prove continuity. It is
    read in full and validated at construction (a fresh reader per scan), and every doubt fails closed
    to a :class:`JournalGap`:

    * the cursor was minted under a different feed epoch (the producer reset or rotated identity);
    * the cursor sits before the feed's retained base (the feed was truncated past it);
    * the records are not contiguous (a record was dropped);
    * a path in the feed is unsafe (absolute, ``..`` escape);
    * the header names a different root or is malformed.

    Feed format (text, UTF-8, append-only)::

        HKFEED1 root=<abs-root> volume=<volume-id> epoch=<token> base=<n>
        <n+1>\\t<relative/dir>
        <n+2>\\t<relative/dir>
        ...

    ``base`` is the sequence just before the earliest retained record; on rotation the producer raises
    it. Sequences are consecutive. The relative directory is ``""`` (or ``.``) for the root.
    """

    capabilities = JournalCapabilities(durable_volume_id=True, reports_directories=True)

    def __init__(
        self,
        root: Path | str,
        feed_path: Path | str,
        header: _FeedHeader,
        latest: dict[str, int],
        max_seq: int,
    ):
        self._root = normalize_absolute_path(Path(root))
        self._feed_path = Path(feed_path)
        self._header = header
        self._latest = latest
        self._max_seq = max_seq

    @property
    def closed(self) -> bool:
        return False

    def close(self) -> None:
        """A feed reader owns no resources; present so callers can treat every journal alike."""

    def volume_id(self) -> str | None:
        return self._header.volume

    def current_cursor(self) -> str:
        return encode_cursor(self._header.epoch, self._max_seq)

    def changed_directories(self, cursor: str) -> Iterable[str]:
        namespace, position = split_cursor(cursor)
        if namespace != self._header.epoch:
            raise JournalGap("cursor was minted under a different feed epoch")
        if position < self._header.base_seq:
            raise JournalGap("feed was truncated past the cursor; its interval cannot be covered")
        if position > self._max_seq:
            raise JournalGap("cursor is ahead of the feed")
        return {rel for rel, seq in self._latest.items() if seq > position}
