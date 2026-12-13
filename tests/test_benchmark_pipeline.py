"""The pipeline benchmark's deterministic contract: operation counts and parity, never timings."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "benchmark_pipeline", Path(__file__).resolve().parents[1] / "benchmarks" / "benchmark_pipeline.py"
)
assert _SPEC and _SPEC.loader
bench = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bench)


@pytest.mark.parametrize("shape", ["paired", "unique-sizes", "hardlinks", "same-header"])
def test_fixture_is_deterministic_and_parity_digest_is_stable(shape, tmp_path):
    first = bench.generate_fixture(shape, tmp_path / "a", 40, seed=3, file_bytes=512)
    second = bench.generate_fixture(shape, tmp_path / "b", 40, seed=3, file_bytes=512)
    assert first == second == 40
    one = bench.run_once(tmp_path / "a", tmp_path / "w1", 1, False, False, None)
    two = bench.run_once(tmp_path / "b", tmp_path / "w2", 1, False, False, None)
    # Fixture roots differ, so compare ID-independent rows with the root stripped.
    assert one["identity"]["hashed"] == two["identity"]["hashed"]
    assert one["duplicate_groups"] == two["duplicate_groups"]


def test_unique_sizes_read_zero_bytes_and_paired_groups_every_pair(tmp_path):
    bench.generate_fixture("unique-sizes", tmp_path / "u", 30, seed=1, file_bytes=64)
    unique = bench.run_once(tmp_path / "u", tmp_path / "wu", 1, True, False, None)
    assert unique["identity"]["bytes"] == 0
    assert unique["duplicate_groups"] == 0
    bench.generate_fixture("paired", tmp_path / "p", 30, seed=1, file_bytes=64)
    paired = bench.run_once(tmp_path / "p", tmp_path / "wp", 1, True, False, None)
    assert paired["duplicate_groups"] == 15
    assert paired["phases"]["identity"]["diagnostic"]["sql_statements"] > 0


def test_refuses_to_reuse_a_non_empty_fixture_directory(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "keep.txt").write_text("user data")
    with pytest.raises(SystemExit):
        bench.generate_fixture("paired", tmp_path / "x", 4, 1, 64)
    assert (tmp_path / "x" / "keep.txt").read_text() == "user data"
