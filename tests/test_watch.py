"""The optional cross-process watch daemon (``housekeeper watch ROOT``).

These exercise the real thing end to end: a daemon is started in a genuine child process holding a
live inotify session, and *independent* clients in this process talk to it over its Unix socket. They
assert the properties that make the daemon safe to rely on as a scan optimisation:

* an independent client sees a real filesystem change narrowed to the directory that changed;
* two independent clients share the one daemon concurrently;
* :func:`get_journal` discovers and prefers a running daemon for the root;
* a duplicate ``watch`` of the same root is a no-op, not a race;
* a daemon restart mints a new session, so a cursor from before the restart is a gap -> full walk;
* an unreachable or stale socket is treated as *no journal*, never as "nothing changed".

Everything is Linux-only because the daemon fronts ``inotify``; the socket layer itself is portable,
but there is nothing to talk to without a daemon.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import housekeeper
from housekeeper.delta import watch
from housekeeper.delta.journal import JournalGap, directories_to_visit
from housekeeper.delta.journal_runtime import get_journal
from housekeeper.delta.watch import DaemonClientJournal, discover

#: The directory that holds the ``housekeeper`` package, so a child started with ``python -c`` can
#: import it regardless of how this test run located the package (installed or ``src`` on the path).
_PKG_ROOT = str(Path(housekeeper.__file__).resolve().parents[1])

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the watch daemon fronts inotify (Linux-only)"
)

_DAEMON = (
    "import sys;"
    "from housekeeper.delta.watch import serve;"
    "sys.exit(serve(sys.argv[1]))"
)


def _tree(root: Path) -> Path:
    (root / "a").mkdir(parents=True)
    (root / "a" / "f1.txt").write_text("one")
    (root / "b").mkdir()
    (root / "b" / "f3.txt").write_text("three")
    return root


def _child_env(**overrides: str) -> dict[str, str]:
    """A child environment that can import ``housekeeper`` (``PYTHONPATH`` carries the package root)."""
    existing = os.environ.get("PYTHONPATH")
    python_path = _PKG_ROOT if not existing else os.pathsep.join([_PKG_ROOT, existing])
    return dict(os.environ, PYTHONPATH=python_path, **overrides)


class _Daemon:
    """A watch daemon running in a child process, cleaned up on exit."""

    def __init__(self, root: Path, env: dict[str, str]):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _DAEMON, str(root)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.root = root

    def stop(self, sig=signal.SIGINT) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


@pytest.fixture
def runtime_env(tmp_path, monkeypatch):
    """A private XDG_RUNTIME_DIR shared by this process and the daemon children it spawns."""
    runtime = tmp_path / "run"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    return _child_env(XDG_RUNTIME_DIR=str(runtime))


def _await_daemon(
    root: Path, daemon: _Daemon | None = None, timeout: float = 15.0
) -> DaemonClientJournal:
    """Wait until a daemon for ``root`` answers discovery, returning a client (or fail the test).

    If the child process is known, fail fast the moment it exits instead of waiting out the timeout,
    surfacing its captured output so a crashed daemon is a clear failure rather than a slow one.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if daemon is not None and daemon.proc.poll() is not None:
            output = daemon.proc.stdout.read() if daemon.proc.stdout else ""
            pytest.fail(f"watch daemon exited early (code {daemon.proc.returncode}):\n{output}")
        client = discover(root)
        if client is not None:
            return client
        time.sleep(0.05)
    pytest.fail("watch daemon did not become reachable in time")


def _wait_for_dir(journal, cursor, expected: set[str], timeout: float = 10.0) -> set[str]:
    deadline = time.monotonic() + timeout
    dirs: set[str] = set()
    while time.monotonic() < deadline:
        try:
            dirs = set(journal.changed_directories(cursor))
        except JournalGap:
            dirs = set()
        if expected <= dirs:
            return dirs
        time.sleep(0.03)
    return dirs


# --------------------------------------------------------------------- no daemon


def test_discover_returns_none_without_a_daemon(tmp_path, runtime_env):
    assert discover(_tree(tmp_path / "drive")) is None


def test_discover_ignores_a_stale_socket(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    sock = watch.socket_path(os.path.realpath(root))
    sock.parent.mkdir(parents=True, exist_ok=True)
    sock.write_bytes(b"")  # a leftover file that is not a live listening socket
    assert discover(root) is None


def test_client_fails_closed_when_daemon_is_gone(tmp_path, runtime_env):
    # A client pointed at a socket with nobody listening reports no volume / no cursor and a gap,
    # so a scan falls back to a full walk rather than believing "nothing changed".
    client = DaemonClientJournal(os.path.realpath(tmp_path), watch.socket_path(os.path.realpath(tmp_path)))
    assert client.volume_id() is None
    assert client.current_cursor() == ""
    with pytest.raises(JournalGap):
        list(client.changed_directories("whatever:0"))


# ----------------------------------------------------------------- live daemon


@linux_only
def test_independent_client_sees_a_narrowed_change(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    with _Daemon(root, runtime_env) as daemon:
        client = _await_daemon(root, daemon)
        assert client.volume_id() and client.volume_id().startswith("dev:")
        cursor = client.current_cursor()
        (root / "a" / "f1.txt").write_text("changed")
        dirs = _wait_for_dir(client, cursor, {"a"})
        assert "a" in dirs
        assert "b" not in dirs  # the untouched sibling is not implicated


@linux_only
def test_two_independent_clients_share_one_daemon(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    with _Daemon(root, runtime_env) as daemon:
        first = _await_daemon(root, daemon)
        second = discover(root)
        assert second is not None and second is not first
        cursor = first.current_cursor()
        (root / "b" / "f3.txt").write_text("changed")
        assert "b" in _wait_for_dir(first, cursor, {"b"})
        assert "b" in _wait_for_dir(second, cursor, {"b"})


@linux_only
def test_get_journal_prefers_a_running_daemon(tmp_path, runtime_env, monkeypatch):
    monkeypatch.delenv("HOUSEKEEPER_CHANGE_FEED", raising=False)
    root = _tree(tmp_path / "drive")
    with _Daemon(root, runtime_env) as daemon:
        _await_daemon(root, daemon)
        journal = get_journal(root)
        assert isinstance(journal, DaemonClientJournal)


@linux_only
def test_duplicate_launch_is_a_noop(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    with _Daemon(root, runtime_env) as daemon:
        _await_daemon(root, daemon)
        # A second watch of the same root must detect the running one and exit cleanly, not race it.
        result = subprocess.run(
            [sys.executable, "-c", _DAEMON, str(root)],
            env=runtime_env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert result.returncode == 0
        assert "already watching" in result.stdout


@linux_only
def test_restart_forces_a_full_walk(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    daemon = _Daemon(root, runtime_env)
    try:
        client = _await_daemon(root, daemon)
        volume = client.volume_id()
        cursor = client.current_cursor()
        # Confirm the cursor is usable against this session before the restart.
        assert directories_to_visit(client, volume, cursor, full_verification=False) is not None
    finally:
        daemon.stop()

    with _Daemon(root, runtime_env) as daemon:
        fresh = _await_daemon(root, daemon)
        # Same volume (same tree), but a brand-new session token: the old cursor no longer matches,
        # so the daemon reports a gap and the scan must do a full walk.
        assert fresh.volume_id() == volume
        with pytest.raises(JournalGap):
            list(fresh.changed_directories(cursor))
        assert directories_to_visit(fresh, volume, cursor, full_verification=False) is None


# --------------------------------------------------- long runtime dirs / insecure dirs


def _cleanup_dir(directory: Path) -> None:
    if not directory.exists():
        return
    os.chmod(directory, 0o700)
    for child in directory.iterdir():
        child.unlink()
    directory.rmdir()


@linux_only
def test_long_xdg_runtime_dir_still_serves(tmp_path, monkeypatch):
    # A deeply nested XDG_RUNTIME_DIR would overflow the AF_UNIX sun_path limit; the daemon must fall
    # back to a short /tmp socket and remain reachable rather than failing to bind.
    long_xdg = tmp_path / ("deep" + "x" * 90) / ("nested" + "y" * 90)
    long_xdg.mkdir(parents=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(long_xdg))
    env = _child_env(XDG_RUNTIME_DIR=str(long_xdg))
    root = _tree(tmp_path / "drive")

    sock = watch.socket_path(os.path.realpath(root))
    try:
        assert len(os.fsencode(str(sock))) < watch._SUN_PATH_MAX
        with _Daemon(root, env) as daemon:
            client = _await_daemon(root, daemon)
            cursor = client.current_cursor()
            (root / "a" / "f1.txt").write_text("changed")
            assert "a" in _wait_for_dir(client, cursor, {"a"})
    finally:
        _cleanup_dir(sock.parent)


def test_serve_refuses_an_insecure_runtime_dir(tmp_path, runtime_env):
    # A runtime directory that already exists but is group/other-accessible must be refused, never
    # silently repaired, so another user cannot have pre-created a snooping directory for our sockets.
    root = _tree(tmp_path / "drive")
    insecure = watch._runtime_dir_path()
    insecure.mkdir(parents=True, exist_ok=True)
    os.chmod(insecure, 0o777)
    try:
        messages: list[str] = []
        assert watch.serve(root, announce=messages.append) == 1
        assert any("refusing to watch" in m for m in messages)
        # Discovery fails closed on the same untrusted directory.
        assert discover(root) is None
    finally:
        _cleanup_dir(insecure)


@linux_only
def test_sigterm_is_a_clean_shutdown_and_allows_restart(tmp_path, runtime_env):
    root = _tree(tmp_path / "drive")
    sock = watch.socket_path(os.path.realpath(root))
    first = _Daemon(root, runtime_env)
    try:
        _await_daemon(root, first)
        assert sock.exists()
    finally:
        first.stop(signal.SIGTERM)
    assert first.proc.returncode == 0
    assert not sock.exists()  # a clean SIGTERM shutdown unlinks the socket
    # The same root can be watched again immediately after the clean shutdown.
    with _Daemon(root, runtime_env) as second:
        assert _await_daemon(root, second) is not None
