"""Safety and conservative-fallback tests for journal-assisted narrowed rescans."""

from __future__ import annotations

import os
import shutil
import sys
import types
from pathlib import Path

import pytest

from housekeeper.config import load_config
from housekeeper.core import counters
from housekeeper.database import Database
from housekeeper.delta import journal_scan
from housekeeper.delta.journal import JournalCapabilities, JournalGap
from housekeeper.jobs import JobPaused
from housekeeper.models import FileStatRecord
from housekeeper.scanner import DriveScanner


class FakeJournal:
    """Scriptable change journal for safety tests."""

    def __init__(
        self,
        volume: str = "volume-safe",
        *,
        durable_volume_id: bool = True,
        reports_directories: bool = True,
    ) -> None:
        self.capabilities = JournalCapabilities(
            durable_volume_id=durable_volume_id,
            reports_directories=reports_directories,
        )
        self.volume = volume
        self.changes: set[object] = set()
        self.gap = False
        self._cursor = 0
        self.cursor_reads = 0
        self.changed_queries: list[str] = []

    def volume_id(self) -> str | None:
        return self.volume

    def current_cursor(self) -> str:
        self.cursor_reads += 1
        self._cursor += 1
        return f"cursor-{self._cursor}"

    def changed_directories(self, cursor: str):
        self.changed_queries.append(cursor)
        if self.gap:
            raise JournalGap("simulated journal gap")
        return set(self.changes)


def _install_journal(monkeypatch, journal: object) -> None:
    module = types.ModuleType("housekeeper.delta.journal_runtime")
    module.get_journal = lambda root: journal  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.delta.journal_runtime", module)


def _tree(root: Path) -> Path:
    for name in ("A", "B", "C"):
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        for index in range(2):
            (directory / f"f{index}.txt").write_text(f"{name}-{index}", encoding="utf-8")
    return root


def _inventory(database: Database) -> dict[str, tuple]:
    return {
        row["relative_path"]: (
            row["entry_type"],
            row["size_bytes"],
            row["is_hidden"],
            row["is_symlink"],
            row["modified_at_ns"],
        )
        for row in database.fetch_all(
            "SELECT relative_path,entry_type,size_bytes,is_hidden,is_symlink,modified_at_ns "
            "FROM current_entries"
        )
    }


def _full_scan(tmp_path: Path, name: str, root: Path, config_patch=None) -> Database:
    config = load_config(workspace_override=tmp_path / name)
    if config_patch is not None:
        config_patch(config)
    database = Database(config.database_path)
    database.initialize()
    DriveScanner(database, config).scan(root, incremental=False)
    return database


def _cursor_row(database: Database, run_id: int | None):
    if run_id is None:
        return None
    journal_scan.ensure_cursor_table(database)
    return database.fetch_one(
        "SELECT volume_id,cursor,config_hash,root_identity "
        "FROM scan_journal_cursors WHERE scan_run_id=?",
        (run_id,),
    )


@pytest.fixture
def journal(monkeypatch):
    j = FakeJournal()
    _install_journal(monkeypatch, j)
    return j


@pytest.fixture
def enabled(config):
    config.section("incremental")["journal_enabled"] = True
    return config


# ----------------------------------------------------------------- unsafe / escaping paths


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "",
        ".",
        "./A",
        "A/.",
        "..",
        "../outside",
        "A/../B",
        "/etc",
        "/A",
        "A/",
        "A//B",
        "\\etc",
        "A\\B",
        "A\\..\\B",
        "C:/foo",
        "C:\\foo",
        "C:foo",
        "\\\\server\\share",
        "A\x00B",
        ".hidden",
        "A/.hidden",
    ],
)
def test_unsafe_affected_paths_fall_back_to_full_walk(
    enabled, database, journal, tmp_path, unsafe_path
):
    root = _tree(tmp_path / "src")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside-secret", encoding="utf-8")

    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("changed-in-unreported-B", encoding="utf-8")
    journal.changes = {unsafe_path}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    inv = _inventory(database)
    assert not any("outside" in path or "secret.txt" in path for path in inv)
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert inv == _inventory(oracle)
    finally:
        oracle.close()


# ----------------------------------------------------------------- symlink ancestors / targets


def test_symlink_ancestor_never_seeds_outside_root(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "secret.txt").write_text("do-not-index", encoding="utf-8")
    os.symlink(outside, root / "link")

    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"link/sub"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    inv = _inventory(database)
    assert "link/sub" not in inv
    assert "link/sub/secret.txt" not in inv
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert inv == _inventory(oracle)
    finally:
        oracle.close()


def test_symlink_target_falls_back_to_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do-not-index", encoding="utf-8")

    DriveScanner(database, enabled).scan(root)
    shutil.rmtree(root / "A")
    os.symlink(outside, root / "A")
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"A"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    inv = _inventory(database)
    assert "A/secret.txt" not in inv
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert inv == _inventory(oracle)
    finally:
        oracle.close()


# ----------------------------------------------------------------- changed root identity


def test_changed_root_identity_forces_full_walk(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)

    # Replace root at the exact same path so last_mount_path still associates with the old source.
    backup = tmp_path / "src_old"
    root.rename(backup)
    root.mkdir()
    (root / "D").mkdir()
    (root / "D" / "new.txt").write_text("brand-new-root", encoding="utf-8")
    journal.changes = set()  # journal falsely claims nothing changed on same volume

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_symlink_root_never_narrows_or_stores_cursor(enabled, database, journal, tmp_path):
    real_root = _tree(tmp_path / "real_src")
    link_root = tmp_path / "link_src"
    os.symlink(real_root, link_root)

    scanner = DriveScanner(database, enabled)
    scanner.scan(link_root)
    assert _cursor_row(database, scanner.last_run_id) is None

    (real_root / "B" / "f0.txt").write_text("changed", encoding="utf-8")
    journal.changes = set()
    with counters.recording() as counts:
        scanner.scan(link_root)
    assert counts["journal_narrowed_scans"] == 0
    assert _cursor_row(database, scanner.last_run_id) is None


# ----------------------------------------------------------------- excluded & hidden paths


def test_excluded_name_or_path_in_affected_falls_back(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    (root / "ignored_dir").mkdir()
    (root / "ignored_dir" / "nope.txt").write_text("excluded", encoding="utf-8")
    (root / "A" / "skip_sub").mkdir()
    (root / "A" / "skip_sub" / "nope.txt").write_text("excluded", encoding="utf-8")
    enabled.section("scanner")["excluded_names"] = ["ignored_dir"]
    enabled.section("scanner")["excluded_paths"] = ["A/skip_sub"]

    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")

    for bad_affected in ({"ignored_dir"}, {"A/skip_sub"}, {"A/skip_sub/nested"}):
        journal.changes = bad_affected
        with counters.recording() as counts:
            DriveScanner(database, enabled).scan(root)
        assert counts["journal_narrowed_scans"] == 0
        inv = _inventory(database)
        assert "ignored_dir" not in inv
        assert "ignored_dir/nope.txt" not in inv
        assert "A/skip_sub" not in inv
        assert "A/skip_sub/nope.txt" not in inv

    def _patch(cfg) -> None:
        cfg.section("scanner")["excluded_names"] = ["ignored_dir"]
        cfg.section("scanner")["excluded_paths"] = ["A/skip_sub"]

    oracle = _full_scan(tmp_path, "oracle", root, config_patch=_patch)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_hidden_directory_in_affected_falls_back(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "h.txt").write_text("hidden", encoding="utf-8")

    DriveScanner(database, enabled).scan(root)
    (root / ".hidden" / "h.txt").write_text("hidden-updated", encoding="utf-8")
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {".hidden"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


# ----------------------------------------------------------------- mount crossings


def test_mount_crossing_in_affected_falls_back(enabled, database, journal, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"A"}

    real_lstat = os.lstat
    target_a = os.fspath(root / "A")

    def fake_lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        if os.fspath(path) == target_a:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev + 999,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    monkeypatch.setattr(journal_scan.os, "lstat", fake_lstat)
    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0


def test_previous_run_with_cross_mount_entry_forces_full_walk(
    enabled, database, journal, tmp_path
):
    root = _tree(tmp_path / "src")
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)
    prev_run = scanner.last_run_id
    assert prev_run is not None

    # Simulate a previous run that contained an entry on a different device.
    database.execute(
        "UPDATE filesystem_entries SET device_id=device_id+42 "
        "WHERE scan_run_id=? AND relative_path='C'",
        (prev_run,),
    )
    database.connect().commit()

    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"A"}
    with counters.recording() as counts:
        scanner.scan(root)

    assert counts["journal_narrowed_scans"] == 0


# ----------------------------------------------------------------- FAILED dirs & errors


def test_failed_directory_never_stores_cursor(enabled, database, journal, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    real_read = DriveScanner._read_directory
    blocked = root / "B"

    def fail_b(directory: Path, sort_limit: int):
        if directory == blocked:
            raise PermissionError("simulated permission denied")
        return real_read(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(fail_b))
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)

    run_id = scanner.last_run_id
    assert run_id is not None
    failed_rows = database.fetch_one(
        "SELECT COUNT(*) AS n FROM scan_directory_work WHERE scan_run_id=? AND state='FAILED'",
        (run_id,),
    )
    assert failed_rows is not None and failed_rows["n"] == 1
    assert _cursor_row(database, run_id) is None


def test_entry_read_error_never_stores_cursor(enabled, database, journal, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    real_inspect = DriveScanner.inspect_entry

    def failing_inspect(self, path, r, dirent=None, relative=None, hidden=None):
        if path.name == "f0.txt" and path.parent.name == "B":
            return FileStatRecord(
                path,
                Path(relative or "B/f0.txt"),
                path.name,
                "other",
                read_error="simulated EIO",
            )
        return real_inspect(self, path, r, dirent, relative, hidden)

    monkeypatch.setattr(DriveScanner, "inspect_entry", failing_inspect)
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)

    assert _cursor_row(database, scanner.last_run_id) is None


def test_previous_run_with_failed_dir_or_errors_rejects_narrowing(
    enabled, database, journal, tmp_path
):
    root = _tree(tmp_path / "src")
    scanner = DriveScanner(database, enabled)
    scanner.scan(root)
    prev_run = scanner.last_run_id
    assert prev_run is not None
    assert _cursor_row(database, prev_run) is not None

    # Inject a FAILED directory row on the previous run to simulate an incomplete prior scan.
    database.execute(
        "INSERT INTO scan_directory_work(scan_run_id,relative_path,hidden,state,last_error) "
        "VALUES(?,'B',0,'FAILED','EACCES')",
        (prev_run,),
    )
    database.connect().commit()

    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"A"}
    with counters.recording() as counts:
        scanner.scan(root)

    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


# ----------------------------------------------------------------- deleted subtrees & ambiguous


def test_unreported_deleted_ancestor_never_misses_deleted_subtree(
    enabled, database, journal, tmp_path
):
    root = _tree(tmp_path / "src")
    (root / "A" / "sub").mkdir()
    (root / "A" / "sub" / "deep.txt").write_text("deep", encoding="utf-8")

    DriveScanner(database, enabled).scan(root)
    shutil.rmtree(root / "A")
    # Journal only reports the child, not the deleted parent A.
    journal.changes = {"A/sub"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    inv = _inventory(database)
    assert not any(path == "A" or path.startswith("A/") for path in inv)
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert inv == _inventory(oracle)
    finally:
        oracle.close()


def test_directory_replaced_by_file_falls_back(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    shutil.rmtree(root / "A")
    (root / "A").write_text("now-a-regular-file", encoding="utf-8")
    journal.changes = {"A"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_regular_file_reported_as_changed_dir_falls_back(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    (root / "B" / "f0.txt").write_text("changed-in-B", encoding="utf-8")
    journal.changes = {"A/f0.txt"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 0
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_non_immediate_descendant_in_affected_is_pruned(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    (root / "A" / "mid" / "deep").mkdir(parents=True)
    (root / "A" / "mid" / "deep" / "d.txt").write_text("v1", encoding="utf-8")

    DriveScanner(database, enabled).scan(root)
    (root / "A" / "mid" / "deep" / "d.txt").write_text("v2-updated", encoding="utf-8")
    journal.changes = {"A", "A/mid/deep"}

    with counters.recording() as counts:
        DriveScanner(database, enabled).scan(root)

    assert counts["journal_narrowed_scans"] == 1
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


# ----------------------------------------------------------------- resume & explicit full verify


def test_resume_completely_bypasses_journal_and_stores_no_cursor(
    enabled, database, tmp_path, monkeypatch
):
    root = _tree(tmp_path / "src")
    j = FakeJournal()
    _install_journal(monkeypatch, j)

    # Interrupt the first scan partway through.
    real_read = DriveScanner._read_directory
    calls = 0

    def interrupt_second(directory: Path, sort_limit: int):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise JobPaused("simulated pause")
        return real_read(directory, sort_limit)

    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(interrupt_second))
    scanner = DriveScanner(database, enabled)
    with pytest.raises(JobPaused):
        scanner.scan(root)
    interrupted_run = scanner.last_run_id
    assert _cursor_row(database, interrupted_run) is None

    # Now restore directory reading and install an exploding journal: resume must never touch it.
    monkeypatch.setattr(DriveScanner, "_read_directory", staticmethod(real_read))
    sentinel = types.ModuleType("housekeeper.delta.journal_runtime")

    def explode(_root):
        raise AssertionError("resume must not consult the journal")

    sentinel.get_journal = explode  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.delta.journal_runtime", sentinel)

    with counters.recording() as counts:
        scanner.scan(root, resume=True)

    assert scanner.last_run_id == interrupted_run
    assert counts["journal_narrowed_scans"] == 0
    assert _cursor_row(database, interrupted_run) is None


def test_explicit_full_verify_bypasses_journal(enabled, database, journal, tmp_path):
    root = _tree(tmp_path / "src")
    DriveScanner(database, enabled).scan(root)
    reads_after_baseline = journal.cursor_reads

    (root / "B" / "f0.txt").write_text("changed-during-verify", encoding="utf-8")
    journal.changes = {"A"}

    with counters.recording() as counts:
        scanner = DriveScanner(database, enabled)
        scanner.scan(root, force_rehash=True)

    assert counts["journal_narrowed_scans"] == 0
    assert journal.cursor_reads == reads_after_baseline
    assert journal.changed_queries == []
    assert _cursor_row(database, scanner.last_run_id) is None
    oracle = _full_scan(tmp_path, "oracle", root)
    try:
        assert _inventory(database) == _inventory(oracle)
    finally:
        oracle.close()


def test_incapable_journal_never_narrows_or_stores_cursor(enabled, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    weak = FakeJournal(durable_volume_id=False, reports_directories=True)
    _install_journal(monkeypatch, weak)

    scanner = DriveScanner(database, enabled)
    scanner.scan(root)
    assert _cursor_row(database, scanner.last_run_id) is None

    weak.changes = {"A"}
    with counters.recording() as counts:
        scanner.scan(root)
    assert counts["journal_narrowed_scans"] == 0
    assert _cursor_row(database, scanner.last_run_id) is None
