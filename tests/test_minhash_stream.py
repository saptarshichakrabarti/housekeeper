"""Memory-bounded candidate-pair streaming for MinHash/LSH near-duplicate detection.

``iter_candidate_pairs`` must emit exactly the pairs ``candidate_pairs`` returns — sorted and
de-duplicated — while spilling overflow to disk instead of holding every pair in memory, and must
always remove its temporary spill directory, even when the consumer stops early or raises. These
tests pin that parity, the bounded buffer, the spurious-bucket guard, and cleanup on every exit
path, plus the integrated document-similarity path with spilling forced on.
"""

from contextlib import closing
from itertools import pairwise

import pytest

from housekeeper.analysers.document_minhash import run_document_minhash_analysis
from housekeeper.scanner import DriveScanner
from housekeeper.similarity import lsh
from housekeeper.similarity.lsh import candidate_pairs, choose_bands, iter_candidate_pairs

NUM_PERM = 8
THRESHOLD = 0.5


def _grouped_signatures(group_sizes: list[int]) -> dict[int, list[int]]:
    """Signatures where ids in one group share a signature and ids in different groups do not.

    Identical signatures collide in every band, so each in-group pair is a candidate — and, since
    ``choose_bands(8, 0.5)`` yields several bands, each pair is produced once per band, exercising
    de-duplication. Different group values never share a band, so there are no cross-group pairs.
    """
    signatures: dict[int, list[int]] = {}
    next_id = 1
    for group_index, size in enumerate(group_sizes):
        for _ in range(size):
            signatures[next_id] = [group_index + 1] * NUM_PERM
            next_id += 1
    return signatures


def _leftover_spill_dirs(directory):
    return [child for child in directory.iterdir() if child.name.startswith("hk-minhash-")]


def test_bands_assumption_holds():
    """These tests assume >1 band so identical-group pairs repeat across bands (dedup coverage)."""
    bands, rows = choose_bands(NUM_PERM, THRESHOLD)
    assert bands >= 2
    assert bands * rows == NUM_PERM


def test_stream_matches_set_without_spilling():
    signatures = _grouped_signatures([5, 4, 3, 1])
    expected = sorted(candidate_pairs(signatures, NUM_PERM, THRESHOLD))
    stats: dict[str, int] = {}
    streamed = list(
        iter_candidate_pairs(signatures, NUM_PERM, THRESHOLD, buffer_pairs=10_000, stats=stats)
    )
    assert streamed == expected
    assert stats["spills"] == 0  # comfortably within the buffer: no disk involved
    assert stats["emitted"] == len(expected)


def test_stream_matches_set_with_spilling(tmp_path):
    signatures = _grouped_signatures([6, 5, 4, 2])
    expected = sorted(candidate_pairs(signatures, NUM_PERM, THRESHOLD))
    assert expected, "fixture must produce candidate pairs"
    stats: dict[str, int] = {}
    streamed = list(
        iter_candidate_pairs(
            signatures,
            NUM_PERM,
            THRESHOLD,
            buffer_pairs=3,
            scratch_dir=tmp_path,
            stats=stats,
        )
    )
    assert streamed == expected  # identical membership and order to the in-memory set
    assert stats["spills"] >= 1  # the tiny buffer forced at least one run to disk
    assert stats["runs"] >= 1
    assert stats["emitted"] == len(expected)
    assert _leftover_spill_dirs(tmp_path) == []  # spill directory removed after exhaustion


def test_stream_output_is_sorted_and_deduplicated(tmp_path):
    signatures = _grouped_signatures([5, 4])
    raw = list(lsh._iter_bucket_pairs(signatures, NUM_PERM, THRESHOLD))
    streamed = list(
        iter_candidate_pairs(
            signatures, NUM_PERM, THRESHOLD, buffer_pairs=2, scratch_dir=tmp_path
        )
    )
    assert len(raw) > len(streamed)  # bands repeat each pair; the stream collapses duplicates
    assert streamed == sorted(set(raw))
    assert all(earlier < later for earlier, later in pairwise(streamed))  # strictly sorted


def test_buffer_peak_never_exceeds_limit(tmp_path):
    signatures = _grouped_signatures([7, 6, 5])
    stats: dict[str, int] = {}
    for buffer_pairs in (1, 2, 5, 50):
        result = list(
            iter_candidate_pairs(
                signatures,
                NUM_PERM,
                THRESHOLD,
                buffer_pairs=buffer_pairs,
                scratch_dir=tmp_path,
                stats=stats,
            )
        )
        assert result == sorted(candidate_pairs(signatures, NUM_PERM, THRESHOLD))
        assert stats["buffered_peak"] <= buffer_pairs  # the in-memory buffer stays bounded
    assert _leftover_spill_dirs(tmp_path) == []


def test_thousands_of_tiny_runs_merge_with_bounded_fan_in(tmp_path, monkeypatch):
    """Thousands of single-pair spills must merge correctly with few open descriptors.

    ``buffer_pairs=1`` spills every candidate to its own run file, so a group of 30 identical
    signatures yields thousands of runs across several bands — far more than ``_MERGE_FAN_IN``. The
    bounded-fan-in merge must still reproduce the full sorted, de-duplicated set without opening
    every run at once. A tiny fan-in forces multiple reduction passes, and tracking the peak number
    of simultaneously open run files proves the descriptor count stays bounded, never growing with
    the run count.
    """
    monkeypatch.setattr(lsh, "_MERGE_FAN_IN", 4)
    live = {"open": 0, "peak": 0}
    real_open = open

    class _TrackedReadFile:
        """Wraps a read handle so the test can count concurrently open run files."""

        def __init__(self, handle):
            self._handle = handle
            live["open"] += 1
            live["peak"] = max(live["peak"], live["open"])

        def __iter__(self):
            return iter(self._handle)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

        def close(self):
            if not self._handle.closed:
                live["open"] -= 1
            self._handle.close()

    def _tracking_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        if "run-" in str(path) and "r" in mode:
            return _TrackedReadFile(handle)
        return handle

    monkeypatch.setattr(lsh, "open", _tracking_open, raising=False)

    signatures = _grouped_signatures([30])
    expected = sorted(candidate_pairs(signatures, NUM_PERM, THRESHOLD))
    stats: dict[str, int] = {}
    streamed = list(
        iter_candidate_pairs(
            signatures,
            NUM_PERM,
            THRESHOLD,
            buffer_pairs=1,
            scratch_dir=tmp_path,
            stats=stats,
        )
    )
    assert streamed == expected
    assert streamed == sorted(set(streamed))  # sorted and de-duplicated
    assert stats["runs"] > 1000  # many tiny runs, as in the descriptor-exhaustion scenario
    assert stats["emitted"] == len(expected)
    assert live["open"] == 0  # every opened run file was closed
    assert live["peak"] <= lsh._MERGE_FAN_IN  # bounded regardless of run count
    assert _leftover_spill_dirs(tmp_path) == []


def test_empty_and_single_signature_yield_nothing():
    assert list(iter_candidate_pairs({}, NUM_PERM, THRESHOLD)) == []
    one = {1: [1] * NUM_PERM}
    assert list(iter_candidate_pairs(one, NUM_PERM, THRESHOLD)) == []


def test_rejects_non_positive_buffer():
    with pytest.raises(ValueError):
        list(iter_candidate_pairs({1: [1] * NUM_PERM}, NUM_PERM, THRESHOLD, buffer_pairs=0))


def test_spurious_large_bucket_guard_preserved(tmp_path):
    """A bucket above the member cap emits no pairs — the hub guard, identical for set and stream."""
    at_cap = _grouped_signatures([512])
    over_cap = _grouped_signatures([513])
    assert len(candidate_pairs(at_cap, NUM_PERM, THRESHOLD)) == 512 * 511 // 2
    assert candidate_pairs(over_cap, NUM_PERM, THRESHOLD) == set()
    # The stream agrees on both sides of the boundary.
    assert sum(
        1 for _ in iter_candidate_pairs(at_cap, NUM_PERM, THRESHOLD, buffer_pairs=1000, scratch_dir=tmp_path)
    ) == 512 * 511 // 2
    assert list(iter_candidate_pairs(over_cap, NUM_PERM, THRESHOLD, scratch_dir=tmp_path)) == []
    assert _leftover_spill_dirs(tmp_path) == []


def test_spill_directory_removed_when_consumer_breaks_early(tmp_path):
    signatures = _grouped_signatures([8, 7])
    with closing(
        iter_candidate_pairs(
            signatures, NUM_PERM, THRESHOLD, buffer_pairs=1, scratch_dir=tmp_path
        )
    ) as pairs:
        for index, _pair in enumerate(pairs):
            if index == 2:
                break  # abandon the stream mid-iteration
    assert _leftover_spill_dirs(tmp_path) == []  # closing() ran the generator's finally


def test_spill_directory_removed_when_consumer_raises(tmp_path):
    signatures = _grouped_signatures([8, 7])

    class Boom(RuntimeError):
        pass

    with pytest.raises(Boom), closing(
        iter_candidate_pairs(
            signatures, NUM_PERM, THRESHOLD, buffer_pairs=1, scratch_dir=tmp_path
        )
    ) as pairs:
        for _pair in pairs:
            raise Boom
    assert _leftover_spill_dirs(tmp_path) == []  # cleanup survives an exception in the consumer


def test_production_path_matches_and_spills(config, database, tmp_path, monkeypatch):
    """The document-similarity stage produces the same relationship when candidates are spilled.

    Forcing a one-pair buffer makes the integrated path exercise external-merge spilling and the
    co-located scratch directory, then prove the verified near-duplicate relationship is unchanged
    and no spill directory is left behind beside the inventory.
    """
    from housekeeper.analysers import document_minhash

    real = lsh.iter_candidate_pairs

    def _forced(signatures, num_perm, threshold, **kwargs):
        kwargs["buffer_pairs"] = 1  # force spilling on every candidate
        return real(signatures, num_perm, threshold, **kwargs)

    monkeypatch.setattr(document_minhash, "iter_candidate_pairs", _forced)

    root = tmp_path / "src"
    root.mkdir()
    base = " ".join(f"the quick brown fox number {i} jumps over the lazy dog" for i in range(40))
    (root / "a.txt").write_text(base, encoding="utf-8")
    (root / "b.txt").write_text(base.replace("lazy dog", "sleepy cat", 1), encoding="utf-8")
    (root / "unrelated.txt").write_text(
        " ".join(f"entirely distinct token {i} here" for i in range(40)), encoding="utf-8"
    )
    config.section("document_similarity")["minimum_tokens"] = 5
    DriveScanner(database, config).scan(root, incremental=False)

    result = run_document_minhash_analysis(database, config)

    assert result["signatures"] == 3
    assert result["candidates"] >= 1
    rels = database.fetch_all("SELECT relationship_type,evidence_tier FROM content_relationships")
    assert len(rels) == 1
    assert rels[0]["evidence_tier"] == "TIER_5_PROBABILISTIC_SIMILARITY"
    assert rels[0]["relationship_type"] in {"NEAR_DUPLICATE_DOCUMENT", "TEXTUALLY_SIMILAR"}
    # Scratch spill directories live beside the inventory; none may outlive the run.
    assert _leftover_spill_dirs(database.path.parent) == []
