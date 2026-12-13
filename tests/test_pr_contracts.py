"""PR 1–5 correctness contracts from the independent audit (REVIEW.md), now permanent.

Each check pins a correctness guarantee that an earlier cut of the optimisation work violated:
scope isolation, verified-evidence predicates, hard-link alias revalidation, root-loss abort,
unknown-vs-duplicate counting, current-run directory overlap, replay persistence across repeated
interruptions, and trustworthy sample-version keys."""

import os
from unittest.mock import patch

import pytest

from housekeeper.analysers.directory_overlap import (
    build_directory_summaries,
    run_directory_overlap_analysis,
)
from housekeeper.analysers.exact_duplicates import run_exact_duplicate_analysis as analyse
from housekeeper.analysers.sample_elimination import eliminate_by_sample
from housekeeper.analysers.scope import AnalyserScope
from housekeeper.config import load_config
from housekeeper.core.scan_work import DirectoryWork, ScanIncomplete
from housekeeper.database import Database
from housekeeper.jobs import JobPaused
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


def test_partial_scope(env):
    c, d, p = env
    for root in [p, p.parent / "other"]:
        root.mkdir(exist_ok=True)
        for f in ["a", "b"]:
            (root / f).write_bytes(b"123")
        DriveScanner(d, c).scan(root)
    analyse(d, c)
    assert d.fetch_one("select count(*) from exact_duplicate_members")[0] == 4
    analyse(d, c, scope=AnalyserScope.for_run(1))
    assert d.fetch_one("select count(*) from exact_duplicate_members")[0] == 4


def test_unverified_size(env):
    c, d, p = env
    for f in ["a", "b"]:
        (p / f).write_bytes(b"123")
    DriveScanner(d, c).scan(p)
    analyse(d, c)
    d.execute("update entry_content_links set size_verified=0 where entry_id=1")
    d.connect().commit()
    analyse(d, c)
    assert not d.fetch_one(
        "select 1 from exact_duplicate_members m join entry_content_links l using(entry_id) where size_verified=0"
    )


def test_changed_alias(env):
    c, d, p = env
    (p / "a").write_bytes(b"abc")
    os.link(p / "a", p / "b")
    DriveScanner(d, c).scan(p)
    (p / "b").unlink()
    (p / "b").write_bytes(b"xyz")
    analyse(d, c)
    assert not d.fetch_one("select 1 from exact_duplicate_members")


def test_unreadable_root(env):
    c, d, p = env
    (p / "a").write_bytes(b"abc")
    DriveScanner(d, c).scan(p)
    with patch.object(DriveScanner, "_read_directory", side_effect=PermissionError("offline")):
        try:
            DriveScanner(d, c).scan(p)
        except (ScanIncomplete, JobPaused, OSError):
            pass
    assert d.fetch_one("select count(*) from current_entries")[0] == 1


def test_unknown(env):
    c, d, p = env
    (p / "folder").mkdir()
    (p / "folder" / "only").write_bytes(b"unhashed")
    DriveScanner(d, c).scan(p)
    build_directory_summaries(d, c)
    assert d.fetch_one("select duplicate_file_count from directory_summaries")[0] == 0


def test_history(env):
    c, d, p = env
    c.section("directory_overlap")["minimum_files"] = 1
    (p / "folder").mkdir()
    for f in ["a", "b"]:
        (p / "folder" / f).write_bytes(b"abc")
    for _ in range(2):
        DriveScanner(d, c).scan(p)
        analyse(d, c)
        run_directory_overlap_analysis(d, c)
    assert not d.fetch_one(
        "select 1 from relationships where relationship_type='MOSTLY_CONTAINED_IN'"
    )


def test_two_interruptions(env):
    _c, d, p = env
    run = d.create_scan_run(str(p), "test", "test")
    first = DirectoryWork(d, run)
    first.begin(False)
    first.lease("")
    first.apply(d.connect())
    d.connect().commit()
    DirectoryWork(d, run).begin(True)
    d.connect().commit()
    third = DirectoryWork(d, run)
    third.begin(True)
    assert third.lease(""), "partial listing forgotten after second interruption"


def test_cached_sample(env):
    c, d, p = env
    c.section("hashing")["sample_elimination"].update(
        enabled=True, minimum_file_bytes=1, prefix_bytes=2
    )
    (p / "a").write_bytes(b"abc")
    (p / "b").write_bytes(b"xyz")
    DriveScanner(d, c).scan(p)
    scope = AnalyserScope.for_run(1)
    assert eliminate_by_sample(d, c, scope)["files_eliminated"] == 2
    old = (p / "b").stat()
    (p / "tmp").write_bytes(b"abc")
    (p / "tmp").replace(p / "b")
    os.utime(p / "b", ns=(old.st_atime_ns, old.st_mtime_ns))
    assert eliminate_by_sample(d, c, scope)["files_eliminated"] == 0
