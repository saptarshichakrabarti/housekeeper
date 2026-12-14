"""Cross-process, per-workspace exclusion for anything that moves or restores files.

One advisory ``flock`` on ``<workspace>/transfer.lock``. Re-entrant per thread so plan execution can
call the legacy mover while already holding it. The kernel drops the lock when the process dies, so
a crash never leaves a stale lock. Non-blocking: a second operation fails fast instead of queuing.
"""

import threading
from contextlib import contextmanager
from pathlib import Path

_held = threading.local()


class TransferBusy(ValueError):
    """Another transfer or restore holds the workspace lock."""


@contextmanager
def transfer_lock(workspace: Path):
    from .verified_transfer import require_transfer_support

    require_transfer_support()
    import fcntl

    workspace = Path(workspace).resolve()
    depth = getattr(_held, "depth", None)
    if depth is None:
        depth = _held.depth = {}
    if depth.get(workspace):
        depth[workspace] += 1
        try:
            yield
        finally:
            depth[workspace] -= 1
        return
    workspace.mkdir(parents=True, exist_ok=True)
    with (workspace / "transfer.lock").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise TransferBusy("another transfer or restore is in progress") from None
        depth[workspace] = 1
        try:
            yield
        finally:
            depth[workspace] = 0
