"""Publish a verified, exclusive copy before removing a source in a trusted directory."""

import errno
import os
import stat
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .hashing import new_hasher

_BLOCK = 8 * 1024 * 1024


def file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
    )


def regular_file(path: Path) -> os.stat_result:
    """Reject symlinks in existing ancestors as well as at the leaf."""
    if path.parent.resolve(strict=True) != path.absolute().parent:
        raise ValueError(f"unsafe parent directory for {path}")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"not a regular file: {path}")
    return info


def require_transfer_support() -> None:
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise OSError("safe transfers require no-follow directory handles on this platform")


def _copy_attributes(source: int, destination: int) -> None:
    """Preserve Linux user attributes and POSIX access ACLs where available."""
    if not hasattr(os, "listxattr"):
        return
    try:
        names = os.listxattr(source)
    except OSError as exc:
        if exc.errno == errno.ENOTSUP:
            return
        raise
    for name in names:
        if name.startswith("user.") or name == "system.posix_acl_access":
            get_attr = getattr(os, "getxattr", None)
            set_attr = getattr(os, "setxattr", None)
            if get_attr is None or set_attr is None:
                raise OSError("cannot preserve extended attributes on this platform")
            set_attr(destination, name, get_attr(source, name))


@contextmanager
def _parent(path: Path, create: bool) -> Iterator[int]:
    """Anchor every lookup, including mkdir, to a directory opened without following links."""
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise ValueError(f"unsafe transfer path: {path}")
    require_transfer_support()
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(component, 0o700, dir_fd=fd)
                os.fsync(fd)
                child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def verified_transfer(
    source: Path,
    destination: Path,
    algorithm: str,
    expected: str,
    original: os.stat_result,
    before_remove: Callable[[], None],
) -> str | None:
    """Copy and hash the same descriptor, verify staged bytes, publish without replacement.

    A failure after publication leaves a complete second copy. Never clean up the public
    path on error, since another process may already have replaced it.
    """
    with _parent(source, False) as src, _parent(destination, True) as dst:
        source_fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src)
        with os.fdopen(source_fd, "rb") as reader:
            if original.st_nlink != 1 or file_identity(os.fstat(source_fd)) != file_identity(
                original
            ):
                raise ValueError("hard-linked or changed source")
            temp = f".housekeeper-{uuid.uuid4().hex}.tmp"
            fd = os.open(
                temp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dst
            )
            with os.fdopen(fd, "w+b") as writer:
                try:
                    digest = new_hasher(algorithm)
                    while block := reader.read(_BLOCK):
                        digest.update(block)
                        writer.write(block)
                    if digest.hexdigest() != expected:
                        raise ValueError("source hash mismatch")
                    writer.seek(0)
                    verified = new_hasher(algorithm)
                    while block := writer.read(_BLOCK):
                        verified.update(block)
                    if verified.hexdigest() != expected:
                        raise OSError("destination verification failed")
                    os.fchmod(fd, stat.S_IMODE(original.st_mode) & 0o777)
                    _copy_attributes(source_fd, fd)
                    os.utime(fd, ns=(original.st_atime_ns, original.st_mtime_ns))
                    os.fsync(fd)
                    staged = os.fstat(fd)
                    os.link(
                        temp,
                        destination.name,
                        src_dir_fd=dst,
                        dst_dir_fd=dst,
                        follow_symlinks=False,
                    )
                finally:
                    os.unlink(temp, dir_fd=dst)
                os.fsync(dst)
                current = os.fstat(fd)
                if (current.st_size, current.st_mtime_ns, current.st_nlink) != (
                    staged.st_size,
                    staged.st_mtime_ns,
                    1,
                ):
                    raise ValueError("published file changed during transfer")
                published = file_identity(current)
                before_remove()
                if file_identity(regular_file(destination)) != published:
                    raise ValueError("destination changed during verification")
                if file_identity(regular_file(source)) != file_identity(original):
                    raise ValueError("source changed during verification")
                if file_identity(
                    os.stat(source.name, dir_fd=src, follow_symlinks=False)
                ) != file_identity(original):
                    raise ValueError("source replaced during verification")
                os.unlink(source.name, dir_fd=src)
                try:
                    os.fsync(src)
                except OSError as exc:
                    # Removal already happened. Keep the record restorable.
                    return f"source removed but directory sync failed: {exc}"
                return None
