"""Streamed directory enumeration through the native acceleration core, with a Python fallback.

``native_names`` yields the entry names of one directory, read in bounded chunks from the native
``housekeeper-core`` over the JSONL acceleration protocol. It is a *prototype*: it enumerates names
only (not stat metadata), and it exists beside — not in place of — ``os.scandir``.

The contract is deliberately narrow so the caller can fall back safely:

* If the native backend is absent or does not advertise the streamed readdir capability,
  ``native_names`` raises :class:`NotImplementedError` *before yielding anything* (it is raised
  eagerly, at the call, not deferred to the first ``next``). The caller then uses its own
  ``os.scandir`` traversal.
* If the backend is present but the directory itself cannot be read, ``native_names`` raises the
  :class:`OSError` that ``os.scandir`` would have raised. The directory is never silently treated as
  empty, and no entry is ever silently skipped — a per-entry readdir failure is surfaced too.
* Names cross the protocol as hex-encoded raw bytes, so a non-UTF-8 filename round-trips to exactly
  the surrogate-escaped ``str`` that ``os.scandir`` produces for it.

The backend process is reused per thread (spawning one per directory dominated the work it saves),
and its directory handle is always released — on normal completion, on error, and on cancellation
(the generator being closed before it is exhausted).
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..acceleration.capability_detection import detect_backend

_LOG = logging.getLogger(__name__)

# Operations the backend must advertise for the streamed walk to be usable. Negotiated from the
# backend's own ``capabilities`` reply rather than assumed from its type, so any conforming backend
# (including a future one) is accepted and a core too old to speak readdir is declined cleanly.
_REQUIRED_OPERATIONS = ("readdir_open", "readdir_next", "readdir_close")

# Per-thread backend cache. The acceleration subprocess speaks over a single pipe and is not safe to
# share across threads, so each thread gets its own; parallel traversal therefore stays correct.
# ``_UNAVAILABLE`` is a sticky sentinel: once a thread finds the native path unusable it stops
# re-probing (and re-spawning) for the rest of its life, always taking the Python fallback.
_UNAVAILABLE = object()
_local = threading.local()


def _advertises_readdir(backend: Any) -> bool:
    """Capability negotiation: the backend must speak ``request_raw`` and advertise every readdir op."""
    if not callable(getattr(backend, "request_raw", None)):
        return False
    try:
        capabilities = backend.capabilities()
    except (OSError, RuntimeError, ValueError):
        return False
    operations = set(capabilities.get("operations", ()))
    return all(operation in operations for operation in _REQUIRED_OPERATIONS)


def _close_quietly(backend: Any) -> None:
    close = getattr(backend, "close", None)
    if callable(close):
        try:
            close()
        except (OSError, RuntimeError, ValueError):
            # Best-effort teardown of a backend being discarded: a failure to close the pipe changes
            # nothing for the caller, so note it at debug and move on.
            _LOG.debug("native readdir backend close failed during teardown", exc_info=True)


def _backend_is_alive(backend: Any) -> bool:
    alive = getattr(backend, "is_alive", None)
    return bool(alive()) if callable(alive) else True


def _thread_backend() -> Any:
    """Return this thread's readdir-capable backend, or raise ``NotImplementedError``.

    The determination — and any failure of it — is cached for the life of the thread.
    """
    cached = getattr(_local, "backend", None)
    if cached is _UNAVAILABLE:
        raise NotImplementedError("native readdir backend is unavailable")
    if cached is not None and _backend_is_alive(cached):
        return cached
    backend = detect_backend()
    if not _advertises_readdir(backend):
        _close_quietly(backend)
        _local.backend = _UNAVAILABLE
        raise NotImplementedError("native backend does not advertise streamed readdir")
    _local.backend = backend
    return backend


def _mark_thread_unavailable() -> None:
    """Disable the native path for this thread after a transport failure — prefer the safe fallback."""
    cached = getattr(_local, "backend", None)
    if cached is not None and cached is not _UNAVAILABLE:
        _close_quietly(cached)
    _local.backend = _UNAVAILABLE


def reset_backends() -> None:
    """Drop this thread's cached backend. For tests that re-point ``detect_backend``."""
    cached = getattr(_local, "backend", None)
    if cached is not None and cached is not _UNAVAILABLE:
        _close_quietly(cached)
    if hasattr(_local, "backend"):
        del _local.backend


def _oserror_from_reply(reply: dict[str, Any], directory: Path) -> OSError:
    """Rebuild the ``OSError`` the native core reported, preserving errno where it was given."""
    message = reply.get("error") or "native readdir failed"
    errno = reply.get("errno")
    filename = os.fspath(directory)
    if isinstance(errno, int):
        # The three-argument form dispatches to the right subclass (FileNotFoundError,
        # PermissionError, NotADirectoryError...), matching what os.scandir would have raised.
        return OSError(errno, message, filename)
    return OSError(f"{message}: {filename!r}")


def native_names(directory: Path, chunk_size: int) -> Iterator[str]:
    """Yield the entry names of ``directory``, streamed from the native core in ``chunk_size`` pieces.

    Raises :class:`NotImplementedError` — before any name is yielded — when the native backend is
    unavailable, so the caller can fall back to ``os.scandir``. The availability check is eager (at
    the call); the directory is opened when iteration begins, so the handle is always paired with the
    generator's cleanup. Raises :class:`OSError` — never a silent empty result — when the backend is
    present but the directory cannot be read.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")

    backend = _thread_backend()  # NotImplementedError here is raised before the first yield.
    return _stream_names(backend, directory, chunk_size)


def _stream_names(backend: Any, directory: Path, chunk_size: int) -> Iterator[str]:
    """Open the directory, pull bounded chunks until exhausted, and always release the handle.

    The open happens here (not in ``native_names``) so that a handle, once acquired, is guaranteed to
    be reached by the ``finally`` — including when the caller abandons the generator early.
    """
    # The directory path travels as hex-encoded raw bytes too: a non-UTF-8 parent name cannot be put
    # through a JSON string (it would be a lone surrogate), but its exact bytes round-trip as hex.
    try:
        opened = backend.request_raw("readdir_open", {"path_hex": os.fsencode(directory).hex()})
    except RuntimeError as exc:
        # The core broke before producing anything. Fall back rather than fail the walk; this is
        # still before any name was yielded, so the caller's NotImplementedError path applies.
        _mark_thread_unavailable()
        raise NotImplementedError(f"native readdir backend failed to start: {exc}") from exc

    if opened.get("status") != "ok":
        # A genuine filesystem error on this directory — surface it exactly as os.scandir would.
        raise _oserror_from_reply(opened, directory)

    handle = opened.get("handle")
    if not isinstance(handle, str):
        _mark_thread_unavailable()
        raise NotImplementedError("native readdir backend returned no handle")

    try:
        while True:
            try:
                reply = backend.request_raw(
                    "readdir_next", {"handle": handle, "chunk_size": chunk_size}
                )
            except RuntimeError as exc:
                # The transport died mid-stream. Do not silently truncate the directory — raise, so
                # the caller sees a failed walk rather than a directory that looks smaller than it is.
                raise OSError(f"native readdir backend failed mid-stream: {exc}") from exc
            if reply.get("status") != "ok":
                raise _oserror_from_reply(reply, directory)
            for encoded in reply.get("names_hex", ()):
                yield os.fsdecode(bytes.fromhex(encoded))
            if reply.get("done"):
                return
    finally:
        _release_handle(backend, handle)


def _release_handle(backend: Any, handle: str) -> None:
    """Close the directory handle. Safe on a finished stream, on error, and on early cancellation."""
    if not _backend_is_alive(backend):
        # The process is gone; the OS already reclaimed its open directory handles with it.
        return
    try:
        backend.request_raw("readdir_close", {"handle": handle})
    except (OSError, RuntimeError):
        pass  # Best effort — a lost close is reclaimed when the backend process eventually exits.
