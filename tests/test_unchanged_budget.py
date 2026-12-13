"""Budget, bounding, and hardening of the unchanged-inventory metadata walk.

Where ``test_unchanged_inventory.py`` pins the *contract* (reuse writes nothing; anything different
falls back), this module pins the *cost and safety* of the fallback metadata walk that proves a tree
unchanged when no trusted journal is available:

* it compares entries in **bounded batches** — one indexed ``json_each`` query amortised over many
  entries, never one query per entry — and never buffers more than ``_METADATA_BATCH`` at once;
* it is **cooperatively stoppable**: a pause/cancel at a batch checkpoint propagates and records no
  reuse, rather than being swallowed as "nothing changed";
* it is **conservative under uncertainty**: a failing directory enumerator (including one that raises
  part-way through iteration) falls back to a normal scan;
* the root's physical identity is validated against the one stored at the previous run's completion —
  **even with the change journal disabled** — so a replaced/remounted or unverifiable root is refused.
"""

from __future__ import annotations

import json

import pytest

from housekeeper.config import config_fingerprint
from housekeeper.core import counters
from housekeeper.delta.unchanged import _METADATA_BATCH, reuse_unchanged_inventory
from housekeeper.jobs import JobCancelled, JobPaused, create_job
from housekeeper.scanner import DriveScanner, build_source_root_fingerprint


def _enable(config):
    config.section("incremental")["reuse_unchanged_inventory"] = True
    return config


def _tree(root, *, dirs=3, files=4):
    for d in range(dirs):
        directory = root / f"d{d:03d}"
        directory.mkdir(parents=True)
        for f in range(files):
            (directory / f"f{f:03d}.txt").write_text(f"{d}-{f}", encoding="utf-8")
    return root


def _baseline(config, database, root):
    _enable(config)
    scanner = DriveScanner(database, config)
    scanner.scan(root)
    return scanner.last_run_id


def _runs(database):
    return [row["id"] for row in database.fetch_all("SELECT id FROM scan_runs ORDER BY id")]


class _CountingDB:
    """Transparent proxy over a :class:`Database` that records the comparison queries issued.

    Only the batched ``filesystem_entries``/``json_each`` comparison the metadata walk performs is
    captured, with the decoded key list, so a test can assert both how *many* queries ran and that no
    single batch exceeded the memory bound.
    """

    def __init__(self, inner):
        self._inner = inner
        self.compare_batches: list[list[str]] = []

    def fetch_all(self, sql, params=()):
        if "json_each" in sql and "filesystem_entries" in sql:
            self.compare_batches.append(json.loads(params[1]))
        return self._inner.fetch_all(sql, params)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _call_reuse(scanner, root, *, job_id=None):
    fp = build_source_root_fingerprint(root)
    return reuse_unchanged_inventory(
        scanner,
        root,
        fp,
        fp,
        incremental=True,
        resuming=False,
        force_rehash=False,
        job_id=job_id,
        parent_job_id=None,
    )


# --------------------------------------------------------------------------- batching / budget


def test_metadata_walk_batches_not_per_entry(config, database, tmp_path):
    # A tree with far more entries than one batch: a per-entry walk would issue one comparison query
    # per entry; the batched walk issues ceil(entries / _METADATA_BATCH).
    root = _tree(tmp_path / "src", dirs=4, files=200)  # 4 dirs + 800 files = 804 entries
    _baseline(config, database, root)

    scanner = DriveScanner(database, _enable(config))
    counting = _CountingDB(database)
    scanner.db = counting
    with counters.recording() as counts:
        scanner.scan(root)

    assert counts["inventory_reused_unchanged"] == 1
    entries = 4 + 4 * 200
    queries = len(counting.compare_batches)
    assert 1 <= queries <= (entries // _METADATA_BATCH) + 1
    assert queries < entries  # decisively sub-linear: not one query per entry


def test_no_batch_exceeds_the_memory_bound(config, database, tmp_path):
    root = _tree(tmp_path / "src", dirs=5, files=300)  # 1505 entries, several batches
    _baseline(config, database, root)

    scanner = DriveScanner(database, _enable(config))
    counting = _CountingDB(database)
    scanner.db = counting
    scanner.scan(root)

    assert counting.compare_batches  # the metadata walk actually ran
    assert all(0 < len(batch) <= _METADATA_BATCH for batch in counting.compare_batches)
    assert sum(len(batch) for batch in counting.compare_batches) == 1505


# --------------------------------------------------------------------------- pause / cancel


def test_pause_during_walk_propagates_and_reuses_nothing(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)

    job_id = create_job(database, "SCAN", {}, config_fingerprint(config))
    database.execute("UPDATE jobs SET status='PAUSING' WHERE id=?", (job_id,))
    database.connect().commit()

    scanner = DriveScanner(database, _enable(config))
    with counters.recording() as counts, pytest.raises(JobPaused):
        _call_reuse(scanner, root, job_id=job_id)

    # A pause is not proof of "unchanged": no reuse recorded, no new run, baseline untouched.
    assert counts.get("inventory_reused_unchanged", 0) == 0
    assert scanner.last_run_id != baseline
    assert _runs(database) == [baseline]


def test_cancel_during_walk_propagates_and_reuses_nothing(config, database, tmp_path):
    root = _tree(tmp_path / "src")
    _baseline(config, database, root)

    job_id = create_job(database, "SCAN", {}, config_fingerprint(config))
    database.execute("UPDATE jobs SET status='CANCELLING' WHERE id=?", (job_id,))
    database.connect().commit()

    scanner = DriveScanner(database, _enable(config))
    with counters.recording() as counts, pytest.raises(JobCancelled):
        _call_reuse(scanner, root, job_id=job_id)

    assert counts.get("inventory_reused_unchanged", 0) == 0


# --------------------------------------------------------------------------- enumerator failure


def test_enumerator_raising_immediately_falls_back(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    _baseline(config, database, root)

    scanner = DriveScanner(database, _enable(config))

    def boom(*_args, **_kwargs):
        raise OSError("opendir failed")

    monkeypatch.setattr(scanner, "_enumerate_directory", boom)
    with counters.recording() as counts:
        assert _call_reuse(scanner, root) is None  # fall back, do not reuse

    assert counts.get("inventory_reused_unchanged", 0) == 0


def test_enumerator_raising_mid_iteration_falls_back(config, database, tmp_path, monkeypatch):
    root = _tree(tmp_path / "src")
    _baseline(config, database, root)

    scanner = DriveScanner(database, _enable(config))

    def boom(*_args, **_kwargs):
        def failing_iterator():
            raise OSError("read failed mid-walk")
            yield  # pragma: no cover - unreachable, makes this a generator

        return failing_iterator(), False

    monkeypatch.setattr(scanner, "_enumerate_directory", boom)
    with counters.recording() as counts:
        assert _call_reuse(scanner, root) is None

    assert counts.get("inventory_reused_unchanged", 0) == 0


# --------------------------------------------------------------------------- root identity (no journal)


def test_missing_stored_identity_refuses_reuse(config, database, tmp_path):
    # Journal disabled (default). Drop the identity recorded at completion: without it, reuse cannot
    # prove the inventory still describes this exact directory, so it must fall back.
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    database.execute("DELETE FROM scan_journal_cursors WHERE scan_run_id=?", (baseline,))
    database.connect().commit()

    scanner = DriveScanner(database, _enable(config))
    with counters.recording() as counts:
        assert _call_reuse(scanner, root) is None

    assert counts.get("inventory_reused_unchanged", 0) == 0


def test_changed_stored_identity_refuses_reuse(config, database, tmp_path):
    # A stored identity that no longer matches the live root (a replaced/remounted root) is never
    # trusted, even with the journal disabled.
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    database.execute(
        "UPDATE scan_journal_cursors SET root_identity='stale-other-root' WHERE scan_run_id=?",
        (baseline,),
    )
    database.connect().commit()

    scanner = DriveScanner(database, _enable(config))
    with counters.recording() as counts:
        assert _call_reuse(scanner, root) is None

    assert counts.get("inventory_reused_unchanged", 0) == 0


def test_identity_stored_without_journal_enables_later_reuse(config, database, tmp_path):
    # The positive counterpart: with the journal disabled, a clean completion still records the root
    # identity, so an unchanged rescan reuses the inventory (the walk's identity gate is satisfied).
    root = _tree(tmp_path / "src")
    baseline = _baseline(config, database, root)
    stored = database.fetch_one(
        "SELECT root_identity, volume_id, cursor FROM scan_journal_cursors WHERE scan_run_id=?",
        (baseline,),
    )
    assert stored is not None and stored["root_identity"]
    # Identity-only: no volume id or cursor, so this can never masquerade as journal continuity.
    assert stored["volume_id"] == "" and stored["cursor"] == ""

    scanner = DriveScanner(database, _enable(config))
    result = _call_reuse(scanner, root)
    assert result is not None
    assert scanner.last_run_id == baseline
