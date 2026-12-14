"""Guarded, read-only evidence reads shared by History reconciliation and restore preview.

Every path is walked component by component from a directory file descriptor with
``O_NOFOLLOW``, so a symlink anywhere on the path is refused and a swap between check and read
cannot redirect the read. The final file is opened once; its type, link count, size and hash are
all taken from that descriptor, and the directory entry is compared again afterwards. Nothing is
created, written, renamed or removed.

States returned by :func:`probe`:

* ``VERIFIED`` / ``MISMATCH`` - content (and size, when given) compared with the expectation.
* ``PRESENT_UNVERIFIED`` - regular file, no expected hash to compare.
* ``ABSENT`` - the final component is missing in a directory that was reached.
* ``UNAVAILABLE`` - cannot be inspected (missing parent, I/O or permission error). Never proof of absence.
* ``UNSAFE`` - link, special file, multiple hard links, relative path, or changed while being read.
"""

import errno
import os
import stat
from pathlib import Path

from .hashing import new_hasher

READ_BLOCK = 1 << 20
MAX_RECEIPT_BYTES = 64 * 1024 * 1024

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_UNSAFE_ERRNOS = {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", errno.ELOOP)}


class GuardedError(Exception):
    def __init__(self, state: str):
        super().__init__(state)
        self.state = state


def _open_chain(path: str, anchor: str | None) -> tuple[int, str]:
    """Return ``(dir_fd, final_name)``. Caller closes ``dir_fd``. Raises ``GuardedError``."""
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise GuardedError("UNAVAILABLE")
    if anchor is None:
        if not os.path.isabs(path):
            raise GuardedError("UNSAFE")
        parts = [p for p in Path(path).parts[1:]]
        start = os.sep
    else:
        rel = Path(path)
        if rel.is_absolute() or ".." in rel.parts:
            raise GuardedError("UNSAFE")
        parts = list(rel.parts)
        start = anchor
    if not parts or any(p in {"", ".", ".."} for p in parts):
        raise GuardedError("UNSAFE")
    try:
        fd = os.open(start, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except FileNotFoundError:
        raise GuardedError("UNAVAILABLE") from None
    except OSError:
        raise GuardedError("UNAVAILABLE") from None
    try:
        for name in parts[:-1]:
            try:
                nxt = os.open(name, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                raise GuardedError("UNAVAILABLE") from None  # maybe an unmounted volume
            except OSError as exc:
                raise GuardedError("UNSAFE" if exc.errno in _UNSAFE_ERRNOS else "UNAVAILABLE") from None
            os.close(fd)
            fd = nxt
        return fd, parts[-1]
    except BaseException:
        os.close(fd)
        raise


def _identity(st: os.stat_result) -> tuple:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


class _Opened:
    """An open regular file anchored in its parent directory. Use as a context manager."""

    def __init__(self, path: str, anchor: str | None = None):
        self.state = "OK"
        self.fd = self.dir_fd = -1
        self.name = ""
        self.stat: os.stat_result | None = None
        try:
            self.dir_fd, self.name = _open_chain(path, anchor)
            try:
                self.fd = os.open(self.name, _FILE_FLAGS, dir_fd=self.dir_fd)
            except FileNotFoundError:
                self.state = "ABSENT"
                return
            except OSError as exc:
                self.state = "UNSAFE" if exc.errno in _UNSAFE_ERRNOS else "UNAVAILABLE"
                return
            self.stat = os.fstat(self.fd)
            if not stat.S_ISREG(self.stat.st_mode) or self.stat.st_nlink != 1:
                self.state = "UNSAFE"
        except GuardedError as exc:
            self.state = exc.state
        except OSError:
            self.state = "UNAVAILABLE"

    def unchanged(self) -> bool:
        """Same directory entry, same file, same size and mtime as when opened."""
        if self.stat is None:
            return False
        try:
            now = os.fstat(self.fd)
            entry = os.stat(self.name, dir_fd=self.dir_fd, follow_symlinks=False)
        except OSError:
            return False
        return (
            _identity(now) == _identity(self.stat)
            and (entry.st_dev, entry.st_ino) == (self.stat.st_dev, self.stat.st_ino)
            and now.st_nlink == 1
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for fd in (self.fd, self.dir_fd):
            if fd >= 0:
                os.close(fd)
        self.fd = self.dir_fd = -1


def probe(path: str, algorithm: str, expected: str | None, expected_size: int | None = None) -> dict:
    """Guarded look at one absolute path. Result always has ``state``; identity fields when read."""
    with _Opened(path) as f:
        if f.state != "OK":
            return {"state": f.state}
        st = f.stat
        info = {"size": st.st_size, "dev": st.st_dev, "ino": st.st_ino, "mtime_ns": st.st_mtime_ns}
        if expected_size is not None and st.st_size != expected_size:
            return {"state": "MISMATCH", "reason": "size", **info}
        if not expected:
            return {"state": "PRESENT_UNVERIFIED", **info}
        try:
            hasher = new_hasher(algorithm)
            read = 0
            while True:
                block = os.read(f.fd, READ_BLOCK)
                if not block:
                    break
                read += len(block)
                hasher.update(block)
        except (OSError, ValueError):
            return {"state": "UNAVAILABLE", **info}
        if read != st.st_size or not f.unchanged():
            return {"state": "UNSAFE", "reason": "changed while read", **info}
        digest = hasher.hexdigest()
        return {"state": "VERIFIED" if digest == expected else "MISMATCH", "digest": digest, **info}


def presence(relative: str, anchor: Path) -> str:
    """State of a workspace file (``OK`` regular file, ``ABSENT``, ``UNAVAILABLE``, ``UNSAFE``); no read."""
    with _Opened(relative, str(anchor.resolve())) as f:
        return f.state


def read_receipt(relative: str, anchor: Path, limit: int = MAX_RECEIPT_BYTES) -> tuple[str, bytes]:
    """Read a workspace file (e.g. ``manifests/<run>.jsonl``) through ``anchor`` without links.

    Returns ``(state, data)``: ``OK`` with bytes, ``ABSENT``, ``UNAVAILABLE``, ``UNSAFE`` or
    ``TOO_LARGE`` (data empty). The anchor is the workspace directory itself and is trusted.
    """
    with _Opened(relative, str(anchor.resolve())) as f:
        if f.state != "OK":
            return f.state, b""
        if f.stat.st_size > limit:
            return "TOO_LARGE", b""
        try:
            chunks, total = [], 0
            while True:
                block = os.read(f.fd, READ_BLOCK)
                if not block:
                    break
                total += len(block)
                if total > limit:
                    return "TOO_LARGE", b""
                chunks.append(block)
        except OSError:
            return "UNAVAILABLE", b""
        if not f.unchanged():
            return "UNSAFE", b""
        return "OK", b"".join(chunks)
