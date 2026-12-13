"""Recursive Linux change journal built on ``inotify`` through stdlib ``ctypes``.

No third-party dependency and no privilege: ``inotify`` is available to any user and the watch limit
(``/proc/sys/fs/inotify/max_user_watches``) is per-user, not a capability. The journal only ever
*narrows which directories a scan re-enumerates*; it never authorises skipping verification, and the
moment it cannot prove it accounted for an interval it raises :class:`JournalGap` so the caller does a
full walk instead.

Coverage model
--------------
``inotify`` is not recursive, so at start-up a watch is placed on the root and on every directory
beneath it, and a background reader drains the kernel queue for the life of the session. A new
subdirectory is watched the moment it is created, and — because files may have been created inside it
before the watch was added — the whole new subtree is marked changed so the walk re-reads it. Changes
accumulate in memory keyed by directory, with a monotonic sequence number per event, so a later scan
can ask for only what changed since its cursor.

Continuity is *within one running process only*. ``inotify`` sees nothing that happens while no
process is watching, so a cursor is fenced to the session that minted it (a random per-session token):
after a restart the stored cursor no longer matches and the next scan is a full walk. For coverage
that survives a restart, use the persistent change-feed adapter in :mod:`.journal_runtime` instead.

What makes the journal refuse (``JournalGap`` -> full walk)
----------------------------------------------------------
* a kernel queue overflow (``IN_Q_OVERFLOW``) — events were dropped;
* an unmount (``IN_UNMOUNT``) of the watched filesystem;
* a directory rename or move anywhere in the tree — it rewrites the relative paths of a whole subtree
  and invalidates the watch-descriptor map, so it is refused rather than tracked wrong;
* an unwatchable or unreadable subtree (watch limit, permission) — a subtree we cannot watch is a
  subtree whose changes we cannot see;
* the root itself being deleted, moved or unmounted;
* an event we cannot place in the tree;
* a cursor minted by another session (another process) or that is unparseable.

Symlinks are never followed: watches are added with ``IN_DONT_FOLLOW`` and the setup walk descends
real directories only (``is_dir(follow_symlinks=False)``), matching a conservative scanner that does
not recurse through symlinks.

Directory contract (see also :func:`housekeeper.delta.journal.directories_to_visit`)
-----------------------------------------------------------------------------------
``changed_directories(cursor)`` returns relative, ``/``-separated directory paths (``""`` is the
root). Only directly affected directories are reported: a directory is included when its own
metadata changed, its direct child set changed, a direct child file was modified, or it is newly
present (together with every directory beneath it). Ancestors are **not** marked, so a nested edit
never falsely marks ``""`` (which the scanner treats as a full walk); ``""`` is reported only when
the root directory itself is directly affected. A deletion surfaces as a change to the containing
directory; the caller spots the vanished child (and its subtree) by diffing that directory against
the previous inventory.
"""

from __future__ import annotations

import ctypes
import errno
import os
import select
import struct
import threading
from collections.abc import Iterable
from pathlib import Path

from ..path_utils import is_within, normalize_absolute_path
from .journal import JournalCapabilities, JournalGap, encode_cursor, new_session_token, split_cursor

# ----------------------------------------------------------------- inotify constants
# From uapi/linux/inotify.h. Event masks:
IN_MODIFY = 0x00000002
IN_ATTRIB = 0x00000004
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_UNMOUNT = 0x00002000
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000
IN_ONLYDIR = 0x01000000
IN_DONT_FOLLOW = 0x02000000
IN_EXCL_UNLINK = 0x04000000
IN_ISDIR = 0x40000000

# inotify_init1 flags (= O_NONBLOCK / O_CLOEXEC):
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000

#: Everything that can change a directory's contents or metadata. ``IN_ONLYDIR`` makes a watch on a
#: non-directory fail (we only watch directories); ``IN_DONT_FOLLOW`` refuses to watch through a
#: symlink; ``IN_EXCL_UNLINK`` drops the noise of events on already-unlinked children.
_WATCH_MASK = (
    IN_MODIFY
    | IN_ATTRIB
    | IN_CREATE
    | IN_DELETE
    | IN_MOVED_FROM
    | IN_MOVED_TO
    | IN_DELETE_SELF
    | IN_MOVE_SELF
    | IN_ONLYDIR
    | IN_DONT_FOLLOW
    | IN_EXCL_UNLINK
)

#: ``struct inotify_event`` fixed header: int wd, uint32 mask, uint32 cookie, uint32 len.
_EVENT_HEADER = struct.Struct("iIII")
_READ_SIZE = 1 << 16


def _load_libc() -> ctypes.CDLL:
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.inotify_init1.argtypes = [ctypes.c_int]
    libc.inotify_init1.restype = ctypes.c_int
    libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    libc.inotify_add_watch.restype = ctypes.c_int
    libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.inotify_rm_watch.restype = ctypes.c_int
    return libc


# ------------------------------------------------------------------- volume identity


def _unescape_mountinfo(field: str) -> str:
    """Decode the ``\\ooo`` octal escapes ``/proc/self/mountinfo`` uses for space, tab, newline, ``\\``."""
    if "\\" not in field:
        return field
    out: list[str] = []
    i = 0
    while i < len(field):
        if field[i] == "\\" and i + 4 <= len(field) and field[i + 1 : i + 4].isdigit():
            try:
                out.append(chr(int(field[i + 1 : i + 4], 8)))
                i += 4
                continue
            except ValueError:
                pass
        out.append(field[i])
        i += 1
    return "".join(out)


def _mountinfo_identity(st_dev: int) -> str | None:
    """``"<fstype>:<source>"`` for the mount backing device ``st_dev``, or ``None`` if not found.

    ``st_dev`` is the device the root sits on; matching it to the ``major:minor`` field of
    ``/proc/self/mountinfo`` names the backing device and filesystem type, which (unlike the bare
    device number) meaningfully identify *the volume*. Pure file reads: no subprocess, no privilege.
    """
    want = f"{os.major(st_dev)}:{os.minor(st_dev)}"
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as handle:
            for line in handle:
                head, separator, tail = line.partition(" - ")
                if not separator:
                    continue
                left = head.split()
                if len(left) < 5 or left[2] != want:
                    continue
                right = tail.split()
                if len(right) < 2:
                    continue
                return f"{right[0]}:{_unescape_mountinfo(right[1])}"
    except OSError:
        return None
    return None


def durable_volume_id(root: Path | str) -> str | None:
    """A stable identity for the volume ``root`` lives on, or ``None`` if it cannot be stat'd.

    ``None`` makes :func:`directories_to_visit` treat the volume as mismatched (a full walk). The id
    combines the device number with the backing device and filesystem type from ``mountinfo`` so a
    remount of a different filesystem at the same path reads as a different volume.
    """
    try:
        stat = os.stat(os.path.realpath(os.fspath(root)))
    except OSError:
        return None
    base = f"dev:{os.major(stat.st_dev)}:{os.minor(stat.st_dev)}"
    extra = _mountinfo_identity(stat.st_dev)
    return base if extra is None else f"{base}:{extra}"


class InotifyJournal:
    """A process-lifetime recursive inotify session for one directory tree.

    Construct it to start watching; call :meth:`close` (or let :mod:`.journal_runtime` close it at
    exit) to stop the reader thread and release the descriptors. All public reads are safe to call
    from another thread while the reader runs.
    """

    capabilities = JournalCapabilities(durable_volume_id=True, reports_directories=True)

    def __init__(self, root: Path | str):
        resolved = os.path.realpath(normalize_absolute_path(Path(root)))
        if not os.path.isdir(resolved):
            raise NotADirectoryError(f"journal root is not a directory: {resolved}")
        self._root = Path(resolved)
        self._root_str = resolved
        self._token = new_session_token()

        self._lock = threading.RLock()
        self._changed: dict[str, int] = {}
        self._seq = 0
        self._broken: str | None = None
        self._wd_to_rel: dict[int, str] = {}
        self._rel_to_wd: dict[str, int] = {}
        self._deleted_wds: set[int] = set()
        self._closed = False

        self._libc = _load_libc()
        fd = self._libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), "inotify_init1")
        self._fd = fd
        self._stop_r = self._stop_w = -1
        self._thread: threading.Thread | None = None
        try:
            self._stop_r, self._stop_w = os.pipe()
            # Build the whole watch set before starting the reader: the session then covers the entire
            # tree from the first cursor on. A watch we could not add poisons the session — we cannot
            # vouch for an unwatched subtree — so every cursor then falls back to a full walk.
            self._add_tree(self._root_str, mark=False, seq=None)
            if self._broken is None and "" not in self._rel_to_wd:
                # The root vanished mid-build: without its watch we see nothing, so fail closed.
                self._broken = "journal root disappeared during setup"
            self._thread = threading.Thread(
                target=self._run, name=f"inotify:{self._root_str}", daemon=True
            )
            self._thread.start()
        except BaseException:
            self._teardown()
            raise

    # --------------------------------------------------------------- ChangeJournal API

    @property
    def closed(self) -> bool:
        return self._closed

    def volume_id(self) -> str | None:
        return durable_volume_id(self._root_str)

    def current_cursor(self) -> str:
        """The journal's current position. Capture it *before* a walk; persist it only after the walk
        completes and verifies, so a change racing the walk is re-reported next time, never lost."""
        with self._lock:
            if not self._closed:
                self._drain()
            return encode_cursor(self._token, self._seq)

    def changed_directories(self, cursor: str) -> Iterable[str]:
        namespace, position = split_cursor(cursor)
        with self._lock:
            if self._closed:
                raise JournalGap("journal session is closed")
            if namespace != self._token:
                raise JournalGap("cursor belongs to a different journal session")
            self._drain()
            if self._broken is not None:
                raise JournalGap(f"journal cannot vouch for the interval: {self._broken}")
            if position < 0 or position > self._seq:
                raise JournalGap("cursor is out of range for the journal")
            return [rel for rel, seq in self._changed.items() if seq >= position]

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._teardown()

    # ------------------------------------------------------------------- bookkeeping

    def _rel(self, abspath: str) -> str:
        rel = os.path.relpath(abspath, self._root_str)
        return "" if rel == "." else rel

    def _abspath(self, rel: str) -> str:
        return self._root_str if rel == "" else os.path.join(self._root_str, rel)

    def _mark_broken(self, reason: str) -> None:
        with self._lock:
            if self._broken is None:
                self._broken = reason

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    def _touch(self, rel: str, seq: int) -> None:
        """Record that ``rel`` itself changed at ``seq`` (without marking ancestors)."""
        if seq > self._changed.get(rel, -1):
            self._changed[rel] = seq

    def _forget(self, wd: int) -> str | None:
        rel = self._wd_to_rel.pop(wd, None)
        if rel is not None and self._rel_to_wd.get(rel) == wd:
            self._rel_to_wd.pop(rel, None)
        return rel

    # ------------------------------------------------------------------- watch set-up

    def _add_watch(self, abspath: str) -> str:
        """Add one directory watch. Returns ``"ok"``, ``"gone"`` (vanished, skip) or ``"broken"``."""
        if not is_within(Path(abspath), self._root):
            self._mark_broken("watch path escaped the journal root")
            return "broken"
        wd = self._libc.inotify_add_watch(self._fd, os.fsencode(abspath), _WATCH_MASK)
        if wd < 0:
            err = ctypes.get_errno()
            # The directory disappeared between discovery and the watch call: its parent's watch will
            # report the deletion, so this is not a loss of coverage. Anything else (watch limit,
            # permission, a symlink we refused to follow) leaves a subtree unwatched.
            if err in (errno.ENOENT, errno.ENOTDIR):
                return "gone"
            self._mark_broken(f"inotify_add_watch failed ({os.strerror(err)})")
            return "broken"
        rel = self._rel(abspath)
        prev_rel = self._wd_to_rel.get(wd)
        if prev_rel is not None and prev_rel != rel:
            self._mark_broken("watch descriptor aliased across two directories")
            return "broken"
        self._deleted_wds.discard(wd)
        self._wd_to_rel[wd] = rel
        self._rel_to_wd[rel] = wd
        return "ok"

    def _add_tree(self, abspath: str, *, mark: bool, seq: int | None) -> None:
        """Watch ``abspath`` and every real directory beneath it (iteratively, no recursion limit).

        The watch on a directory is added *before* its children are listed, so a child created during
        the walk is seen either in the listing or as a later ``IN_CREATE`` — never missed. With
        ``mark`` each watched directory is recorded changed at ``seq`` (used for a freshly created
        subtree, whose pre-existing contents were never observed). An unreadable directory poisons the
        session: its contents are invisible to us, so we cannot vouch for the subtree.
        """
        stack = [abspath]
        while stack:
            current = stack.pop()
            status = self._add_watch(current)
            if status == "broken":
                return
            if status == "gone":
                continue
            if mark and seq is not None:
                self._touch(self._rel(current), seq)
            try:
                children: list[str] = []
                with os.scandir(current) as iterator:
                    for entry in iterator:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                children.append(entry.path)
                        except OSError:
                            continue
                stack.extend(children)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                self._mark_broken("directory became unreadable during watch setup")
                return

    # ----------------------------------------------------------------- event handling

    def _handle(self, wd: int, mask: int, name: str) -> None:
        """Fold one parsed inotify event into the changed-directory state. Call under ``self._lock``.

        Also exercised directly by tests to simulate a dropped-event gap or an unmount without root.
        """
        if self._broken is not None:
            return
        if mask & IN_Q_OVERFLOW:
            self._mark_broken("inotify queue overflowed; events were dropped")
            return
        if mask & IN_UNMOUNT:
            self._mark_broken("watched filesystem was unmounted")
            return
        if mask & IN_IGNORED:
            rel = self._forget(wd)
            was_deleted = wd in self._deleted_wds
            self._deleted_wds.discard(wd)
            if rel is None:
                self._mark_broken("unexpected watch removal for an unknown watch")
            elif rel == "":
                self._mark_broken("the journal root watch was removed")
            elif not was_deleted:
                self._mark_broken("a watched directory lost its inotify watch")
            return
        rel = self._wd_to_rel.get(wd)
        if rel is None:
            self._mark_broken("event for an unknown watch; cannot place it in the tree")
            return
        is_dir = bool(mask & IN_ISDIR)
        # A directory rename/move rewrites a whole subtree's relative paths and the wd->path map; refuse.
        if is_dir and (mask & (IN_MOVED_FROM | IN_MOVED_TO)):
            self._mark_broken("a directory was renamed or moved within the tree")
            return
        if mask & IN_MOVE_SELF:
            self._mark_broken("a watched directory was renamed or moved")
            return
        if mask & IN_DELETE_SELF:
            if rel == "":
                self._mark_broken("the journal root was deleted")
                return
            # A non-root directory's deletion is already recorded against its parent; record that
            # its following IN_IGNORED watch removal is expected.
            self._deleted_wds.add(wd)
            return
        seq = self._next_seq()
        self._touch(rel, seq)
        # A freshly created (not moved-in) subdirectory: watch it and mark the whole new subtree
        # changed, since it may already hold entries whose creation we never saw.
        if is_dir and (mask & IN_CREATE) and name:
            self._add_tree(os.path.join(self._abspath(rel), name), mark=True, seq=seq)

    def _process(self, data: bytes) -> None:
        offset = 0
        size = len(data)
        with self._lock:
            while offset + _EVENT_HEADER.size <= size:
                wd, mask, _cookie, length = _EVENT_HEADER.unpack_from(data, offset)
                offset += _EVENT_HEADER.size
                if offset + length > size:
                    self._mark_broken("truncated inotify event record")
                    return
                raw = data[offset : offset + length]
                offset += length
                name = os.fsdecode(raw.split(b"\x00", 1)[0]) if length else ""
                self._handle(wd, mask, name)

    def _drain(self) -> None:
        with self._lock:
            if self._closed or self._fd < 0:
                return
            while True:
                try:
                    data = os.read(self._fd, _READ_SIZE)
                except BlockingIOError:
                    return
                except OSError as exc:
                    if exc.errno == errno.EINTR:
                        continue
                    self._mark_broken(f"inotify read failed ({exc})")
                    return
                if not data:
                    return
                self._process(data)

    def _run(self) -> None:
        poller = select.poll()
        poller.register(self._fd, select.POLLIN)
        poller.register(self._stop_r, select.POLLIN)
        while not self._closed:
            try:
                ready = poller.poll()
            except OSError:
                if self._closed:
                    return
                continue
            if any(fd == self._stop_r for fd, _ in ready):
                return
            for fd, flags in ready:
                if fd == self._fd:
                    if self._closed:
                        return
                    if flags & (select.POLLERR | select.POLLNVAL):
                        self._mark_broken("inotify descriptor error")
                        return
                    self._drain()

    def _teardown(self) -> None:
        with self._lock:
            self._closed = True
        if self._stop_w != -1:
            try:
                os.write(self._stop_w, b"\0")
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        with self._lock:
            for attr in ("_fd", "_stop_r", "_stop_w"):
                fd = getattr(self, attr, -1)
                if fd is not None and fd != -1:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    setattr(self, attr, -1)
