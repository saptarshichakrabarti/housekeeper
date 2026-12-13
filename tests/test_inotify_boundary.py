"""Boundary tests for :class:`housekeeper.delta.linux_journal.InotifyJournal`.

Verifies that:
* nested edits report only directly affected directories without falsely marking ``""`` (root) or
  unrelated siblings, while genuine root-level edits still mark ``""``;
* immediate cursor capture and change lookup perform a synchronized nonblocking drain so back-to-back
  writes and scans never race the background reader (zero sleeps);
* ``IN_IGNORED`` (unexpected or root), overflow, unmount, reset/out-of-range cursors, and session
  changes all fail closed to :class:`JournalGap`.
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

import pytest

from housekeeper.core import counters
from housekeeper.delta.journal import (
    JournalGap,
    directories_to_visit,
    encode_cursor,
    split_cursor,
)
from housekeeper.delta.journal_runtime import FEED_ENV_VAR, close_all
from housekeeper.delta.linux_journal import (
    IN_IGNORED,
    IN_Q_OVERFLOW,
    IN_UNMOUNT,
    InotifyJournal,
)
from housekeeper.scanner import DriveScanner

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="inotify is Linux-only"
)


@pytest.fixture(autouse=True)
def _cleanup_journals():
    yield
    close_all()


def _nested_tree(root: Path) -> Path:
    (root / "a" / "nested").mkdir(parents=True)
    (root / "a" / "nested" / "target.txt").write_text("initial", encoding="utf-8")
    (root / "a" / "sibling").mkdir(parents=True)
    (root / "a" / "sibling" / "untouched.txt").write_text("sibling", encoding="utf-8")
    (root / "b" / "nested").mkdir(parents=True)
    (root / "b" / "nested" / "other.txt").write_text("other", encoding="utf-8")
    (root / "top.txt").write_text("root-level", encoding="utf-8")
    return root


@linux_only
def test_immediate_nested_file_rewrite_reports_only_affected_dir_no_sleep(tmp_path: Path) -> None:
    root = _nested_tree(tmp_path / "drive")
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        (root / "a" / "nested" / "target.txt").write_text("rewritten content", encoding="utf-8")

        # Immediate lookup with no sleep: synchronized nonblocking drain must see the edit.
        dirs = set(journal.changed_directories(cursor))
        assert dirs == {"a/nested"}
        assert "" not in dirs
        assert "a" not in dirs
        assert "a/sibling" not in dirs
        assert "b" not in dirs
        assert "b/nested" not in dirs

        # Immediate cursor capture drains and advances past the rewrite.
        next_cursor = journal.current_cursor()
        assert set(journal.changed_directories(next_cursor)) == set()


@linux_only
def test_immediate_nested_rewrite_drives_narrowed_scanner_no_sleep(
    config, database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(FEED_ENV_VAR, raising=False)
    config.section("incremental")["journal_enabled"] = True
    root = _nested_tree(tmp_path / "drive")

    scanner = DriveScanner(database, config)
    scanner.scan(root)

    # Immediately rewrite a nested file and rescan with zero sleep.
    (root / "a" / "nested" / "target.txt").write_text(
        "rewritten-and-longer-content", encoding="utf-8"
    )
    with counters.recording() as second_counts:
        scanner.scan(root)
    assert second_counts["journal_narrowed_scans"] == 1
    # Only a/nested and its single file are stat-ed; untouched siblings are copied forward.
    assert second_counts["stat_calls"] <= 3

    changes = {
        row["relative_path"]: row["change_status"]
        for row in database.fetch_all(
            "SELECT relative_path, change_status FROM scan_entry_changes WHERE scan_run_id=?",
            (scanner.last_run_id,),
        )
    }
    assert changes["a/nested/target.txt"] == "CONTENT_POSSIBLY_CHANGED"
    assert changes["a/sibling/untouched.txt"] == "UNCHANGED"
    assert changes["b/nested/other.txt"] == "UNCHANGED"

    # Immediate third scan with no further edits copies forward with zero stats.
    with counters.recording() as third_counts:
        scanner.scan(root)
    assert third_counts["journal_narrowed_scans"] == 1
    assert third_counts["stat_calls"] == 0


@linux_only
def test_real_root_edit_marks_root(tmp_path: Path) -> None:
    root = _nested_tree(tmp_path / "drive")
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        (root / "top.txt").write_text("root edited", encoding="utf-8")

        dirs = set(journal.changed_directories(cursor))
        assert "" in dirs
        assert "a/nested" not in dirs
        assert "b/nested" not in dirs


@linux_only
def test_back_to_back_immediate_rewrites_never_race_drain(tmp_path: Path) -> None:
    root = _nested_tree(tmp_path / "drive")
    with closing(InotifyJournal(root)) as journal:
        for i in range(20):
            cursor = journal.current_cursor()
            if i % 2 == 0:
                (root / "a" / "nested" / "target.txt").write_text(f"a-{i}", encoding="utf-8")
                expected = {"a/nested"}
            else:
                (root / "b" / "nested" / "other.txt").write_text(f"b-{i}", encoding="utf-8")
                expected = {"b/nested"}
            dirs = set(journal.changed_directories(cursor))
            assert dirs == expected


@linux_only
def test_in_ignored_guards_root_and_unexpected_removal_but_allows_subdir_delete(
    tmp_path: Path,
) -> None:
    root = _nested_tree(tmp_path / "drive")

    # 1. IN_IGNORED on the root watch fails closed.
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        root_wd = journal._rel_to_wd[""]
        with journal._lock:
            journal._handle(root_wd, IN_IGNORED, "")
        with pytest.raises(JournalGap):
            list(journal.changed_directories(cursor))

    # 2. Unexpected IN_IGNORED on a live non-root watch (no prior IN_DELETE_SELF) fails closed.
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        nested_wd = journal._rel_to_wd["a/nested"]
        with journal._lock:
            journal._handle(nested_wd, IN_IGNORED, "")
        with pytest.raises(JournalGap):
            list(journal.changed_directories(cursor))

    # 3. IN_IGNORED for an unknown watch descriptor fails closed.
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        with journal._lock:
            journal._handle(999_999, IN_IGNORED, "")
        with pytest.raises(JournalGap):
            list(journal.changed_directories(cursor))

    # 4. Genuine deletion of a non-root directory (IN_DELETE_SELF + IN_IGNORED) stays healthy
    #    and reports its parent without falsely marking root.
    ephemeral = root / "a" / "ephemeral"
    ephemeral.mkdir()
    with closing(InotifyJournal(root)) as journal:
        cursor = journal.current_cursor()
        ephemeral.rmdir()
        dirs = set(journal.changed_directories(cursor))
        assert "a" in dirs
        assert "" not in dirs
        assert "b" not in dirs


@linux_only
def test_overflow_unmount_reset_and_session_change_raise_gap(tmp_path: Path) -> None:
    root = _nested_tree(tmp_path / "drive")

    # Overflow
    with closing(InotifyJournal(root)) as journal:
        volume = journal.volume_id()
        cursor = journal.current_cursor()
        with journal._lock:
            journal._handle(-1, IN_Q_OVERFLOW, "")
        with pytest.raises(JournalGap):
            list(journal.changed_directories(cursor))
        assert directories_to_visit(journal, volume, cursor, full_verification=False) is None

    # Unmount
    with closing(InotifyJournal(root)) as journal:
        volume = journal.volume_id()
        cursor = journal.current_cursor()
        with journal._lock:
            journal._handle(0, IN_UNMOUNT, "")
        with pytest.raises(JournalGap):
            list(journal.changed_directories(cursor))
        assert directories_to_visit(journal, volume, cursor, full_verification=False) is None

    # Reset / out-of-range cursor (negative or ahead of current sequence)
    with closing(InotifyJournal(root)) as journal:
        token, pos = split_cursor(journal.current_cursor())
        with pytest.raises(JournalGap):
            list(journal.changed_directories(encode_cursor(token, -1)))
        with pytest.raises(JournalGap):
            list(journal.changed_directories(encode_cursor(token, pos + 1)))

    # Session change (cursor minted by a prior session on the same root)
    with closing(InotifyJournal(root)) as first:
        old_cursor = first.current_cursor()
    with closing(InotifyJournal(root)) as second:
        volume = second.volume_id()
        with pytest.raises(JournalGap):
            list(second.changed_directories(old_cursor))
        assert directories_to_visit(second, volume, old_cursor, full_verification=False) is None
