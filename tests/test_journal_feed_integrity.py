"""Integrity rules for the external, append-only change feed (``ExternalFeedJournal``).

These complement ``test_journal_runtime.py`` by pinning down the ways a feed must *fail closed* to a
full walk when an external producer hands us something we cannot fully trust:

* a final record with no trailing newline (the writer is mid-append);
* an empty or ambiguous (``:``-bearing) volume or epoch identifier;
* a path that is not already a canonical, root-relative POSIX path — NUL bytes, Windows
  drive/UNC/backslash forms, ``.``/``..`` components, escapes or non-canonical separators;
* an ambiguous header (a duplicate or empty-keyed field).

And the things a trustworthy feed must still get right:

* a directory that changed repeatedly is reported once, at its latest sequence, and is filtered by
  the cursor at that latest position;
* the root and directories whose names contain spaces are legitimate and preserved verbatim.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from housekeeper.delta.journal import JournalGap
from housekeeper.delta.journal_runtime import (
    _FEED_MAGIC,
    FeedError,
    open_feed_journal,
)
from housekeeper.path_utils import normalize_absolute_path


def _header(root: Path, *, volume: str = "vol-1", epoch: str = "ep1", base: int = 0) -> str:
    root_norm = str(normalize_absolute_path(Path(root)))
    return f"{_FEED_MAGIC} root={root_norm} volume={volume} epoch={epoch} base={base}"


def _write(feed: Path, header: str, body: str, *, trailing_newline: bool = True) -> Path:
    text = header + "\n" + body
    if body and trailing_newline:
        text += "\n"
    if not body and not trailing_newline:
        text = header  # a header with no terminator
    feed.write_text(text)
    return feed


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "drive"
    r.mkdir()
    return r


# ---------------------------------------------------------------- truncated tail


def test_feed_rejects_a_truncated_final_record(root, tmp_path):
    # The last record lacks a trailing newline: the producer is still writing it.
    feed = _write(tmp_path / "feed.txt", _header(root), "1\ta\n2\tb", trailing_newline=False)
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


def test_feed_rejects_a_header_with_no_newline(root, tmp_path):
    feed = (tmp_path / "feed.txt")
    feed.write_text(_header(root))  # header only, no newline -> writer in progress
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


def test_feed_accepts_a_complete_final_record(root, tmp_path):
    feed = _write(tmp_path / "feed.txt", _header(root), "1\ta\n2\tb")
    journal = open_feed_journal(root, feed)
    assert set(journal.changed_directories("ep1:0")) == {"a", "b"}


# ----------------------------------------------------- volume / epoch identifiers


@pytest.mark.parametrize("volume", ["", "vol:bad"])
def test_feed_rejects_invalid_volume(root, tmp_path, volume):
    feed = _write(tmp_path / "feed.txt", _header(root, volume=volume), "1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


@pytest.mark.parametrize("epoch", ["", "ep:bad"])
def test_feed_rejects_invalid_epoch(root, tmp_path, epoch):
    feed = _write(tmp_path / "feed.txt", _header(root, epoch=epoch), "1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


# ------------------------------------------------------------ unsafe feed paths


@pytest.mark.parametrize(
    "bad",
    [
        "a\x00b",  # NUL byte
        "C:/windows",  # drive letter (via ':')
        "a\\b",  # backslash
        "\\\\host\\share",  # UNC
        "a/./b",  # '.' component
        "a/../b",  # parent escape
        "..",  # bare escape
        "/abs",  # absolute
        "a//b",  # empty component
        "a/",  # trailing slash
        "/",  # root slash
    ],
)
def test_feed_rejects_unsafe_or_noncanonical_paths(root, tmp_path, bad):
    feed = _write(tmp_path / "feed.txt", _header(root), f"1\t{bad}\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


# ----------------------------------------------------------- header ambiguity


def test_feed_rejects_a_duplicate_header_field(root, tmp_path):
    header = _header(root) + " volume=vol-2"  # a second, conflicting volume
    feed = _write(tmp_path / "feed.txt", header, "1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


def test_feed_rejects_an_empty_keyed_header_field(root, tmp_path):
    header = _header(root) + " =orphan"
    feed = _write(tmp_path / "feed.txt", header, "1\ta\n")
    with pytest.raises(FeedError):
        open_feed_journal(root, feed)


# --------------------------------------------------- dedup, root and spaces


def test_feed_keeps_only_the_latest_sequence_per_directory(root, tmp_path):
    body = "1\ta\n2\tb\n3\ta\n"  # "a" changed at 1 and again at 3
    feed = _write(tmp_path / "feed.txt", _header(root), body)
    journal = open_feed_journal(root, feed)

    # A cursor between the two "a" records still reports "a" once, at its latest position.
    assert set(journal.changed_directories("ep1:2")) == {"a"}
    # A cursor at the latest "a" record no longer reports it.
    assert set(journal.changed_directories("ep1:3")) == set()
    assert set(journal.changed_directories("ep1:0")) == {"a", "b"}


def test_feed_allows_root_events(root, tmp_path):
    body = "1\t\n2\t.\n"  # both the empty field and "." name the root
    feed = _write(tmp_path / "feed.txt", _header(root), body)
    journal = open_feed_journal(root, feed)
    assert set(journal.changed_directories("ep1:0")) == {""}


def test_feed_preserves_paths_with_spaces(root, tmp_path):
    body = "1\tmy dir\n2\tmy dir/sub folder\n3\t   \n"  # a space-only name is a real directory
    feed = _write(tmp_path / "feed.txt", _header(root), body)
    journal = open_feed_journal(root, feed)
    assert set(journal.changed_directories("ep1:0")) == {"my dir", "my dir/sub folder", "   "}


def test_feed_gap_forces_full_walk_via_journal_gap(root, tmp_path):
    feed = _write(tmp_path / "feed.txt", _header(root, base=5), "6\ta\n7\tb\n")
    journal = open_feed_journal(root, feed)
    with pytest.raises(JournalGap):
        list(journal.changed_directories("ep1:3"))  # before the retained base
