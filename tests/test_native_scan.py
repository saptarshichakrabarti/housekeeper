"""Native directory enumeration in the real scanner (opt-in `incremental.native_walk`).

The native lister is supplied out of tree as ``housekeeper.core.native_walk.native_names``; these tests
install a fake one and assert that a native-enumerated scan is indistinguishable from a ``scandir`` scan
of the same tree, that an unavailable backend falls back cleanly, and that symlinks, hidden entries and
unreadable directories are handled exactly as before.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

from housekeeper.config import load_config
from housekeeper.constants import EntryType
from housekeeper.database import Database
from housekeeper.scanner import SCAN_NATIVE_CHUNK, DriveScanner


def _install_native(monkeypatch, native_names) -> None:
    module = types.ModuleType("housekeeper.core.native_walk")
    module.native_names = native_names  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "housekeeper.core.native_walk", module)


def _listdir_native(seen_chunk_sizes=None):
    """A faithful native lister: it yields the real directory names, one at a time."""

    def native_names(directory, chunk_size):
        if seen_chunk_sizes is not None:
            seen_chunk_sizes.append(chunk_size)
        yield from os.listdir(directory)

    return native_names


def _tree(root):
    """A nested tree so descent (not just the top level) goes through the native lister."""
    (root / "A" / "sub").mkdir(parents=True)
    (root / "B").mkdir(parents=True)
    (root / "A" / "a0.txt").write_text("a0", encoding="utf-8")
    (root / "A" / "sub" / "deep.txt").write_text("deep-content", encoding="utf-8")
    (root / "B" / "b0.txt").write_text("b000", encoding="utf-8")
    return root


def _inventory(database) -> dict:
    return {
        row["relative_path"]: (
            row["entry_type"],
            row["size_bytes"],
            row["is_hidden"],
            row["is_symlink"],
        )
        for row in database.fetch_all(
            "SELECT relative_path,entry_type,size_bytes,is_hidden,is_symlink FROM current_entries"
        )
    }


def _scan(tmp_path, name: str, root, *, native: bool, monkeypatch=None, native_names=None):
    config = load_config(workspace_override=tmp_path / name)
    if native:
        config.section("incremental")["native_walk"] = True
        _install_native(monkeypatch, native_names or _listdir_native())
    database = Database(config.database_path)
    database.initialize()
    DriveScanner(database, config).scan(root, incremental=False)
    return database


def test_native_walk_matches_scandir(tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    native_db = _scan(tmp_path, "native", root, native=True, monkeypatch=monkeypatch)
    scandir_db = _scan(tmp_path, "scandir", root, native=False)
    try:
        assert _inventory(native_db) == _inventory(scandir_db)
        assert len(_inventory(native_db)) == 6  # A, A/sub, B + three files
    finally:
        native_db.close()
        scandir_db.close()


def test_native_backend_unavailable_falls_back_to_scandir(tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")

    def unavailable(directory, chunk_size):
        raise NotImplementedError("native backend not built on this platform")
        yield  # pragma: no cover  (makes this a generator so the raise is lazy)

    native_db = _scan(tmp_path, "native", root, native=True, monkeypatch=monkeypatch, native_names=unavailable)
    scandir_db = _scan(tmp_path, "scandir", root, native=False)
    try:
        # The whole tree is still inventoried, via the scandir fallback.
        assert _inventory(native_db) == _inventory(scandir_db)
    finally:
        native_db.close()
        scandir_db.close()


def test_native_passes_the_bounded_chunk_size(tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    seen: list[int] = []
    _scan(
        tmp_path, "native", root, native=True, monkeypatch=monkeypatch,
        native_names=_listdir_native(seen),
    ).close()
    assert seen, "the native lister was never consulted"
    assert all(size == SCAN_NATIVE_CHUNK for size in seen)
    assert SCAN_NATIVE_CHUNK > 0


def test_native_records_symlinks_without_following_them(tmp_path, monkeypatch):
    root = tmp_path / "src"
    (root / "real").mkdir(parents=True)
    (root / "real" / "inside.txt").write_text("hi", encoding="utf-8")
    (root / "link").symlink_to(root / "real", target_is_directory=True)

    database = _scan(tmp_path, "native", root, native=True, monkeypatch=monkeypatch)
    try:
        link = database.fetch_one(
            "SELECT entry_type,symlink_target FROM current_entries WHERE relative_path='link'"
        )
        assert link["entry_type"] == EntryType.SYMLINK
        # The link's target must not be traversed through it.
        assert database.fetch_one(
            "SELECT COUNT(*) n FROM current_entries WHERE relative_path LIKE 'link/%'"
        )["n"] == 0
    finally:
        database.close()


def test_native_flags_hidden_entries(tmp_path, monkeypatch):
    root = tmp_path / "src"
    (root / ".hidden").mkdir(parents=True)
    (root / ".hidden" / "secret.txt").write_text("x", encoding="utf-8")
    (root / "visible.txt").write_text("y", encoding="utf-8")

    database = _scan(tmp_path, "native", root, native=True, monkeypatch=monkeypatch)
    try:
        hidden_dir = database.fetch_one(
            "SELECT is_hidden FROM current_entries WHERE relative_path='.hidden'"
        )
        nested = database.fetch_one(
            "SELECT is_hidden FROM current_entries WHERE relative_path='.hidden/secret.txt'"
        )
        visible = database.fetch_one(
            "SELECT is_hidden FROM current_entries WHERE relative_path='visible.txt'"
        )
        assert hidden_dir["is_hidden"] == 1
        assert nested["is_hidden"] == 1
        assert visible["is_hidden"] == 0
    finally:
        database.close()


def test_native_directory_error_is_recorded_as_failed(tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    (root / "locked").mkdir()
    (root / "locked" / "unreachable.txt").write_text("nope", encoding="utf-8")

    def failing(directory, chunk_size):
        if Path(directory).name == "locked":
            raise PermissionError("native backend could not open the directory")
            yield  # pragma: no cover
        yield from os.listdir(directory)

    database = _scan(tmp_path, "native", root, native=True, monkeypatch=monkeypatch, native_names=failing)
    try:
        failed = database.fetch_one(
            "SELECT state FROM scan_directory_work WHERE relative_path='locked'"
        )
        assert failed is not None and failed["state"] == "FAILED"
        # The rest of the tree is inventoried; only the unreadable subtree is absent.
        inventory = _inventory(database)
        assert "A/a0.txt" in inventory and "B/b0.txt" in inventory
        assert "locked/unreachable.txt" not in inventory
    finally:
        database.close()


def test_native_disabled_by_default_never_imports_backend(tmp_path):
    """Without the opt-in flag, the native module is not consulted even if it is importable."""
    sentinel = types.ModuleType("housekeeper.core.native_walk")

    def explode(directory, chunk_size):
        raise AssertionError("native lister used while the feature was disabled")

    sentinel.native_names = explode  # type: ignore[attr-defined]
    original = sys.modules.get("housekeeper.core.native_walk")
    sys.modules["housekeeper.core.native_walk"] = sentinel
    try:
        root = _tree(tmp_path / "src")
        database = _scan(tmp_path, "scandir", root, native=False)
        try:
            assert len(_inventory(database)) == 6
        finally:
            database.close()
    finally:
        if original is None:
            del sys.modules["housekeeper.core.native_walk"]
        else:
            sys.modules["housekeeper.core.native_walk"] = original
