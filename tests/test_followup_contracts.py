"""Permanent regressions from the second independent PR-1..6 audit.

Each pins a correctness guarantee the audit found missing and that was then fixed at its root cause:

* a delta generation must not infer removals beneath a directory the scan could not read, and must
  record that the inventory is known-incomplete for the run;
* the ``file_samples`` cache must keep working after an upgrade from the schema that lacked the
  freshness columns (``ctime_ns`` / ``device_id`` / ``inode_or_file_id``);
* a representative with no hard-link followers is never probed for its live identity.

Reproduced verbatim from the audit's ``test_followup.py``; only the module-level ``setup`` helper is
renamed to ``_make`` so pytest does not treat it as the legacy nose module-setup hook.
"""

import sqlite3
from unittest.mock import patch

import pytest

from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis as analyse
from housekeeper.analysers.sample_elimination import eliminate_by_sample
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.database import Database
from housekeeper.delta import DeltaStore, delta_scan
from housekeeper.scanner import DriveScanner


def _make(root):
    c = load_config(workspace_override=root / "ws")
    c.section("performance")["overrides"] = {"traversal_workers": 1}
    db = Database(c.database_path)
    db.initialize()
    return c, db


@pytest.fixture
def env(tmp_path):
    c, d = _make(tmp_path)
    p = tmp_path / "drive"
    p.mkdir()
    yield c, d, p
    d.close()


def test_missing_subtree(env):
    c, d, p = env
    sub = p / "offline"
    sub.mkdir()
    (sub / "valuable").write_text("known")
    store = DeltaStore(p.parent / "shadow.db")
    original = DriveScanner._read_directory

    def read(directory, limit):
        if directory == sub:
            raise PermissionError("offline")
        return original(directory, limit)

    def stage():
        scanner = DriveScanner(d, c)
        scanner.scan(p)
        run = scanner.last_run_id
        fp = d.fetch_one("select source_root_fingerprint from scan_runs where id=?", (run,))[0]
        return delta_scan(store, d, run, fingerprint=fp, root_path=str(p))

    stage()
    with patch.object(DriveScanner, "_read_directory", side_effect=read):
        result = stage()
    assert not d.fetch_one("select 1 from scan_entry_changes where change_status='MISSING'")
    assert result.removed == 0
    # The uncertainty is recorded, not silently dropped.
    assert "offline" in result.unreadable


def test_upgrade(env):
    c, d, p = env
    # Reconstruct the cache schema in use at the first audit, in a fresh test fixture.
    d.close()
    with sqlite3.connect(c.database_path) as db:
        db.execute("DROP TABLE file_samples")
        db.execute(
            """CREATE TABLE file_samples(entry_id INTEGER NOT NULL REFERENCES filesystem_entries(id) ON DELETE CASCADE, scheme TEXT NOT NULL, algorithm TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER, digest TEXT NOT NULL, sampled_bytes INTEGER NOT NULL, sampled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(entry_id,scheme,algorithm)) WITHOUT ROWID"""
        )
    d.initialize()
    c.section("hashing")["sample_elimination"].update(
        enabled=True, minimum_file_bytes=1, prefix_bytes=2
    )
    (p / "a").write_bytes(b"abc")
    (p / "b").write_bytes(b"xyz")
    DriveScanner(d, c).scan(p)
    assert eliminate_by_sample(d, c, AnalyserScope.for_run(1))["files_eliminated"] == 2


def test_extra_stats(env):
    c, d, p = env
    for i in range(100):
        (p / str(i)).write_text("same")
    DriveScanner(d, c).scan(p)
    with patch("housekeeper.core.identity._live_identity", return_value=None) as live:
        analyse(d, c)
    assert live.call_count == 0
