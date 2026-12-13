"""Filesystem change-journal adapter interface (USN journal, fanotify, FSEvents, ...).

No adapter ships. The interface exists so one can be added without touching the walk, and so the
fallback rule is written down and tested: any doubt about the journal means a full metadata walk.
A journal only ever *narrows which directories are visited*; it never authorises skipping
verification, and explicit full verification ignores it entirely.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol


class JournalGap(Exception):
    """The journal cannot account for everything since the stored cursor (reset, wrap, remount)."""


@dataclass(frozen=True)
class JournalCapabilities:
    durable_volume_id: bool
    reports_directories: bool


class ChangeJournal(Protocol):
    capabilities: JournalCapabilities

    def volume_id(self) -> str | None:
        """A durable identifier of the volume the journal describes."""

    def current_cursor(self) -> str:
        """Position to store after a verified full walk."""

    def changed_directories(self, cursor: str) -> Iterable[str]:
        """Relative paths of directories with changes since ``cursor``.

        Raises ``JournalGap`` when the journal cannot vouch for the whole interval.
        """


class NullJournal:
    """No journal: every scan is a full metadata walk."""

    capabilities = JournalCapabilities(durable_volume_id=False, reports_directories=False)

    def volume_id(self) -> str | None:
        return None

    def current_cursor(self) -> str:
        return ""

    def changed_directories(self, cursor: str) -> Iterable[str]:
        raise JournalGap("no journal available")


def directories_to_visit(
    journal: ChangeJournal | None,
    stored_volume: str | None,
    cursor: str | None,
    *,
    full_verification: bool,
) -> set[str] | None:
    """The directories a journal-assisted walk may restrict itself to, or ``None`` for a full walk.

    Falls back to ``None`` on explicit full verification, a missing journal or cursor, a volume
    identity that is absent or different, or any ``JournalGap``.
    """
    if full_verification or journal is None or not cursor:
        return None
    current = journal.volume_id()
    if not current or current != stored_volume:
        return None
    try:
        return set(journal.changed_directories(cursor))
    except JournalGap:
        return None


# --------------------------------------------------------------------------- cursors
#
# A cursor is an opaque ``"<namespace>:<position>"`` string. The namespace fences a cursor to the
# journal that minted it: an in-process inotify session uses a random per-session token (so a cursor
# from a previous process no longer matches and forces a full walk), and a persistent change-feed
# uses the feed's epoch (so a feed reset forces a full walk). The position is a monotonic integer the
# journal understands. Both adapters round-trip through the helpers below so the parsing rule — fail
# closed on anything malformed — lives in one place.

CURSOR_SEPARATOR = ":"


def new_session_token() -> str:
    """A fresh, unguessable namespace for a journal session.

    Every running journal session mints one at start-up. Because it is never persisted on its own, a
    cursor minted under one token is meaningless under any other, so a process restart (new token)
    cannot be mistaken for continuous coverage: the stored cursor fails to match and the next scan is
    a full walk.
    """
    return secrets.token_hex(8)


def encode_cursor(namespace: str, position: int) -> str:
    """Compose a cursor. ``namespace`` must not contain the separator (tokens are hex, epochs are checked)."""
    if CURSOR_SEPARATOR in namespace:
        raise ValueError(f"cursor namespace may not contain {CURSOR_SEPARATOR!r}: {namespace!r}")
    return f"{namespace}{CURSOR_SEPARATOR}{position}"


def split_cursor(cursor: str) -> tuple[str, int]:
    """Split ``"<namespace>:<position>"``; raise ``JournalGap`` on anything unparseable.

    A cursor we cannot read is a cursor we cannot trust, so it fails closed to a full walk rather than
    being silently treated as position zero. The namespace is taken up to the *last* separator so a
    namespace is recovered even if a future position format ever grew one.
    """
    if not cursor or CURSOR_SEPARATOR not in cursor:
        raise JournalGap(f"unparseable journal cursor: {cursor!r}")
    namespace, _, position = cursor.rpartition(CURSOR_SEPARATOR)
    if not namespace:
        raise JournalGap(f"journal cursor has no namespace: {cursor!r}")
    try:
        return namespace, int(position)
    except ValueError as exc:
        raise JournalGap(f"unparseable journal cursor position: {cursor!r}") from exc
