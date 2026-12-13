"""Device discrimination for the I/O scheduler and the native-batch grouping that depends on it.

A native ``identity_many`` batch is reserved once, under the gate of its *first* entry's device, so a
batch must never span devices — otherwise reads on a second drive are charged to the first and escape
its budget. These tests pin:

* how a device key is derived (recorded ``device_id`` first, live ``stat`` fallback, shared bucket
  when neither is available — the "missing device" case), and
* that :func:`housekeeper.core.identity._batches` closes a batch at every device change while still
  grouping same-device runs, using the recorded id alone (no per-path ``stat``).

It also pins the bounded default byte budget that ``from_config`` substitutes while the bare
constructor keeps the unbounded ``0`` default.
"""

from __future__ import annotations

import os

from housekeeper.core.identity import _batch_device_key, _batches
from housekeeper.core.io_scheduler import (
    DEFAULT_INFLIGHT_BYTES,
    IoScheduler,
    device_key_for_entry,
    device_key_for_path,
)


def _unit(entry):
    """A ``_batches`` unit: a representative mapping with no hard-link followers."""
    return (entry, [])


def _small(path="/x", size=1024, device_id=1):
    entry = {"absolute_path": path, "size_bytes": size}
    if device_id is not None:
        entry["device_id"] = device_id
    return entry


# --- device keying -------------------------------------------------------------------------------


def test_recorded_device_id_wins_without_stat(tmp_path):
    """A recorded ``device_id`` keys the gate directly; the path need not even exist."""
    entry = {"device_id": 7, "absolute_path": str(tmp_path / "gone")}
    assert device_key_for_entry(entry) == ("dev", 7)


def test_device_key_falls_back_to_live_stat(tmp_path):
    """With no recorded device, the live ``stat`` of the path supplies the device number."""
    f = tmp_path / "f"
    f.write_text("hi")
    expected = ("dev", int(os.stat(f).st_dev))
    assert device_key_for_entry({"absolute_path": str(f)}) == expected
    assert device_key_for_path(str(f)) == expected


def test_missing_device_everywhere_shares_one_bucket():
    """No recorded device and no readable path: a single shared fallback key, never a crash."""
    assert device_key_for_entry({}) == ("unknown",)
    assert device_key_for_path("/no/such/path/at/all") == ("unknown",)


def test_non_integer_device_id_falls_back(tmp_path):
    """A corrupt ``device_id`` is ignored in favour of the path stat rather than raising."""
    f = tmp_path / "f"
    f.write_text("hi")
    entry = {"device_id": "not-an-int", "absolute_path": str(f)}
    assert device_key_for_entry(entry) == ("dev", int(os.stat(f).st_dev))


def test_batch_device_key_matches_recorded_id():
    assert _batch_device_key(_small(device_id=3)) == 3
    assert _batch_device_key(_small(device_id=None)) is None
    assert _batch_device_key(_small(device_id="bad")) is None


# --- batch splitting on device change ------------------------------------------------------------


def test_single_device_run_is_one_batch():
    units = [_unit(_small(path=f"/a/{i}", device_id=1)) for i in range(5)]
    batches = list(_batches(units))
    assert len(batches) == 1
    assert len(batches[0]) == 5


def test_device_change_splits_the_batch():
    """Contiguous small files split exactly where the recorded device changes."""
    units = [
        _unit(_small(path="/a", device_id=1)),
        _unit(_small(path="/b", device_id=1)),
        _unit(_small(path="/c", device_id=2)),
        _unit(_small(path="/d", device_id=2)),
        _unit(_small(path="/e", device_id=3)),
    ]
    batches = list(_batches(units))
    devices = [[_batch_device_key(u[0]) for u in b] for b in batches]
    assert devices == [[1, 1], [2, 2], [3]]


def test_missing_device_entries_group_apart_from_known_ones():
    """``None``-device entries form their own batch, matching the gate's shared fallback bucket."""
    units = [
        _unit(_small(path="/a", device_id=1)),
        _unit(_small(path="/b", device_id=None)),
        _unit(_small(path="/c", device_id=None)),
        _unit(_small(path="/d", device_id=1)),
    ]
    batches = list(_batches(units))
    devices = [[_batch_device_key(u[0]) for u in b] for b in batches]
    assert devices == [[1], [None, None], [1]]


def test_large_file_is_its_own_batch_and_resets_device():
    """A large file breaks the run; the small files after it start a fresh same-device batch."""
    units = [
        _unit(_small(path="/a", device_id=1)),
        _unit(_small(path="/big", size=SMALL_PLUS, device_id=1)),
        _unit(_small(path="/b", device_id=1)),
    ]
    batches = list(_batches(units))
    assert [len(b) for b in batches] == [1, 1, 1]


SMALL_PLUS = (1 << 20) + 1


# --- bounded default budget ----------------------------------------------------------------------


def test_from_config_applies_bounded_default_budget():
    """An unconfigured scheduler built from config gains the 512 MiB per-device budget."""
    scheduler = IoScheduler.from_config(_Config({}))
    with scheduler.reserve(("dev", 1), 1, storage_class="ssd", max_readers=4):
        snap = scheduler.device_snapshot(("dev", 1))
    assert snap is not None
    assert snap["max_inflight_bytes"] == DEFAULT_INFLIGHT_BYTES


def test_explicit_zero_in_config_stays_unbounded():
    scheduler = IoScheduler.from_config(_Config({"max_inflight_bytes": 0}))
    with scheduler.reserve(("dev", 1), 1, storage_class="ssd", max_readers=4):
        snap = scheduler.device_snapshot(("dev", 1))
    assert snap is not None
    assert snap["max_inflight_bytes"] is None


def test_bare_constructor_default_is_unbounded():
    """The explicit constructor default is preserved: ``0``/unbounded, no substitution."""
    scheduler = IoScheduler()
    with scheduler.reserve(("dev", 1), 1, storage_class="ssd", max_readers=4):
        snap = scheduler.device_snapshot(("dev", 1))
    assert snap is not None
    assert snap["max_inflight_bytes"] is None


class _Config:
    """Minimal stand-in exposing ``section("hashing")`` with an ``io_scheduler`` block."""

    def __init__(self, io_scheduler):
        self._io = io_scheduler

    def section(self, name):
        assert name == "hashing"
        return {"io_scheduler": self._io}
