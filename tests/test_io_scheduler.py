"""PR 4 device scheduler: a process-wide, per-device read budget shared across roots and stages.

The scheduler bounds concurrent readers and in-flight bytes per physical device, always lets a
single oversized read through, releases fairly on error or cancellation, and is a pass-through when
it is disabled or a device has no limit — so it never changes behaviour on unknown storage. The
integration tests prove hashing stays correct under a binding budget and that sampling can be
auto-enabled only for an explicitly supported, opted-in solid-state class.
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from housekeeper.analysers.exact_duplicates import find_duplicates
from housekeeper.config import load_config
from housekeeper.core.io_scheduler import (
    IoScheduler,
    device_key_for_entry,
    device_key_for_path,
    get_io_scheduler,
    reset_io_scheduler,
)
from housekeeper.database import Database

KEY = ("dev", 1)


@pytest.fixture(autouse=True)
def _fresh_global_scheduler():
    """Each test starts and leaves the process-wide scheduler unconfigured (no cross-test leakage)."""
    reset_io_scheduler()
    yield
    reset_io_scheduler()


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class _Holder:
    """Enters a reservation on a background thread and holds it until released.

    ``raise_inside`` makes the held body raise, to prove the slot is freed on an error path.
    """

    def __init__(self, scheduler, key, nbytes, raise_inside=False, **policy):
        self._scheduler = scheduler
        self._key = key
        self._nbytes = nbytes
        self._policy = policy
        self._raise = raise_inside
        self.entered = threading.Event()
        self._release = threading.Event()
        self.finished = threading.Event()
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def _run(self):
        try:
            with self._scheduler.reserve(self._key, self._nbytes, **self._policy):
                self.entered.set()
                self._release.wait(5)
                if self._raise:
                    raise RuntimeError("boom")
        except RuntimeError:
            pass
        except Exception as exc:  # noqa: BLE001 - surfaces an unexpected failure
            self.error = exc
        finally:
            self.finished.set()

    def entered_within(self, timeout):
        return self.entered.wait(timeout)

    def let_go(self):
        self._release.set()
        assert self.finished.wait(5)
        assert self.error is None


# --------------------------------------------------------------------------- policy & keys


def test_disabled_scheduler_is_a_pure_pass_through():
    scheduler = IoScheduler(enabled=False, default_inflight_bytes=1)
    # Two readers, each far larger than the (ignored) budget, on a one-reader class: neither waits.
    a = _Holder(scheduler, KEY, 10_000, storage_class="hdd", max_readers=1).start()
    b = _Holder(scheduler, KEY, 10_000, storage_class="hdd", max_readers=1).start()
    assert a.entered_within(2) and b.entered_within(2)
    assert scheduler.device_snapshot(KEY) is None  # no gate was ever created
    a.let_go()
    b.let_go()


def test_from_config_reads_the_hashing_block_with_safe_defaults():
    class _Config:
        def __init__(self, hashing):
            self._hashing = hashing

        def section(self, name):
            return self._hashing if name == "hashing" else {}

    default = IoScheduler.from_config(_Config({}))
    assert default.enabled is True  # absent key defaults to "auto" == on

    off = IoScheduler.from_config(_Config({"io_scheduler": {"enabled": False}}))
    assert off.enabled is False

    tuned = IoScheduler.from_config(
        _Config({"io_scheduler": {"enabled": "auto", "max_inflight_bytes": 100, "max_readers": 2}})
    )
    # The override and budget take effect: one slot free of three requested, 100-byte budget.
    holder = _Holder(tuned, KEY, 10, storage_class="ssd", max_readers=3).start()
    assert holder.entered_within(2)
    snap = tuned.device_snapshot(KEY)
    assert snap is not None and snap["max_readers"] == 2 and snap["max_inflight_bytes"] == 100
    holder.let_go()


def test_device_keys_come_from_real_paths(tmp_path):
    target = tmp_path / "f"
    target.write_text("x")
    dev = os.stat(target).st_dev
    assert device_key_for_path(target) == ("dev", dev)
    # A row that already carries the device number does not need a stat.
    assert device_key_for_entry({"device_id": 42, "absolute_path": str(target)}) == ("dev", 42)
    # No device number recorded: fall back to a live stat of the path.
    assert device_key_for_entry({"device_id": None, "absolute_path": str(target)}) == ("dev", dev)
    # Nothing to key on at all: a shared, explicit "unknown" bucket (never crashes a read).
    assert device_key_for_entry({}) == ("unknown",)
    assert device_key_for_path(tmp_path / "missing") == ("unknown",)


# --------------------------------------------------------------------------- reader bounds


def test_one_reader_is_shared_across_two_stages_on_the_same_device():
    scheduler = IoScheduler(enabled=True)
    first = _Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=1).start()
    assert first.entered_within(2)
    # A second, independent reservation on the same device (a different "stage") must wait.
    second = _Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=1).start()
    assert not second.entered_within(0.3)
    first.let_go()
    assert second.entered_within(3)
    second.let_go()


def test_rotational_storage_is_pinned_to_one_reader_despite_many_workers():
    scheduler = IoScheduler(enabled=True, reader_override=8)
    held = _Holder(scheduler, KEY, 10, storage_class="hdd", max_readers=8).start()
    assert held.entered_within(2)
    blocked = _Holder(scheduler, KEY, 10, storage_class="hdd", max_readers=8).start()
    assert not blocked.entered_within(0.3)  # hdd locality wins over the worker count and the override
    snap = scheduler.device_snapshot(KEY)
    assert snap is not None and snap["max_readers"] == 1
    held.let_go()
    assert blocked.entered_within(3)
    blocked.let_go()


def test_solid_state_concurrency_is_adjustable():
    scheduler = IoScheduler(enabled=True)
    holders = [_Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=3).start() for _ in range(3)]
    assert all(h.entered_within(2) for h in holders)  # three readers run at once
    fourth = _Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=3).start()
    assert not fourth.entered_within(0.3)  # the fourth waits for a slot
    snap = scheduler.device_snapshot(KEY)
    assert snap is not None and snap["peak_readers"] == 3
    holders[0].let_go()
    assert fourth.entered_within(3)
    holders[1].let_go()
    holders[2].let_go()
    fourth.let_go()


# --------------------------------------------------------------------------- byte budget


def test_in_flight_bytes_are_bounded():
    scheduler = IoScheduler(enabled=True, default_inflight_bytes=100)
    big = _Holder(scheduler, KEY, 80, storage_class="ssd", max_readers=10).start()
    assert big.entered_within(2)
    # 80 + 40 would exceed the 100-byte budget while a reader is already active.
    waiting = _Holder(scheduler, KEY, 40, storage_class="ssd", max_readers=10).start()
    assert not waiting.entered_within(0.3)
    big.let_go()
    assert waiting.entered_within(3)
    waiting.let_go()


def test_an_oversized_read_runs_alone_but_is_always_admitted():
    scheduler = IoScheduler(enabled=True, default_inflight_bytes=100)
    # 150 bytes is larger than the whole budget; because the device is idle it still goes through.
    oversized = _Holder(scheduler, KEY, 150, storage_class="ssd", max_readers=10).start()
    assert oversized.entered_within(2)
    # While it holds the device, even a tiny read waits (the budget is already over-committed).
    tiny = _Holder(scheduler, KEY, 1, storage_class="ssd", max_readers=10).start()
    assert not tiny.entered_within(0.3)
    oversized.let_go()
    assert tiny.entered_within(3)
    tiny.let_go()


def test_a_large_read_is_not_starved_by_smaller_ones_behind_it():
    scheduler = IoScheduler(enabled=True, default_inflight_bytes=100)
    first = _Holder(scheduler, KEY, 60, storage_class="ssd", max_readers=10).start()
    assert first.entered_within(2)
    # A second 60-byte read cannot fit beside the first (120 > 100); it queues.
    large = _Holder(scheduler, KEY, 60, storage_class="ssd", max_readers=10).start()
    assert _wait_until(lambda: scheduler.device_snapshot(KEY)["waiting"] >= 1)
    # A 10-byte read arrives after it. It *would* fit (60 + 10 <= 100) but must not jump the queue.
    small = _Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=10).start()
    assert _wait_until(lambda: scheduler.device_snapshot(KEY)["waiting"] >= 2)
    assert not large.entered_within(0.2) and not small.entered_within(0.2)
    first.let_go()
    # The device drains to the large reader first (FIFO), then the small one fits alongside it.
    assert large.entered_within(3) and small.entered_within(3)
    large.let_go()
    small.let_go()


def test_a_reservation_is_released_even_when_the_read_raises():
    scheduler = IoScheduler(enabled=True)
    failing = _Holder(scheduler, KEY, 10, raise_inside=True, storage_class="ssd", max_readers=1).start()
    assert failing.entered_within(2)
    waiting = _Holder(scheduler, KEY, 10, storage_class="ssd", max_readers=1).start()
    assert not waiting.entered_within(0.3)
    failing.let_go()  # the body raises; the slot must still be freed
    assert waiting.entered_within(3)
    snap = scheduler.device_snapshot(KEY)
    assert snap is not None and snap["active_readers"] == 1 and snap["inflight_bytes"] == 10
    waiting.let_go()
    assert scheduler.device_snapshot(KEY)["active_readers"] == 0


def test_a_burst_of_readers_never_exceeds_the_reader_cap():
    scheduler = IoScheduler(enabled=True)
    concurrent = 0
    peak = 0
    guard = threading.Lock()
    start = threading.Barrier(13)

    def reader():
        nonlocal concurrent, peak
        start.wait()
        for _ in range(8):
            with scheduler.reserve(KEY, 1, storage_class="ssd", max_readers=4):
                with guard:
                    concurrent += 1
                    peak = max(peak, concurrent)
                time.sleep(0.001)
                with guard:
                    concurrent -= 1

    threads = [threading.Thread(target=reader) for _ in range(12)]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(10)
    assert peak <= 4
    assert scheduler.device_snapshot(KEY)["active_readers"] == 0


# --------------------------------------------------------------------------- integration

SIZE = 1000


def _body(first: int, tail: int = 0, middle: int = 0) -> bytes:
    data = bytearray(bytes([first]) * SIZE)
    data[SIZE // 2] = middle
    data[-1] = tail
    return bytes(data)


def _make(root):
    root.mkdir()
    files = {
        **{f"unique{i}.bin": _body(10 + i) for i in range(5)},
        "tail-a.bin": _body(50, tail=1),
        "tail-b.bin": _body(50, tail=2),
        "mid-a.bin": _body(60, middle=1),
        "mid-b.bin": _body(60, middle=2),
        "dup-a.bin": _body(70),
        "dup-b.bin": _body(70),
    }
    for name, body in files.items():
        (root / name).write_bytes(body)
    os.link(root / "dup-a.bin", root / "dup-hardlink.bin")
    return files


def _groups(database):
    rows = database.fetch_all(
        """SELECT c.full_hash,e.relative_path FROM entry_content_links l
           JOIN content_objects c ON c.id=l.content_object_id JOIN filesystem_entries e ON e.id=l.entry_id
           WHERE c.id IN (SELECT content_object_id FROM entry_content_links GROUP BY content_object_id HAVING COUNT(*)>1)"""
    )
    out: dict[str, set[str]] = {}
    for row in rows:
        out.setdefault(row["full_hash"], set()).add(row["relative_path"])
    return sorted(sorted(v) for v in out.values())


def _workspace(tmp_path, name, *, storage_profile=None, sampling=None, io_scheduler=None):
    config = load_config(workspace_override=tmp_path / name)
    if storage_profile is not None:
        config.data["performance"]["storage_profile"] = storage_profile
    settings = config.section("hashing")["sample_elimination"]
    settings.update(minimum_file_bytes=256, prefix_bytes=64)
    if sampling is not None:
        settings.update(sampling)
    if io_scheduler is not None:
        config.section("hashing")["io_scheduler"] = io_scheduler
    database = Database(config.database_path)
    database.initialize()
    return config, database


def test_hashing_stays_correct_under_a_binding_in_flight_budget(tmp_path):
    root = tmp_path / "src"
    _make(root)
    # Force eight hash workers, then starve the drive to one byte of in-flight budget: every file is
    # oversized, so the gate serialises the reads. The duplicate group must still come out intact.
    config, database = _workspace(
        tmp_path,
        "bounded",
        storage_profile="ssd",
        io_scheduler={"enabled": True, "max_inflight_bytes": 1},
    )
    summary = find_duplicates(database, config, root, report=False)
    assert _groups(database) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]
    assert summary["duplicate_groups"] == 1
    assert summary["bytes_hashed"] > 0
    assert summary["errors"] == 0


def test_sampling_auto_enables_only_for_an_opted_in_solid_state_class(tmp_path):
    root = tmp_path / "src"
    _make(root)
    # enabled stays False, but ssd is named as an auto-enable class: sampling runs anyway.
    config, database = _workspace(
        tmp_path,
        "ssd",
        storage_profile="ssd",
        sampling={"enabled": False, "auto_enable_storage_classes": ["ssd"]},
    )
    summary = find_duplicates(database, config, root, report=False)
    stats = summary["sampling"]
    assert stats is not None and stats["enabled"] is True
    assert stats["files_eliminated"] == 5  # the five unique-prefix files are spared a full read
    assert _groups(database) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]


def test_auto_enable_does_not_fire_on_rotational_storage(tmp_path):
    root = tmp_path / "src"
    _make(root)
    config, database = _workspace(
        tmp_path,
        "hdd",
        storage_profile="hdd",
        sampling={"enabled": False, "auto_enable_storage_classes": ["ssd"]},
    )
    summary = find_duplicates(database, config, root, report=False)
    # The class is not ssd/nvme, so sampling stays off and the result still comes from full hashing.
    assert summary["sampling"] is None or summary["sampling"]["enabled"] is False
    assert _groups(database) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]


def test_an_unsupported_class_in_the_auto_enable_list_is_ignored(tmp_path):
    root = tmp_path / "src"
    _make(root)
    # Naming "hdd" (unsupported for auto-enable) must not turn sampling on, even on an hdd drive.
    config, database = _workspace(
        tmp_path,
        "hddlist",
        storage_profile="hdd",
        sampling={"enabled": False, "auto_enable_storage_classes": ["hdd"]},
    )
    summary = find_duplicates(database, config, root, report=False)
    assert summary["sampling"] is None or summary["sampling"]["enabled"] is False
    assert _groups(database) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]


def test_the_process_scheduler_is_one_shared_instance():
    first = get_io_scheduler()
    assert get_io_scheduler() is first
    reset_io_scheduler()
    assert get_io_scheduler() is not first
