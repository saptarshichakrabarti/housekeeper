"""Change-journal adapters: the real Linux inotify session, the persistent change-feed, and the
fail-closed rule that any doubt means a full metadata walk.

These cover the properties the journal must hold to be trustworthy as a scan optimisation:

* real inotify events narrow a scan to the directories that actually changed, and only those;
* a cursor is fenced to its session, so a restart (a foreign cursor) forces a full walk;
* every loss of confidence — a dropped-event overflow, an unmount, a directory move, an unparseable
  or ahead-of-the-journal cursor — surfaces as ``JournalGap`` (and ``directories_to_visit`` turns that
  into ``None`` = full walk), and explicit full verification ignores the journal entirely;
* the persistent feed yields cross-restart coverage only while it can prove continuity (epoch,
  retained base, contiguity, safe paths), and refuses otherwise.

The inotify cases use genuine filesystem events; overflow and unmount are injected through the event
handler because they cannot be produced without special conditions or privilege.
"""

from __future__ import annotations

import os
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from housekeeper.delta import journal_runtime
from housekeeper.delta.journal import (
    JournalGap,
    NullJournal,
    directories_to_visit,
    encode_cursor,
    new_session_token,
    split_cursor,
)
from housekeeper.delta.journal_runtime import (
    _FEED_MAGIC,
    FEED_ENV_VAR,
    ExternalFeedJournal,
    FeedError,
    close_all,
    get_journal,
    open_feed_journal,
)
from housekeeper.path_utils import normalize_absolute_path

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="inotify is Linux-only"
)

# --------------------------------------------------------------------------- helpers


def _tree(root: Path) -> Path:
    (root / "a").mkdir(parents=True)
    (root / "a" / "f1.txt").write_text("one")
    (root / "a" / "f2.txt").write_text("two")
    (root / "b").mkdir()
    (root / "b" / "f3.txt").write_text("three")
    return root


def _inotify(root: Path):
    from housekeeper.delta.linux_journal import InotifyJournal

    return InotifyJournal(root)


def _wait_for_dir(journal, cursor, expected: set[str], timeout: float = 5.0) -> set[str]:
    """Poll until every directory in ``expected`` has been reported since ``cursor`` (or timeout)."""
    deadline = time.monotonic() + timeout
    dirs: set[str] = set()
    while time.monotonic() < deadline:
        dirs = set(journal.changed_directories(cursor))
        if expected <= dirs:
            return dirs
        time.sleep(0.02)
    return dirs


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _settle(journal, quiet: float = 0.3, timeout: float = 3.0) -> str:
    """Return the cursor once the reader has been idle for ``quiet`` seconds (events stop arriving)."""
    last = journal.current_cursor()
    stable_since = time.monotonic()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.05)
        now = journal.current_cursor()
        if now != last:
            last, stable_since = now, time.monotonic()
        elif time.monotonic() - stable_since > quiet:
            break
    return last


def _raises_gap(journal, cursor) -> bool:
    try:
        list(journal.changed_directories(cursor))
        return False
    except JournalGap:
        return True


def _feed_text(root: Path, volume: str, epoch: str, base: int, records) -> str:
    root_norm = str(normalize_absolute_path(Path(root)))
    lines = [f"{_FEED_MAGIC} root={root_norm} volume={volume} epoch={epoch} base={base}"]
    lines.extend(f"{seq}\t{rel}" for seq, rel in records)
    return "\n".join(lines) + "\n"


@pytest.fixture(autouse=True)
def _close_sessions():
    yield
    close_all()


# ----------------------------------------------------------------- cursor plumbing


def test_cursor_round_trips_and_fails_closed():
    assert split_cursor(encode_cursor("tok", 5)) == ("tok", 5)
    for bad in ("", "nocolon", "tok:notint", ":5"):
        with pytest.raises(JournalGap):
            split_cursor(bad)
    with pytest.raises(ValueError):
        encode_cursor("has:colon", 1)


def test_session_tokens_are_distinct():
    assert new_session_token() != new_session_token()


def test_directories_to_visit_fallbacks_to_full_walk():
    # No journal, or no cursor, or a NullJournal (no volume, always a gap): all mean a full walk.
    assert directories_to_visit(None, "v", "c", full_verification=False) is None
    null = NullJournal()
    assert directories_to_visit(null, "v", "", full_verification=False) is None
    assert directories_to_visit(null, "v", "c", full_verification=False) is None
    assert directories_to_visit(null, "v", "c", full_verification=True) is None


# ------------------------------------------------------------- inotify real events


@linux_only
def test_inotify_reports_the_directory_of_a_modified_file(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        (root / "a" / "f1.txt").write_text("one changed")
        dirs = _wait_for_dir(journal, cursor, {"a"})
        assert "a" in dirs
        # A change in "a" does not implicate the untouched sibling "b".
        assert "b" not in dirs


@linux_only
def test_inotify_reports_a_freshly_created_subtree(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        deeper = root / "a" / "new" / "deeper"
        deeper.mkdir(parents=True)
        (deeper / "x.txt").write_text("hi")
        dirs = _wait_for_dir(journal, cursor, {"a/new", "a/new/deeper"})
        assert {"a", "a/new", "a/new/deeper"} <= dirs


@linux_only
def test_inotify_narrows_and_forgets_between_cursors(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        first = journal.current_cursor()
        (root / "a" / "f1.txt").write_text("v1")
        _wait_for_dir(journal, first, {"a"})
        second = _settle(journal)
        (root / "b" / "f3.txt").write_text("v2")
        dirs = _wait_for_dir(journal, second, {"b"})
        assert "b" in dirs
        # The earlier change to "a" is behind the second cursor, so it is not re-reported.
        assert "a" not in dirs


@linux_only
def test_inotify_directory_move_forces_a_full_walk(tmp_path):
    root = _tree(tmp_path / "drive")
    (root / "a" / "sub").mkdir()
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        os.rename(root / "a" / "sub", root / "a" / "sub2")
        assert _wait_until(lambda: _raises_gap(journal, cursor))


@linux_only
def test_inotify_cursor_from_another_session_is_a_gap(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        with pytest.raises(JournalGap):
            list(journal.changed_directories(encode_cursor(new_session_token(), 0)))
        with pytest.raises(JournalGap):
            list(journal.changed_directories("not-a-cursor"))


@linux_only
def test_inotify_cursor_ahead_of_journal_is_a_gap(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        token, position = split_cursor(journal.current_cursor())
        with pytest.raises(JournalGap):
            list(journal.changed_directories(encode_cursor(token, position + 10)))


@linux_only
def test_inotify_overflow_is_a_simulated_gap(tmp_path):
    from housekeeper.delta.linux_journal import IN_Q_OVERFLOW

    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        assert not _raises_gap(journal, cursor)
        with journal._lock:  # simulate the kernel dropping events
            journal._handle(-1, IN_Q_OVERFLOW, "")
        assert _raises_gap(journal, cursor)


@linux_only
def test_inotify_unmount_is_a_simulated_gap(tmp_path):
    from housekeeper.delta.linux_journal import IN_UNMOUNT

    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        with journal._lock:
            journal._handle(0, IN_UNMOUNT, "")
        assert _raises_gap(journal, cursor)


@linux_only
def test_full_verification_ignores_a_live_journal(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        cursor = journal.current_cursor()
        (root / "a" / "f1.txt").write_text("changed")
        _wait_for_dir(journal, cursor, {"a"})
        assert directories_to_visit(
            journal, journal.volume_id(), cursor, full_verification=True
        ) is None


@linux_only
def test_directories_to_visit_uses_inotify_end_to_end(tmp_path):
    root = _tree(tmp_path / "drive")
    with closing(_inotify(root)) as journal:
        volume = journal.volume_id()
        cursor = journal.current_cursor()
        (root / "a" / "f1.txt").write_text("changed")
        _wait_for_dir(journal, cursor, {"a"})

        narrowed = directories_to_visit(journal, volume, cursor, full_verification=False)
        assert narrowed is not None and "a" in narrowed
        # A volume that does not match what was stored means a full walk.
        assert directories_to_visit(journal, "dev:0:0:nope", cursor, full_verification=False) is None


@linux_only
def test_volume_id_is_stable_and_absent_for_a_missing_root(tmp_path):
    from housekeeper.delta.linux_journal import durable_volume_id

    volume = durable_volume_id(tmp_path)
    assert volume and volume.startswith("dev:")
    assert durable_volume_id(tmp_path) == volume
    assert durable_volume_id(tmp_path / "does-not-exist") is None


@linux_only
def test_close_stops_the_reader_and_is_idempotent(tmp_path):
    root = _tree(tmp_path / "drive")
    journal = _inotify(root)
    assert journal._thread is not None and journal._thread.is_alive()
    cursor = journal.current_cursor()
    journal.close()
    assert journal.closed
    assert not journal._thread.is_alive()
    journal.close()  # idempotent
    with pytest.raises(JournalGap):
        list(journal.changed_directories(cursor))


@linux_only
def test_get_journal_shares_one_session_per_root(tmp_path):
    root = _tree(tmp_path / "drive")
    first = get_journal(root)
    if isinstance(first, NullJournal):
        pytest.skip("inotify unavailable in this environment")
    second = get_journal(root)
    assert first is second
    close_all()
    assert first.closed
    third = get_journal(root)
    assert third is not first


def test_get_journal_is_null_off_linux(tmp_path, monkeypatch):
    monkeypatch.delenv(FEED_ENV_VAR, raising=False)
    monkeypatch.setattr(journal_runtime, "_is_linux", lambda: False)
    journal = get_journal(tmp_path)
    assert isinstance(journal, NullJournal)
    with pytest.raises(JournalGap):
        list(journal.changed_directories(""))


# ------------------------------------------------------------- persistent feed


def test_feed_reports_changes_beyond_the_cursor(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a"), (2, "a/b"), (3, "")]))
    journal = open_feed_journal(root, feed)
    assert journal.volume_id() == "vol-1"
    assert journal.current_cursor() == "ep1:3"
    assert set(journal.changed_directories("ep1:0")) == {"a", "a/b", ""}
    assert set(journal.changed_directories("ep1:2")) == {""}
    assert set(journal.changed_directories("ep1:3")) == set()


def test_feed_epoch_change_is_a_gap(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a")]))
    journal = open_feed_journal(root, feed)
    with pytest.raises(JournalGap):
        list(journal.changed_directories("ep2:0"))


def test_feed_truncated_past_cursor_is_a_gap(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 5, [(6, "a"), (7, "b")]))
    journal = open_feed_journal(root, feed)
    assert set(journal.changed_directories("ep1:5")) == {"a", "b"}
    with pytest.raises(JournalGap):  # a cursor from before the retained base cannot be covered
        list(journal.changed_directories("ep1:3"))
    with pytest.raises(JournalGap):  # a cursor ahead of the feed is inconsistent
        list(journal.changed_directories("ep1:99"))


def test_feed_rejects_a_gap_in_the_sequence(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a"), (3, "c")]))  # missing 2
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


def test_feed_rejects_unsafe_paths(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    for bad in ("../escape", "/etc/passwd", "a//b"):
        feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, bad)]))
        with pytest.raises(FeedError):
            open_feed_journal(root, feed)


def test_feed_rejects_a_foreign_root_and_bad_header(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(f"{_FEED_MAGIC} root=/somewhere/else volume=v epoch=ep1 base=0\n1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)
    feed.write_text("not a feed header\n1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)
    feed.write_text("")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


def test_feed_directories_to_visit_respects_volume(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a")]))
    journal = open_feed_journal(root, feed)
    assert directories_to_visit(journal, "vol-1", "ep1:0", full_verification=False) == {"a"}
    assert directories_to_visit(journal, "other", "ep1:0", full_verification=False) is None
    assert directories_to_visit(journal, "vol-1", "ep1:0", full_verification=True) is None


def test_get_journal_prefers_a_valid_feed(tmp_path, monkeypatch):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a")]))

    assert isinstance(get_journal(root, feed_path=feed), ExternalFeedJournal)

    monkeypatch.setenv(FEED_ENV_VAR, str(feed))
    assert isinstance(get_journal(root), ExternalFeedJournal)


def test_get_journal_ignores_an_invalid_feed(tmp_path, monkeypatch):
    root = tmp_path / "drive"
    root.mkdir()
    feed = tmp_path / "feed.txt"
    feed.write_text(_feed_text(root, "vol-1", "ep1", 0, [(1, "a"), (3, "c")]))  # non-contiguous
    monkeypatch.delenv(FEED_ENV_VAR, raising=False)
    journal = get_journal(root, feed_path=feed)
    assert not isinstance(journal, ExternalFeedJournal)
