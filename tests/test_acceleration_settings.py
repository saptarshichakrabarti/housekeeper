"""Tests for acceleration configuration defaults, validation, and opt-in wiring."""

from __future__ import annotations

from pathlib import Path

import pytest

from housekeeper.analysers import rollup_cache
from housekeeper.analysers.directory_rollup import SPILL_THRESHOLD_FILES
from housekeeper.analysers.sample_elimination import _auto_enable_classes
from housekeeper.config import load_config, validate_config
from housekeeper.core.io_scheduler import DEFAULT_INFLIGHT_BYTES, IoScheduler
from housekeeper.delta import live as delta_live

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_yaml(tmp_path: Path, content: str):
    path = tmp_path / "config.yaml"
    path.write_text(content, encoding="utf-8")
    return load_config(path, tmp_path)


# --- defaults ------------------------------------------------------------------------------------


def test_acceleration_defaults_are_conservative(tmp_path: Path) -> None:
    config = load_config(workspace_override=tmp_path)

    incremental = config.section("incremental")
    assert incremental["native_walk"] is False
    assert incremental["journal_enabled"] is False
    assert incremental["delta_enabled"] is False
    assert delta_live.delta_enabled(config) is False

    io_cfg = config.section("hashing")["io_scheduler"]
    assert io_cfg == {
        "enabled": "auto",
        "max_inflight_bytes": DEFAULT_INFLIGHT_BYTES,
        "max_readers": 0,
    }

    sampling = config.section("hashing")["sample_elimination"]
    assert sampling["enabled"] is False
    assert sampling["auto_enable_storage_classes"] == []
    assert _auto_enable_classes(sampling) == frozenset()

    assert config.section("directory_overlap")["rollup_spill_threshold"] is None
    assert rollup_cache.spill_threshold(config) == SPILL_THRESHOLD_FILES


def test_shipped_default_yaml_validates_and_keeps_acceleration_defaults(tmp_path: Path) -> None:
    config = load_config(REPO_ROOT / "config" / "default.yaml", tmp_path)

    assert config.section("incremental")["native_walk"] is False
    assert config.section("incremental")["journal_enabled"] is False
    assert config.section("incremental")["delta_enabled"] is False
    assert config.section("hashing")["io_scheduler"]["enabled"] == "auto"
    assert config.section("hashing")["sample_elimination"]["auto_enable_storage_classes"] == []
    assert config.section("directory_overlap")["rollup_spill_threshold"] is None


# --- incremental strict-bool validation ----------------------------------------------------------


@pytest.mark.parametrize("key", ["native_walk", "journal_enabled", "delta_enabled"])
@pytest.mark.parametrize("bad", ["false", "true", "0", 0, 1, None])
def test_incremental_toggles_reject_non_booleans(key: str, bad: object) -> None:
    data = load_config().data
    data["incremental"][key] = bad
    with pytest.raises(ValueError, match=rf"incremental\.{key}"):
        validate_config(data)


@pytest.mark.parametrize("key", ["native_walk", "journal_enabled", "delta_enabled"])
def test_incremental_toggles_reject_quoted_false_in_yaml(tmp_path: Path, key: str) -> None:
    with pytest.raises(ValueError, match=rf"incremental\.{key}"):
        _load_yaml(tmp_path, f'incremental:\n  {key}: "false"\n')


# --- hashing.io_scheduler validation -------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        "auto",
        " AUTO ",
        "on",
        "off",
        "true",
        "false",
        "yes",
        "no",
        "0",
        "1",
        "enabled",
        "disabled",
    ],
)
def test_io_scheduler_enabled_accepts_known_spellings(value: object) -> None:
    data = load_config().data
    data["hashing"]["io_scheduler"]["enabled"] = value
    validate_config(data)


@pytest.mark.parametrize("bad", ["maybe", "", 0, 1, None, []])
def test_io_scheduler_enabled_rejects_unknown_values(bad: object) -> None:
    data = load_config().data
    data["hashing"]["io_scheduler"]["enabled"] = bad
    with pytest.raises(ValueError, match=r"hashing\.io_scheduler\.enabled"):
        validate_config(data)


@pytest.mark.parametrize("key", ["max_inflight_bytes", "max_readers"])
@pytest.mark.parametrize("good", [0, 1, 1024])
def test_io_scheduler_limits_accept_non_negative_ints(key: str, good: int) -> None:
    data = load_config().data
    data["hashing"]["io_scheduler"][key] = good
    validate_config(data)


@pytest.mark.parametrize("key", ["max_inflight_bytes", "max_readers"])
@pytest.mark.parametrize("bad", [-1, True, False, "8", 1.5, None])
def test_io_scheduler_limits_reject_invalid_values(key: str, bad: object) -> None:
    data = load_config().data
    data["hashing"]["io_scheduler"][key] = bad
    with pytest.raises(ValueError, match=rf"hashing\.io_scheduler\.{key}"):
        validate_config(data)


def test_io_scheduler_rejects_non_mapping_and_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"hashing\.io_scheduler"):
        _load_yaml(tmp_path, "hashing:\n  io_scheduler:\n")

    with pytest.raises(ValueError, match=r"hashing\.io_scheduler\.bogus"):
        _load_yaml(tmp_path, "hashing:\n  io_scheduler:\n    bogus: 1\n")


# --- sample_elimination.auto_enable_storage_classes validation -----------------------------------


@pytest.mark.parametrize(
    "good",
    [[], ["ssd"], ["nvme"], ["ssd", "nvme"], ["SSD", " nvme "], ("ssd",)],
)
def test_auto_enable_storage_classes_accepts_supported_classes(good: object) -> None:
    data = load_config().data
    data["hashing"]["sample_elimination"]["auto_enable_storage_classes"] = good
    validate_config(data)


@pytest.mark.parametrize("bad", ["ssd", None, 42, {"ssd": True}])
def test_auto_enable_storage_classes_requires_sequence(bad: object) -> None:
    data = load_config().data
    data["hashing"]["sample_elimination"]["auto_enable_storage_classes"] = bad
    with pytest.raises(ValueError, match="auto_enable_storage_classes"):
        validate_config(data)


@pytest.mark.parametrize("bad", [["hdd"], ["network"], ["ssd", "hdd"], [123], [""]])
def test_auto_enable_storage_classes_rejects_unsupported_classes(bad: object) -> None:
    data = load_config().data
    data["hashing"]["sample_elimination"]["auto_enable_storage_classes"] = bad
    with pytest.raises(ValueError, match="unsupported auto-enable storage class"):
        validate_config(data)


# --- directory_overlap.rollup_spill_threshold validation -----------------------------------------


@pytest.mark.parametrize("good", [None, "", 0, 1, 50_000])
def test_rollup_spill_threshold_accepts_auto_and_non_negative_ints(good: object) -> None:
    data = load_config().data
    data["directory_overlap"]["rollup_spill_threshold"] = good
    validate_config(data)


@pytest.mark.parametrize("bad", [-1, True, False, "1000", 1.5])
def test_rollup_spill_threshold_rejects_invalid_values(bad: object) -> None:
    data = load_config().data
    data["directory_overlap"]["rollup_spill_threshold"] = bad
    with pytest.raises(ValueError, match=r"directory_overlap\.rollup_spill_threshold"):
        validate_config(data)


# --- opt-in round-trip ---------------------------------------------------------------------------


def test_yaml_opt_in_wires_through_to_acceleration_consumers(tmp_path: Path) -> None:
    config = _load_yaml(
        tmp_path,
        """
incremental:
  native_walk: true
  journal_enabled: true
  delta_enabled: true
hashing:
  io_scheduler:
    enabled: false
    max_inflight_bytes: 0
    max_readers: 4
  sample_elimination:
    auto_enable_storage_classes: [ssd, nvme]
directory_overlap:
  rollup_spill_threshold: 5000
""",
    )

    assert config.section("incremental")["native_walk"] is True
    assert config.section("incremental")["journal_enabled"] is True
    assert delta_live.delta_enabled(config) is True

    scheduler = IoScheduler.from_config(config)
    assert scheduler.enabled is False

    assert _auto_enable_classes(config.section("hashing")["sample_elimination"]) == frozenset(
        {"ssd", "nvme"}
    )
    assert rollup_cache.spill_threshold(config) == 5000


def test_rollup_spill_threshold_zero_explicitly_disables_spilling(tmp_path: Path) -> None:
    config = _load_yaml(tmp_path, "directory_overlap:\n  rollup_spill_threshold: 0\n")
    assert rollup_cache.spill_threshold(config) == 0
