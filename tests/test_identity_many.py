"""PR 4: the batched ``identity_many`` request returns exactly what single-file hashing returns."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from housekeeper import hashing
from housekeeper.acceleration.python_backend import PythonBackend
from housekeeper.acceleration.subprocess_backend import SubprocessBackend
from housekeeper.config import load_config
from housekeeper.core import identity as identity_module
from housekeeper.core.identity import _batches, ensure_content_identity
from housekeeper.database import Database
from housekeeper.hashing import compute_identity, compute_identity_many
from housekeeper.scanner import DriveScanner

CORE = Path(__file__).resolve().parents[1] / "rust" / "target" / "release" / "housekeeper-core"
needs_core = pytest.mark.skipif(not CORE.is_file(), reason="release housekeeper-core is not built")


def _files(root):
    root.mkdir(parents=True, exist_ok=True)
    bodies = {
        "empty": b"",
        "tiny": b"x",
        "small": b"small file body " * 20,
        "over-quick-chunk": bytes(range(256)) * 9000,  # 2.3 MB: exercises the sampled quick digest
    }
    for name, body in bodies.items():
        (root / name).write_bytes(body)
    return [root / name for name in bodies]


@pytest.fixture
def native(monkeypatch):
    monkeypatch.setenv("HOUSEKEEPER_CORE", str(CORE))
    monkeypatch.setattr(hashing, "_native_backends", threading.local())


def _same(batch, single):
    assert [(r[0].digest, r[1].digest, r[0].size, r[0].stable) for r in batch] == [
        (r[0].digest, r[1].digest, r[0].size, r[0].stable) for r in single
    ]


def test_python_backend_identity_many_matches_identity_hash(tmp_path):
    paths = _files(tmp_path / "f")
    backend = PythonBackend()
    reply = backend.identity_many([{"id": i, "path": str(p)} for i, p in enumerate(paths)] + [{"id": 99, "path": str(tmp_path / "missing")}], "blake3")
    assert [r["id"] for r in reply["results"]] == [0, 1, 2, 3, 99]
    for i, path in enumerate(paths):
        single = backend.identity_hash(str(path), "blake3")
        assert reply["results"][i]["full_hash"] == single["full_hash"]
        assert reply["results"][i]["quick_hash"] == single["quick_hash"]
    assert reply["results"][-1]["status"] == "error"


@needs_core
@pytest.mark.parametrize("algorithm", ["blake3", "sha256"])
def test_native_batch_equals_single_file_identity_and_reports_per_item_errors(tmp_path, algorithm):
    paths = _files(tmp_path / "f")
    with SubprocessBackend(str(CORE)) as backend:
        caps = backend.capabilities()
        assert "identity_many" in caps["operations"] and caps["identity_many"]["max_items"] >= 128
        items = [{"id": 10 + i, "path": str(p)} for i, p in enumerate(paths)]
        items.insert(2, {"id": 500, "path": str(tmp_path / "gone")})  # unreadable, in the middle
        reply = backend.identity_many(items, algorithm, 8_388_608, 1_048_576, 2)
    assert [r["id"] for r in reply["results"]] == [10, 11, 500, 12, 13]  # order and ids preserved
    assert reply["results"][2]["status"] == "error"
    for item in (r for r in reply["results"] if r["id"] != 500):
        path = paths[item["id"] - 10]
        full, quick = compute_identity(path, algorithm, 8_388_608, 1_048_576, 2)
        assert (item["full_hash"], item["quick_hash"], item["size_bytes"]) == (full.digest, quick.digest, full.size)
        assert item["stable"] is True


@needs_core
def test_compute_identity_many_native_equals_python_and_unreadable_matches_single_file(tmp_path, native):
    paths = _files(tmp_path / "f")
    gone = tmp_path / "gone"
    batch = compute_identity_many([*paths, gone], "blake3", 8_388_608, 1_048_576, 2)
    # An unreadable file gets the very result the single-file path gives it (unstable, with the error).
    assert batch[-1] is not None and not batch[-1][0].stable and "No such file" in str(batch[-1][0].error)
    single = [hashing._compute_identity_python(p, "blake3", 8_388_608, 1_048_576, 2) for p in paths]
    _same(batch[:-1], single)


def test_a_failing_native_request_falls_back_per_file(tmp_path, monkeypatch):
    paths = _files(tmp_path / "f")

    class Dying:
        closed = False

        def capabilities(self):
            return {"backend": "rust", "operations": ["identity_many"]}

        def identity_many(self, *args, **kwargs):
            raise RuntimeError("worker died")

        def close(self):
            Dying.closed = True

    monkeypatch.setattr(hashing, "_native_backends", threading.local())
    hashing._native_backends.backend = Dying()
    batch = compute_identity_many(paths, "blake3", 8_388_608, 1_048_576, 2)
    expected = [hashing._compute_identity_python(p, "blake3", 8_388_608, 1_048_576, 2) for p in paths]
    _same(batch, expected)
    assert Dying.closed  # the broken process is discarded, never reused


def test_an_unanswered_or_unstable_item_is_recomputed_not_trusted(tmp_path, monkeypatch):
    paths = _files(tmp_path / "f")

    class Partial:
        def capabilities(self):
            return {"backend": "rust", "operations": ["identity_many"]}

        def identity_many(self, items, *args):
            # answers only id 0 correctly, marks id 1 unstable, omits the rest, adds a stray id
            good = PythonBackend().identity_hash(items[0]["path"])
            return {"status": "ok", "results": [
                {**good, "id": 0},
                {"id": 1, "status": "error", "stable": False, "error": "file changed during hashing"},
                {"id": 77, "status": "ok", "stable": True, "full_hash": "bogus", "quick_hash": "bogus", "size_bytes": 1},
            ]}

    monkeypatch.setattr(hashing, "_native_backends", threading.local())
    hashing._native_backends.backend = Partial()
    batch = compute_identity_many(paths, "blake3", 8_388_608, 1_048_576, 2)
    expected = [hashing._compute_identity_python(p, "blake3", 8_388_608, 1_048_576, 2) for p in paths]
    _same(batch, expected)


def test_batches_respect_item_payload_and_large_file_limits():
    def unit(i, size, path="/p"):
        return ({"id": i, "size_bytes": size, "absolute_path": path + str(i)}, [])

    units = [unit(i, 10) for i in range(10)] + [unit(10, 5 << 20)] + [unit(i, 10) for i in range(11, 14)]
    sizes = [len(b) for b in _batches(units, max_items=4, max_payload=1 << 20)]
    assert sizes == [4, 4, 2, 1, 3]  # the large file is alone and flushes its neighbours
    assert [len(b) for b in _batches(units[:5], max_items=100, max_payload=200)] == [2, 2, 1]  # payload bound
    assert [len(b) for b in _batches([({"id": 1, "absolute_path": "/x"}, [])])] == [1]  # unknown size: alone


@needs_core
def test_ensure_content_identity_native_batches_leave_the_same_evidence(tmp_path, monkeypatch):
    results = {}
    for mode in ("python", "native"):
        monkeypatch.setattr(hashing, "_native_backends", threading.local())
        if mode == "native":
            monkeypatch.setenv("HOUSEKEEPER_CORE", str(CORE))
        else:
            monkeypatch.setenv("HOUSEKEEPER_CORE", "/nonexistent/core")
        config = load_config(workspace_override=tmp_path / f"ws-{mode}")
        database = Database(config.database_path)
        database.initialize()
        root = tmp_path / f"src-{mode}"
        root.mkdir()
        for i in range(300):
            (root / f"f{i:03d}.bin").write_bytes(f"body {i % 150}".encode() * (1 + i % 5))
        (root / "gone-after-scan.bin").write_bytes(b"x" * 10)
        DriveScanner(database, config).scan(root, incremental=False)
        (root / "gone-after-scan.bin").unlink()
        candidates = database.reader().fetch_all(
            "SELECT id,scan_run_id,absolute_path,size_bytes,device_id,inode_or_file_id,nlink FROM filesystem_entries "
            "WHERE entry_type='file' ORDER BY id"
        )
        if mode == "native":
            assert identity_module.native_identity_many_available()
        counts = ensure_content_identity(database, config, candidates, record_errors=True, workers=3)
        rows = [tuple(r) for r in database.fetch_all(
            """SELECT e.relative_path,c.full_hash,s.quick_hash,s.hash_status FROM filesystem_entries e
               LEFT JOIN file_signatures s ON s.entry_id=e.id LEFT JOIN entry_content_links l ON l.entry_id=e.id
               LEFT JOIN content_objects c ON c.id=l.content_object_id WHERE e.entry_type='file' ORDER BY e.relative_path"""
        )]
        results[mode] = (counts, rows)
        database.close()
    assert results["python"] == results["native"]
    assert results["native"][0]["errors"] == 1 and results["native"][0]["hashed"] == 300
