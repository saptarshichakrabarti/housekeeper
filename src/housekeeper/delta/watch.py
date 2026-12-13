"""An optional cross-process change journal: one foreground ``housekeeper watch ROOT`` daemon holds a
live :class:`~housekeeper.delta.linux_journal.InotifyJournal` for a tree and serves it over a
user-private Unix socket, so *other* processes (a scan running from a different shell, a scheduled
run) can share the same continuous ``inotify`` coverage instead of each starting their own session.

This is purely a scan optimisation and strictly opt-in: nothing starts a daemon automatically, nothing
runs in the background, and no privilege is involved (``inotify`` and a Unix socket under the user's
own runtime directory need none). Every doubt fails closed to a full walk, exactly as the in-process
journal does.

Design
------
* **Daemon** (:func:`serve`): builds the ``InotifyJournal`` for ``root`` in the foreground, binds a
  Unix socket named after the *resolved* root under a ``0700`` per-user directory, and answers
  requests until it is interrupted. An ``flock``'d lock file makes a duplicate ``watch`` of the same
  root detect the running one and exit cleanly rather than racing it; holding the lock also proves any
  leftover socket file is stale, so it is safe to remove.
* **Client** (:class:`DaemonClientJournal`): a thin :class:`~housekeeper.delta.journal.ChangeJournal`
  proxy. Every call opens a fresh short-lived connection (so concurrent clients never share state) and
  asks the daemon. A cursor is opaque to the client — it is minted and validated inside the daemon's
  ``InotifyJournal``, so a daemon restart (new session token) turns a stored cursor into a
  :class:`~housekeeper.delta.journal.JournalGap` and the next scan is a full walk, just as a restart
  of an in-process session would.
* **Discovery** (:func:`discover`): used by :func:`housekeeper.delta.journal_runtime.get_journal`. It
  connects to the socket for ``root`` and confirms the daemon really serves that resolved root before
  trusting it; anything unreachable, stale, or mismatched returns ``None`` so the caller falls back to
  an in-process session (and, failing that, a full walk).

Everything here is Linux-only in practice (it fronts ``inotify``), but the socket plumbing itself has
no platform dependency; on a host without a daemon running, :func:`discover` simply returns ``None``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import socket
import stat
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

from ..path_utils import normalize_absolute_path
from .journal import JournalCapabilities, JournalGap

_LOG = logging.getLogger(__name__)

#: Wire-protocol version. A client whose protocol differs from the daemon's declines the daemon
#: (returns ``None`` from :func:`discover`) and falls back, rather than risk misreading its answers.
_PROTOCOL = 1

#: Socket I/O timeout, seconds. A daemon that does not answer promptly is treated as unreachable and
#: the caller falls back to a full walk — a slow journal must never stall or mislead a scan.
_IO_TIMEOUT = 5.0

#: Accept-loop poll interval; bounds how quickly the daemon notices an interrupt.
_ACCEPT_POLL = 0.5

#: Linux caps ``sockaddr_un.sun_path`` at 108 bytes (including the NUL). A path at or past this limit
#: raises ``OSError: AF_UNIX path too long`` on ``bind``/``connect``, so we must keep the whole socket
#: path shorter than this.
_SUN_PATH_MAX = 108

#: Byte budget reserved for the socket/lock filename (``w-<32 hex>.sock``/``.lock`` plus a margin).
#: A runtime directory whose path leaves less than this much headroom overflows ``sun_path`` and the
#: short ``/tmp`` fallback is used instead.
_NAME_BUDGET = 48


class InsecureRuntimeDir(Exception):
    """Raised when the per-user runtime directory exists but cannot be trusted (wrong owner, wrong
    permissions, or a symlink). We never weaken an existing directory's permissions; we fail closed."""


# =============================================================== socket / lock paths


def _dir_fits(directory: Path) -> bool:
    """Whether a socket/lock file under ``directory`` would stay within the ``sun_path`` limit."""
    return len(os.fsencode(str(directory))) + 1 + _NAME_BUDGET < _SUN_PATH_MAX


def _runtime_dir_path() -> Path:
    """The (uncreated) path of the per-user runtime directory for sockets and lock files.

    Prefer ``$XDG_RUNTIME_DIR`` (already per-user and ``0700`` on a normal login), else the system
    temp dir. When that path is so deep that a socket beneath it would overflow ``sun_path`` (a long
    ``XDG_RUNTIME_DIR`` or ``TMPDIR``), fall back to a short, deterministic per-user directory directly
    under ``/tmp`` keyed by a hash of the long base, so every process derives the same short path.
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    anchor = base if base is not None else tempfile.gettempdir()
    preferred = Path(anchor) / f"housekeeper-watch-{os.getuid()}"
    if _dir_fits(preferred):
        return preferred
    digest = hashlib.sha256(os.fsencode(anchor)).hexdigest()[:16]
    return Path("/tmp") / f"hk-watch-{os.getuid()}-{digest}"


def _ensure_secure_dir(path: Path) -> Path:
    """Return ``path`` after proving it is a private directory this user owns, creating it ``0700`` if
    absent. Refuses (never repairs) an existing symlink, foreign-owned, or group/other-accessible dir
    so another user on a shared ``/tmp`` cannot hijack or eavesdrop on this user's sockets."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise InsecureRuntimeDir(f"cannot create runtime dir {path}: {exc}") from exc
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise InsecureRuntimeDir(f"runtime dir {path} is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise InsecureRuntimeDir(f"runtime path {path} is not a directory")
    if st.st_uid != os.getuid():
        raise InsecureRuntimeDir(f"runtime dir {path} is not owned by this user")
    if st.st_mode & 0o077:
        raise InsecureRuntimeDir(f"runtime dir {path} is accessible to group/other")
    return path


def _runtime_dir() -> Path:
    """A user-private ``0700`` directory to hold the per-root sockets and lock files."""
    return _ensure_secure_dir(_runtime_dir_path())


def _key(resolved_root: str) -> str:
    """A short, stable, collision-resistant filename stem for a resolved root path.

    A hash keeps the Unix-socket path well under the ``sun_path`` length limit regardless of how deep
    the watched tree sits; collisions are additionally guarded by the ``info`` root check on connect.
    """
    digest = hashlib.sha256(os.fsencode(resolved_root)).hexdigest()
    return digest[:32]


def socket_path(resolved_root: str) -> Path:
    return _runtime_dir() / f"w-{_key(resolved_root)}.sock"


def _lock_path(resolved_root: str) -> Path:
    return _runtime_dir() / f"w-{_key(resolved_root)}.lock"


def _resolve(root: Path | str) -> str:
    return os.path.realpath(normalize_absolute_path(Path(root)))


# ======================================================================== the daemon


def _dispatch(journal, root_str: str, request: dict) -> dict:
    """Answer one request against the live journal. Never raises: a gap is reported, not thrown."""
    op = request.get("op")
    if op == "ping":
        return {"ok": True, "protocol": _PROTOCOL}
    if op == "info":
        return {
            "ok": True,
            "protocol": _PROTOCOL,
            "root": root_str,
            "volume": journal.volume_id(),
        }
    if op == "volume":
        return {"ok": True, "value": journal.volume_id()}
    if op == "cursor":
        return {"ok": True, "value": journal.current_cursor()}
    if op == "changed":
        cursor = request.get("cursor")
        if not isinstance(cursor, str):
            return {"ok": False, "gap": "missing cursor"}
        try:
            return {"ok": True, "value": list(journal.changed_directories(cursor))}
        except JournalGap as exc:
            return {"ok": False, "gap": str(exc)}
    return {"ok": False, "error": f"unknown op: {op!r}"}


def _serve_connection(conn: socket.socket, journal, root_str: str) -> None:
    """Serve newline-delimited JSON requests on one connection until the peer closes it."""
    conn.settimeout(_IO_TIMEOUT)
    try:
        with conn, conn.makefile("rwb") as stream:
            for raw in stream:
                try:
                    request = json.loads(raw)
                    if not isinstance(request, dict):
                        raise TypeError("request is not an object")
                    response = _dispatch(journal, root_str, request)
                except (ValueError, TypeError) as exc:
                    response = {"ok": False, "error": f"bad request: {exc}"}
                stream.write(json.dumps(response).encode("utf-8") + b"\n")
                stream.flush()
    except OSError:
        # A client that times out or disconnects mid-exchange is routine; drop its connection.
        _LOG.debug("watch client connection ended", exc_info=True)


def serve(root: Path | str, *, announce=print) -> int:
    """Run the foreground watch daemon for ``root`` until interrupted. Returns a process exit code.

    A single daemon per resolved root is enforced with a non-blocking ``flock``: a second ``watch`` of
    the same tree finds the lock held, reports that one is already running, and exits ``0`` (a
    duplicate launch is a no-op, never a race). Holding the lock also means any socket file still on
    disk is a leftover from a dead daemon, so it is removed before binding. On interrupt the socket is
    unlinked and the journal closed.
    """
    resolved = _resolve(root)
    if not os.path.isdir(resolved):
        announce(f"not a directory: {resolved}")
        return 1

    try:
        lock_file = _lock_path(resolved)
        sock_path = socket_path(resolved)
    except InsecureRuntimeDir as exc:
        announce(f"refusing to watch {resolved}: {exc}")
        return 1

    # O_NOFOLLOW: never follow a symlink planted where our lock file belongs.
    lock_fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        import fcntl

        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            announce(f"already watching {resolved}")
            return 0

        from .linux_journal import InotifyJournal

        try:
            journal = InotifyJournal(resolved)
        except OSError as exc:
            announce(f"cannot watch {resolved}: {exc}")
            return 1

        # We hold the lock, so no live daemon owns this socket; a file here is stale. Remove it.
        try:
            sock_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            announce(f"cannot clear stale socket {sock_path}: {exc}")
            journal.close()
            return 1

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            server.listen(64)
            server.settimeout(_ACCEPT_POLL)
            announce(f"watching {resolved} (socket {sock_path}); press Ctrl-C to stop")
            stop = threading.Event()

            def _request_stop(_signum, _frame):
                stop.set()

            # SIGINT (Ctrl-C) and SIGTERM both request an orderly shutdown so the ``finally`` below
            # always runs: the socket is unlinked and the journal closed before the process exits.
            previous = {
                signal.SIGINT: signal.signal(signal.SIGINT, _request_stop),
                signal.SIGTERM: signal.signal(signal.SIGTERM, _request_stop),
            }
            try:
                _accept_loop(server, journal, resolved, stop)
            finally:
                for signum, handler in previous.items():
                    signal.signal(signum, handler)
        finally:
            server.close()
            try:
                sock_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                _LOG.debug("failed to unlink watch socket during shutdown", exc_info=True)
            journal.close()
        return 0
    finally:
        os.close(lock_fd)


def _accept_loop(server: socket.socket, journal, root_str: str, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            conn, _ = server.accept()
        except TimeoutError:
            continue
        except InterruptedError:
            # A signal interrupted accept(); loop back and re-check the stop flag.
            continue
        except KeyboardInterrupt:
            return
        except OSError:
            return
        threading.Thread(
            target=_serve_connection,
            args=(conn, journal, root_str),
            name="watch-client",
            daemon=True,
        ).start()


# ======================================================================== the client


def _call(sock_path: Path, request: dict) -> dict | None:
    """Send one request to the daemon and return its parsed response, or ``None`` on any failure.

    A missing socket, a refused connection (a crashed daemon leaving a stale file), a timeout, or an
    unparseable reply all map to ``None`` — the caller treats an unreachable daemon as *no journal*
    and falls back, never as "nothing changed".
    """
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(_IO_TIMEOUT)
            client.connect(str(sock_path))
            with client.makefile("rwb") as stream:
                stream.write(json.dumps(request).encode("utf-8") + b"\n")
                stream.flush()
                raw = stream.readline()
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        response = json.loads(raw)
    except ValueError:
        return None
    return response if isinstance(response, dict) else None


def discover(root: Path | str) -> DaemonClientJournal | None:
    """Return a client for a daemon serving ``root``, or ``None`` if none can be trusted.

    Confirms, via the ``info`` handshake, that a daemon is listening, speaks this protocol version,
    and serves exactly this resolved root (guarding against a hash collision or a socket reused for a
    different tree) before handing back a proxy.
    """
    resolved = _resolve(root)
    try:
        sock_path = socket_path(resolved)
    except InsecureRuntimeDir:
        # An untrustworthy runtime dir means we cannot locate a socket we would trust; fall back.
        return None
    if not sock_path.exists():
        return None
    response = _call(sock_path, {"op": "info"})
    if response is None or not response.get("ok"):
        return None
    if response.get("protocol") != _PROTOCOL:
        return None
    if response.get("root") != resolved:
        return None
    return DaemonClientJournal(resolved, sock_path)


class DaemonClientJournal:
    """A :class:`~housekeeper.delta.journal.ChangeJournal` backed by a watch daemon over a socket.

    Owns no OS resources of its own: each method opens a fresh connection, so any number of these can
    be used concurrently from the same or different processes. Fails closed — an unreachable daemon
    yields an empty volume / cursor and a :class:`JournalGap` for ``changed_directories``, so the scan
    falls back to a full walk rather than trusting a half-answer.
    """

    capabilities = JournalCapabilities(durable_volume_id=True, reports_directories=True)

    def __init__(self, resolved_root: str, sock_path: Path):
        self._root = resolved_root
        self._sock_path = sock_path
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """A socket proxy owns no persistent resources; mark it done so callers can treat it alike."""
        self._closed = True

    def volume_id(self) -> str | None:
        response = self._call({"op": "volume"})
        if response is None or not response.get("ok"):
            return None
        value = response.get("value")
        return value if isinstance(value, str) else None

    def current_cursor(self) -> str:
        response = self._call({"op": "cursor"})
        if response is None or not response.get("ok"):
            # No cursor we can trust: an empty cursor stores as "no position" -> next scan is a full
            # walk, which is the safe fallback when the daemon cannot be reached.
            return ""
        value = response.get("value")
        return value if isinstance(value, str) else ""

    def changed_directories(self, cursor: str) -> Iterable[str]:
        response = self._call({"op": "changed", "cursor": cursor})
        if response is None:
            raise JournalGap("watch daemon is unreachable")
        if not response.get("ok"):
            raise JournalGap(response.get("gap") or "watch daemon reported a gap")
        value = response.get("value")
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise JournalGap("watch daemon returned a malformed directory list")
        return value

    def _call(self, request: dict) -> dict | None:
        if self._closed:
            return None
        return _call(self._sock_path, request)
