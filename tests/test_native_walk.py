"""Streamed native directory enumeration (``housekeeper.core.native_walk``).

Two layers are exercised: the Python streaming/decoding/cleanup logic against an in-memory fake
backend (always), and the real compiled ``housekeeper-core`` when it has been built (skipped
otherwise). The fake speaks exactly the protocol the Rust core speaks — ``readdir_open`` returning a
handle, ``readdir_next`` returning bounded chunks of hex-encoded raw names, ``readdir_close`` being
an idempotent no-op — so the two stay in step.
"""

import errno
import os
from pathlib import Path

import pytest

from housekeeper.acceleration.python_backend import PythonBackend
from housekeeper.core import native_walk


class FakeNativeBackend:
    """In-memory stand-in for the native readdir backend.

    ``raw_names`` are the exact (possibly non-UTF-8) bytes of each entry name, mirroring what the
    Rust core reads from the filesystem and hex-encodes onto the wire.
    """

    def __init__(self, raw_names, *, open_error=None, error_after=None):
        self._raw_names = list(raw_names)
        self._open_error = open_error  # (errno, message) to fail readdir_open with
        self._error_after = error_after  # fail readdir_next once this many names have been served
        self._handles: dict[str, list[bytes]] = {}
        self._served: dict[str, int] = {}
        self._next = 0
        self.closed: list[str] = []
        self.alive = True

    def capabilities(self):
        return {
            "backend": "rust",
            "protocol_version": "1",
            "operations": [
                "capabilities",
                "readdir_open",
                "readdir_next",
                "readdir_close",
            ],
            "readdir": {"streamed": True, "encoding": "hex"},
        }

    def is_alive(self):
        return self.alive

    def close(self):
        self.alive = False

    def request_raw(self, operation, arguments):
        if operation == "readdir_open":
            if self._open_error is not None:
                number, message = self._open_error
                return {"status": "error", "errno": number, "error": message}
            self._next += 1
            handle = str(self._next)
            self._handles[handle] = list(self._raw_names)
            self._served[handle] = 0
            return {"status": "ok", "handle": handle}
        if operation == "readdir_next":
            handle = arguments["handle"]
            queue = self._handles.get(handle)
            if queue is None:
                return {"status": "error", "error": f"unknown readdir handle: {handle}"}
            if self._error_after is not None and self._served[handle] >= self._error_after:
                self._handles.pop(handle, None)
                return {"status": "error", "errno": errno.EIO, "error": "Input/output error"}
            chunk = max(1, int(arguments["chunk_size"]))
            taken = [queue.pop(0) for _ in range(min(chunk, len(queue)))]
            self._served[handle] += len(taken)
            done = not queue
            if done:
                self._handles.pop(handle, None)
            return {"status": "ok", "names_hex": [name.hex() for name in taken], "done": done}
        if operation == "readdir_close":
            existed = self._handles.pop(arguments["handle"], None) is not None
            self.closed.append(arguments["handle"])
            return {"status": "ok", "closed": existed}
        return {"status": "error", "error": f"unsupported operation: {operation}"}


@pytest.fixture(autouse=True)
def _reset_backend_cache():
    """The backend is cached per thread; drop it around every test so monkeypatches take effect."""
    native_walk.reset_backends()
    yield
    native_walk.reset_backends()


def _use(monkeypatch, backend):
    monkeypatch.setattr(native_walk, "detect_backend", lambda: backend)


def test_raises_not_implemented_when_core_absent(monkeypatch, tmp_path):
    """No native backend → NotImplementedError, raised eagerly so the caller can fall back."""
    _use(monkeypatch, PythonBackend())  # the in-process backend advertises no readdir ops
    with pytest.raises(NotImplementedError):
        native_walk.native_names(tmp_path, 128)


def test_raises_not_implemented_when_readdir_not_advertised(monkeypatch, tmp_path):
    class HalfCapable(FakeNativeBackend):
        def capabilities(self):
            return {"backend": "rust", "operations": ["capabilities", "full_hash"]}

    _use(monkeypatch, HalfCapable([b"a"]))
    with pytest.raises(NotImplementedError):
        native_walk.native_names(tmp_path, 128)


def test_streams_all_entries_including_non_utf8(monkeypatch):
    raw = [b"alpha", b"beta", "café".encode(), b"\xff\xfe-not-utf8", b"zed"]
    fake = FakeNativeBackend(raw)
    _use(monkeypatch, fake)
    # chunk_size 2 forces several readdir_next round-trips, exercising the bounded streaming.
    names = list(native_walk.native_names(Path("/anywhere"), 2))
    assert names == [os.fsdecode(name) for name in raw]
    # The non-UTF-8 name round-tripped to exactly the surrogate-escaped str os.scandir would yield,
    # and re-encodes to the original bytes without loss.
    assert os.fsencode(names[3]) == b"\xff\xfe-not-utf8"
    # Opened once, released once — no handle leak.
    assert fake.closed == ["1"]


def test_empty_directory_yields_nothing_and_releases_handle(monkeypatch):
    fake = FakeNativeBackend([])
    _use(monkeypatch, fake)
    assert list(native_walk.native_names(Path("/empty"), 16)) == []
    assert fake.closed == ["1"]


def test_directory_open_error_raises_oserror_not_empty(monkeypatch):
    """A directory that cannot be opened is an error, never a silent empty listing."""
    fake = FakeNativeBackend([], open_error=(errno.EACCES, "Permission denied"))
    _use(monkeypatch, fake)
    # The directory is opened when iteration begins, so the error surfaces there — never as an
    # empty listing that would silently drop the whole directory from the inventory.
    with pytest.raises(PermissionError):  # three-arg OSError dispatches to the right subclass
        list(native_walk.native_names(Path("/locked"), 32))


def test_mid_stream_error_is_surfaced_without_skipping(monkeypatch):
    """A per-entry readdir failure interrupts the walk; it does not quietly drop the rest."""
    fake = FakeNativeBackend([b"a", b"b", b"c", b"d"], error_after=2)
    _use(monkeypatch, fake)
    collected = []
    walker = native_walk.native_names(Path("/flaky"), 2)
    # Drive the generator by hand so each yielded name is recorded before the next step can raise;
    # this preserves the partial-read evidence that a list comprehension would discard on the error.
    with pytest.raises(OSError):
        while True:
            collected.append(next(walker))
    assert collected == ["a", "b"]  # what was read is kept; nothing beyond is fabricated or skipped
    assert fake.closed == ["1"]  # the handle is still released on the error path


def test_early_cancellation_releases_the_handle(monkeypatch):
    fake = FakeNativeBackend([b"a", b"b", b"c", b"d", b"e", b"f"])
    _use(monkeypatch, fake)
    walker = native_walk.native_names(Path("/big"), 2)
    assert next(walker) == "a"
    assert next(walker) == "b"
    walker.close()  # caller abandons the walk partway through
    assert fake.closed == ["1"]  # the directory handle is freed despite stopping early


def test_backend_is_reused_across_directories(monkeypatch):
    fake = FakeNativeBackend([b"only"])
    probes = {"count": 0}

    def factory():
        probes["count"] += 1
        return fake

    monkeypatch.setattr(native_walk, "detect_backend", factory)
    assert list(native_walk.native_names(Path("/one"), 4)) == ["only"]
    assert list(native_walk.native_names(Path("/two"), 4)) == ["only"]
    assert probes["count"] == 1  # probed once, then reused for the second directory


def test_nonpositive_chunk_size_is_rejected(monkeypatch):
    _use(monkeypatch, FakeNativeBackend([b"a"]))
    with pytest.raises(ValueError):
        native_walk.native_names(Path("/x"), 0)


def test_native_names_matches_scandir_on_the_real_core(monkeypatch, tmp_path):
    """When the native core is built, its streamed names must match os.scandir exactly.

    This is the equivalence the whole prototype rests on: the native walk may be faster, but it must
    see the same set of entries — including a non-UTF-8 name, the case JSON cannot carry naively.
    """
    # Honour an explicitly configured core binary (e.g. an out-of-tree or packaged build) when the
    # environment names one; otherwise fall back to the conventional in-tree release build.
    env_core = os.environ.get("HOUSEKEEPER_CORE")
    binary = (
        Path(env_core)
        if env_core
        else Path(__file__).resolve().parents[1] / "rust" / "target" / "release" / "housekeeper-core"
    )
    if not binary.is_file():
        pytest.skip("native backend not built (make rust)")

    (tmp_path / "plain.txt").write_text("x")
    (tmp_path / "sub dir").mkdir()
    (tmp_path / "café.md").write_text("y")
    expected = {"plain.txt", "sub dir", "café.md"}
    if os.name == "posix":
        raw = b"weird-\xff\xfe"
        try:
            os.mkdir(os.path.join(os.fsencode(tmp_path), raw))
        except OSError as exc:
            if exc.errno != errno.EILSEQ:  # Some macOS volumes require valid UTF-8.
                raise
        else:
            expected.add(os.fsdecode(raw))

    monkeypatch.setenv("HOUSEKEEPER_CORE", str(binary))
    native_walk.reset_backends()  # re-probe now that the core is pointed at the real binary
    try:
        # chunk_size 2 means a directory of four-plus entries streams across several round-trips.
        names = list(native_walk.native_names(tmp_path, 2))
    finally:
        native_walk.reset_backends()

    assert len(names) == len(set(names))  # no duplicates across chunk boundaries
    assert set(names) == set(os.listdir(tmp_path))
    # Filesystems may return a decomposed form of the accented fixture name.
    import unicodedata

    assert {unicodedata.normalize("NFC", name) for name in names} == expected
