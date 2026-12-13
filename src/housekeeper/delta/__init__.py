"""Opt-in change-proportional inventory sidecar (PR 6) and journal-assisted narrowing.

The legacy scanner always writes a full snapshot into ``filesystem_entries``, which remains
authoritative by default (there is no default cutover). When ``incremental.delta_enabled`` is
explicitly set to ``true``, completed scans are additionally folded after commit into a separate
per-workspace SQLite sidecar (``<database>.delta``) via :mod:`.live` so unchanged rescans write
no new entry memberships or versions.

Key modules:

* :mod:`.store` and :mod:`.walk` — generation staging, atomic promotion, set-based folding,
  dirty-work tracking, pruning, crash recovery (:meth:`DeltaStore.recover`), and rollback
  (:meth:`DeltaStore.rollback_to`), plus directory rename edges in :mod:`.edges`.
* :mod:`.live` — fail-closed integration for the current latest generation (:func:`live_generation`,
  :func:`iter_live_entries`, :func:`live_snapshot_token`, :func:`verify_parity`). Reads validate
  run completion, current-run status, durable run identity, a random legacy fold marker, sidecar
  pointer/revision, subtree completeness, and parity digest, falling back to legacy
  ``filesystem_entries`` on any doubt or when ``incremental.delta_enabled`` is ``false``.
* :mod:`.journal`, :mod:`.journal_scan`, :mod:`.journal_runtime`, and :mod:`.linux_journal` —
  opt-in directory narrowing (``incremental.journal_enabled``). Narrowing never skips verification
  and always falls back to a full metadata walk on any gap, config change, resume,
  ``--force-rehash``, process restart (for in-process Linux ``inotify``), or untrusted external
  ``HKFEED1`` feed.
"""

from .journal import ChangeJournal, JournalGap, NullJournal
from .store import DeltaStore, GenerationResult
from .walk import delta_scan

__all__ = [
    "ChangeJournal",
    "DeltaStore",
    "GenerationResult",
    "JournalGap",
    "NullJournal",
    "delta_scan",
]
