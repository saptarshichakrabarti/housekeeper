"""Process-wide per-device I/O admission control, shared across roots and stages.

A read stage — identity hashing or sample elimination — asks the scheduler for permission to read a
file *before* it opens it, and releases that permission when the read finishes, including when it
fails or is cancelled. The scheduler bounds, per physical device:

* the number of concurrent readers (one on a rotational disk, where parallel reads are seeks rather
  than throughput; higher and adjustable on solid-state storage), and
* the total bytes those readers have reserved in flight, so two stages that happen to read the same
  drive cannot together pin more of the machine's memory than the operator allows.

There is one scheduler per process (:func:`get_io_scheduler`). Several stages, and several source
roots that live on the same device, go through the same per-device gate, so a device's read
concurrency is a *process-wide* budget rather than a per-stage one. This is what the plan means by
"shared across roots and stages within process".

Two deliberate conservativisms keep it from ever slowing a run down:

* **Unbounded is a pass-through.** An unregistered device, or one whose policy sets no limit, is not
  gated at all — no lock, no accounting — so default behaviour on unknown storage is unchanged. The
  scheduler never serialises a read it was not told to.
* **A single read always makes progress.** An item larger than the whole byte budget ("oversized")
  is admitted when the device is otherwise idle, so the budget can never deadlock a read that simply
  does not fit. Reservations are strictly first-come-first-served, so an oversized item waiting for
  the device to drain is never starved by a stream of smaller ones behind it.

Policy comes from the caller (it already resolved the storage profile) plus optional configuration
read, with :meth:`IoScheduler.from_config`, from the ``hashing`` section. No key is required: every
one has a default that reproduces today's behaviour. Keys (all optional, read via
``config.section("hashing").get("io_scheduler", {})``):

* ``enabled`` — ``"auto"`` (default), ``true`` or ``false``. ``"auto"``/``true`` apply the per-device
  reader bound (equal to the stage's own worker count, so a lone stage never blocks) and the byte
  budget when one is set; ``false`` makes every reservation a pass-through.
* ``max_inflight_bytes`` — per-device byte budget. When unset, :meth:`IoScheduler.from_config`
  applies :data:`DEFAULT_INFLIGHT_BYTES` (512 MiB) so a wide stage cannot pin unbounded memory on one
  drive; an explicit ``0`` means unbounded. (The bare :class:`IoScheduler` constructor still defaults
  to ``0``/unbounded; only ``from_config`` substitutes the bounded default.)
* ``max_readers`` — override the per-device reader count for solid-state classes; ``0`` (default)
  uses the storage profile's ``full_hash_workers``. Rotational and network devices are always one
  reader.
"""

from __future__ import annotations

import os
import threading
from collections import deque
from collections.abc import Hashable, Mapping
from typing import Any, Literal, Self

__all__ = [
    "IoScheduler",
    "device_key_for_entry",
    "device_key_for_path",
    "get_io_scheduler",
    "reset_io_scheduler",
]

#: Storage classes whose read concurrency is pinned to a single reader. Parallel reads on rotational
#: or network storage are competing seeks / round-trips, not throughput, so the per-device gate holds
#: them to one in-flight reader even if a stage would otherwise run several workers. The storage
#: profile already caps these at one worker; the gate makes that locality hold *across* stages too.
_SINGLE_READER_CLASSES = frozenset({"hdd", "network"})

_MISSING = object()
#: Stored for a device that needs no gating, so the policy is resolved once, not per reservation.
_UNBOUNDED = object()

#: Per-device in-flight byte budget applied by :meth:`IoScheduler.from_config` when the operator did
#: not configure ``hashing.io_scheduler.max_inflight_bytes``. A bounded default keeps a wide stage
#: from pinning unbounded memory on one drive; an explicit ``0`` in config (or in the constructor)
#: still means unlimited for operators who want the old pass-through accounting.
DEFAULT_INFLIGHT_BYTES = 512 * 1024 * 1024


def _is_enabled(value: Any) -> bool:
    """Whether a configured ``enabled`` value turns the scheduler on. ``"auto"`` counts as on."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"auto", "on", "true", "yes", "1", "enabled"}


def _entry_field(entry: Mapping[str, Any], key: str) -> Any:
    """Read ``key`` from a dict or ``sqlite3.Row``, returning ``None`` when it is absent."""
    try:
        return entry[key]
    except (IndexError, KeyError, TypeError):
        return None


def device_key_for_path(path: Any) -> Hashable:
    """A gate key from a real filesystem path: its device number, or a shared fallback."""
    try:
        return ("dev", int(os.stat(os.fspath(path)).st_dev))
    except (OSError, TypeError, ValueError):
        return ("unknown",)


def device_key_for_entry(entry: Mapping[str, Any], path: Any = None) -> Hashable:
    """A gate key for an inventory row: its recorded device number, else a live stat of its path.

    Keying by the physical device (``st_dev``) is what makes "one reader per rotational disk" mean
    one reader for the *drive*, shared by every stage and every source root that lives on it.
    """
    device = _entry_field(entry, "device_id")
    if device is not None:
        try:
            return ("dev", int(device))
        except (TypeError, ValueError):
            pass
    if path is None:
        path = _entry_field(entry, "absolute_path")
    if path is not None:
        return device_key_for_path(path)
    return ("unknown",)


class _DeviceGate:
    """One device's admission gate: at most ``max_readers`` readers and ``max_bytes`` in flight.

    First-come-first-served, so a large reservation waiting for the device to drain is not starved
    by smaller ones that arrived after it. An item larger than the whole budget is admitted only when
    the device is idle, which both honours the budget for everyone else and guarantees forward
    progress for a read that cannot fit.
    """

    __slots__ = (
        "_active",
        "_cond",
        "_inflight",
        "_max_bytes",
        "_max_readers",
        "_queue",
        "_ticket",
        "peak_inflight",
        "peak_readers",
    )

    def __init__(self, max_readers: int | None, max_bytes: int | None) -> None:
        self._cond = threading.Condition()
        self._max_readers = max_readers
        self._max_bytes = max_bytes
        self._active = 0
        self._inflight = 0
        self._queue: deque[int] = deque()
        self._ticket = 0
        self.peak_readers = 0
        self.peak_inflight = 0

    def _admittable(self, nbytes: int) -> bool:
        if self._max_readers is not None and self._active >= self._max_readers:
            return False
        if self._max_bytes is None:
            return True
        if self._inflight + nbytes <= self._max_bytes:
            return True
        # Oversized relative to the budget: let it through only when nothing else is in flight.
        return self._active == 0

    def acquire(self, nbytes: int) -> None:
        with self._cond:
            ticket = self._ticket
            self._ticket += 1
            self._queue.append(ticket)
            try:
                while not (self._queue[0] == ticket and self._admittable(nbytes)):
                    self._cond.wait()
            except BaseException:
                # Interrupted while waiting (cancellation): give up our place fairly and wake the
                # next waiter, which may now be admittable.
                try:
                    self._queue.remove(ticket)
                except ValueError:
                    pass
                self._cond.notify_all()
                raise
            self._queue.popleft()
            self._active += 1
            self._inflight += nbytes
            self.peak_readers = max(self.peak_readers, self._active)
            self.peak_inflight = max(self.peak_inflight, self._inflight)
            # A freed slot or budget may admit the following waiter as well; let it re-check.
            self._cond.notify_all()

    def release(self, nbytes: int) -> None:
        with self._cond:
            self._active -= 1
            self._inflight -= nbytes
            self._cond.notify_all()

    def snapshot(self) -> dict[str, int | None]:
        with self._cond:
            return {
                "active_readers": self._active,
                "inflight_bytes": self._inflight,
                "waiting": len(self._queue),
                "max_readers": self._max_readers,
                "max_inflight_bytes": self._max_bytes,
                "peak_readers": self.peak_readers,
                "peak_inflight_bytes": self.peak_inflight,
            }


class _Reservation:
    """A held reservation; releases on exit, whether the read returned, raised or was cancelled."""

    __slots__ = ("_gate", "_held", "_nbytes")

    def __init__(self, gate: _DeviceGate, nbytes: int) -> None:
        self._gate = gate
        self._nbytes = nbytes
        self._held = False

    def __enter__(self) -> Self:
        self._gate.acquire(self._nbytes)
        self._held = True
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        if self._held:
            self._held = False
            self._gate.release(self._nbytes)
        return False


class _NullReservation:
    """The pass-through reservation for an unbounded device: no lock, no accounting."""

    __slots__ = ()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        return False


_NOOP = _NullReservation()


class IoScheduler:
    """Per-device read admission, shared process-wide.

    Callers hold a reservation around the bytes they are about to read::

        with scheduler.reserve(key, size, storage_class="ssd", max_readers=8):
            ...read the file...

    ``reserve`` resolves (and caches) the gate for ``key`` the first time it is seen, from the
    storage class and worker count the caller already computed plus this scheduler's configuration.
    Subsequent reservations for the same device reuse that gate, so the bound is genuinely shared.
    """

    def __init__(
        self,
        *,
        enabled: Any = "auto",
        default_inflight_bytes: Any = 0,
        reader_override: Any = 0,
    ) -> None:
        self._enabled = _is_enabled(enabled)
        self._budget = max(0, int(default_inflight_bytes or 0))
        self._reader_override = max(0, int(reader_override or 0))
        self._gates: dict[Hashable, Any] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, config: Any) -> IoScheduler:
        """Build from the optional ``hashing.io_scheduler`` block; every key has a safe default."""
        io_cfg: Mapping[str, Any] = {}
        try:
            section = config.section("hashing")
            candidate = section.get("io_scheduler", {})
            io_cfg = candidate if isinstance(candidate, Mapping) else {}
        except (AttributeError, KeyError, TypeError):
            io_cfg = {}
        return cls(
            enabled=io_cfg.get("enabled", "auto"),
            default_inflight_bytes=io_cfg.get("max_inflight_bytes", DEFAULT_INFLIGHT_BYTES),
            reader_override=io_cfg.get("max_readers", 0),
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _policy(
        self, storage_class: str | None, max_readers: int | None
    ) -> tuple[int | None, int | None]:
        """Resolve ``(max_readers, max_inflight_bytes)`` for a device of this class.

        Disabled, or a class with no reader cap and no byte budget, yields ``(None, None)`` — a
        device the scheduler leaves entirely alone.
        """
        if not self._enabled:
            return (None, None)
        readers: int | None
        if storage_class in _SINGLE_READER_CLASSES:
            # Locality wins over any override: a rotational / network drive gets one reader.
            readers = 1
        else:
            readers = self._reader_override or max_readers
            if readers is not None and readers < 1:
                readers = 1
        budget = self._budget if self._budget > 0 else None
        return (readers, budget)

    def _gate_for(
        self, device_key: Hashable, storage_class: str | None, max_readers: int | None
    ) -> _DeviceGate | None:
        # Lock-free fast path: a resolved gate (or the unbounded marker) is read without the lock;
        # dict reads are atomic under the GIL, and a device is resolved at most once.
        existing: Any = self._gates.get(device_key, _MISSING)
        if existing is _MISSING:
            with self._lock:
                existing = self._gates.get(device_key, _MISSING)
                if existing is _MISSING:
                    readers, budget = self._policy(storage_class, max_readers)
                    existing = (
                        _DeviceGate(readers, budget)
                        if (readers is not None or budget is not None)
                        else _UNBOUNDED
                    )
                    self._gates[device_key] = existing
        return None if existing is _UNBOUNDED else existing

    def reserve(
        self,
        device_key: Hashable,
        nbytes: int,
        *,
        storage_class: str | None = None,
        max_readers: int | None = None,
    ) -> Any:
        """A context manager admitting one reader of ``nbytes`` on ``device_key``'s gate.

        ``nbytes`` is the number of bytes the read will bring in flight (a file's size, or the sum of
        a native batch). It bounds the device's in-flight bytes; it never changes what is read.
        """
        gate = self._gate_for(device_key, storage_class, max_readers)
        if gate is None:
            return _NOOP
        return _Reservation(gate, max(0, int(nbytes or 0)))

    def device_snapshot(self, device_key: Hashable) -> dict[str, int | None] | None:
        """Live counters for a device's gate (observability and tests); ``None`` if unbounded."""
        gate: Any = self._gates.get(device_key, _MISSING)
        if gate is _MISSING or gate is _UNBOUNDED:
            return None
        return gate.snapshot()


_GLOBAL_LOCK = threading.Lock()
_GLOBAL: IoScheduler | None = None


def get_io_scheduler(config: Any = None) -> IoScheduler:
    """The process-wide scheduler, constructed once from ``config`` on first use.

    The first caller fixes the configuration for the life of the process, which matches how the tool
    runs (one configuration per invocation) and keeps the per-device budget genuinely shared.
    """
    global _GLOBAL
    with _GLOBAL_LOCK:
        scheduler = _GLOBAL
        if scheduler is None:
            scheduler = IoScheduler.from_config(config) if config is not None else IoScheduler()
            _GLOBAL = scheduler
        return scheduler


def reset_io_scheduler() -> None:
    """Drop the process-wide scheduler so the next call rebuilds it (tests, config reloads)."""
    global _GLOBAL
    with _GLOBAL_LOCK:
        _GLOBAL = None
