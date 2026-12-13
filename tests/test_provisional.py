"""Progressive provisional find-duplicates reporting, and the read-only inventory stream.

These exercise code owned by PR 4 only: the provisional reporter and the ``inventory`` CLI command.
The inventory tests stand in a fake ``housekeeper.delta.live`` helper (its real writer lands
separately) so the live path and both fallback paths are covered without depending on it.
"""

import io
import json
import sys
import types

import pytest

from housekeeper.analysers.exact_duplicates import find_duplicates
from housekeeper.analysers.provisional import ProvisionalReporter
from housekeeper.cli import main


def _events(text: str) -> list[dict]:
    """Every JSONL object on a captured stderr stream, ignoring any non-JSON progress lines."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _of_type(events: list[dict], name: str) -> list[dict]:
    return [e for e in events if e.get("event") == name]


# --------------------------------------------------------------------- feature A


def test_progressive_cli_reports_first_group_and_cohort(tmp_path, capsys):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a").write_bytes(b"abc")  # a == b, a 3-byte duplicate pair
    (source / "b").write_bytes(b"abc")
    (source / "solo").write_bytes(b"unique-longer")  # a singleton size: never a cohort
    ws = tmp_path / "hk"

    assert main(["--workspace", str(ws), "find-duplicates", str(source),
                 "--no-reports", "--json", "--progressive"]) == 0
    captured = capsys.readouterr()

    # stdout is the ordinary summary, unchanged by --progressive.
    summary = json.loads(captured.out)
    assert summary["duplicate_groups"] == 1
    assert summary["redundant_bytes"] == 3

    events = _events(captured.err)
    assert events, "expected provisional JSONL on stderr"
    assert all(e.get("provisional") is True for e in events)

    first = _of_type(events, "first_verified_group")
    assert len(first) == 1
    assert first[0]["size_bytes"] == 3
    assert first[0]["elapsed_seconds"] >= 0

    cohorts = _of_type(events, "size_cohort_verified")
    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert cohort["size_bytes"] == 3
    assert cohort["duplicate_groups"] == 1
    assert cohort["duplicate_files"] == 2
    assert cohort["redundant_bytes"] == 3
    assert cohort["errored_files"] == 0

    complete = _of_type(events, "provisional_complete")
    assert len(complete) == 1
    assert complete[0]["duplicate_groups"] == 1
    assert complete[0]["redundant_bytes"] == 3
    assert complete[0]["cohorts_reported"] == 1
    assert "not authority" in complete[0]["note"]


def test_progressive_never_overclaims_same_size_non_duplicates(config, database, tmp_path):
    """A size cohort that holds no duplicates is reported with zero groups, not inflated."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "a").write_bytes(b"abc")  # size 3 duplicate pair
    (source / "b").write_bytes(b"abc")
    (source / "e").write_bytes(b"hello!")  # size 6, same size as f but different bytes
    (source / "f").write_bytes(b"world!")

    summary = find_duplicates(database, config, source, report=False)
    run_id = summary["scan_run_id"]

    buf = io.StringIO()
    reporter = ProvisionalReporter(database, run_id, out=buf, poll_interval=0)
    reporter.start()
    reporter.poll()
    reporter.finish()
    events = _events(buf.getvalue())

    started = _of_type(events, "provisional_started")
    assert len(started) == 1
    assert started[0]["cohorts"] == 2
    assert started[0]["candidate_files"] == 4

    cohorts = {e["size_bytes"]: e for e in _of_type(events, "size_cohort_verified")}
    assert set(cohorts) == {3, 6}
    assert cohorts[3]["duplicate_groups"] == 1
    assert cohorts[3]["redundant_bytes"] == 3
    # The real work: a cohort of same-size-but-different files claims nothing.
    assert cohorts[6]["duplicate_groups"] == 0
    assert cohorts[6]["duplicate_files"] == 0
    assert cohorts[6]["redundant_bytes"] == 0

    complete = _of_type(events, "provisional_complete")[0]
    assert complete["duplicate_groups"] == 1
    assert complete["cohorts_reported"] == 2

    # A re-poll after completion must not re-announce cohorts already reported.
    buf.truncate(0)
    buf.seek(0)
    reporter.poll()
    assert _of_type(_events(buf.getvalue()), "size_cohort_verified") == []


def test_progressive_hardlinks_and_authorises_nothing(config, database, tmp_path, capsys):
    source = tmp_path / "drive"
    source.mkdir()
    (source / "file").write_bytes(b"same")
    (source / "alias").hardlink_to(source / "file")

    summary = find_duplicates(database, config, source, report=False, progressive=True)
    assert summary["duplicate_groups"] == 1
    events = _events(capsys.readouterr().err)

    cohorts = _of_type(events, "size_cohort_verified")
    assert len(cohorts) == 1
    cohort = cohorts[0]
    assert cohort["size_bytes"] == 4
    assert cohort["duplicate_groups"] == 1
    assert cohort["duplicate_files"] == 2
    # Both names share one inode: the duplicate is free, so no redundant bytes are claimed.
    assert cohort["redundant_bytes"] == 0

    # Provisional publication must never have authorised a move or a review decision.
    assert database.fetch_one("SELECT COUNT(*) n FROM move_transactions")["n"] == 0
    assert database.fetch_one("SELECT COUNT(*) n FROM review_decisions")["n"] == 0


def test_progressive_no_candidate_cohorts_emits_no_groups(config, database, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "one").write_bytes(b"1")
    (source / "two").write_bytes(b"22")  # every file a distinct size: no cohorts at all

    summary = find_duplicates(database, config, source, report=False)
    buf = io.StringIO()
    reporter = ProvisionalReporter(database, summary["scan_run_id"], out=buf, poll_interval=0)
    reporter.start()
    reporter.finish()
    events = _events(buf.getvalue())

    assert _of_type(events, "first_verified_group") == []
    assert _of_type(events, "size_cohort_verified") == []
    complete = _of_type(events, "provisional_complete")[0]
    assert complete["duplicate_groups"] == 0
    assert complete["cohorts_reported"] == 0


# --------------------------------------------------------------------- feature B


def _scan_complete(tmp_path):
    """Scan a two-file source into a workspace and return ``(workspace, run_id)``."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "one.txt").write_bytes(b"1")
    (source / "two.txt").write_bytes(b"22")
    ws = tmp_path / "hk"

    from housekeeper.config import load_config
    from housekeeper.database import Database
    from housekeeper.scanner import DriveScanner

    config = load_config(workspace_override=ws)
    database = Database(config.database_path)
    database.initialize()
    try:
        scanner = DriveScanner(database, config)
        scanner.scan(source, incremental=False)
        run_id = scanner.last_run_id
    finally:
        database.close()
    return ws, run_id


def test_inventory_force_legacy_streams_entries(tmp_path, capsys):
    ws, _run = _scan_complete(tmp_path)
    assert main(["--workspace", str(ws), "inventory", "--force-legacy"]) == 0
    captured = capsys.readouterr()

    entries = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    by_path = {e["path"]: e for e in entries}
    assert "one.txt" in by_path and "two.txt" in by_path
    assert by_path["one.txt"]["entry_type"] == "file"
    assert by_path["one.txt"]["size_bytes"] == 1
    # Every object carries the canonical key set.
    assert {"path", "entry_type", "size_bytes", "mtime_ns", "ctime_ns", "device_id",
            "file_id", "nlink"} <= set(by_path["one.txt"])
    assert "legacy inventory" in captured.err


def test_inventory_falls_back_to_legacy(tmp_path, capsys, monkeypatch):
    ws, _run = _scan_complete(tmp_path)

    # The live helper is present but reports no generation for this run: legacy stays authoritative,
    # and the live streamer must not be consulted.
    def _boom(*_args, **_kwargs):
        raise AssertionError("iter_live_entries must not run when there is no live generation")

    fake = types.ModuleType("housekeeper.delta.live")
    fake.live_generation = lambda *_a, **_k: None
    fake.iter_live_entries = _boom
    monkeypatch.setitem(sys.modules, "housekeeper.delta.live", fake)

    assert main(["--workspace", str(ws), "inventory"]) == 0
    captured = capsys.readouterr()
    assert "legacy inventory" in captured.err
    assert any(json.loads(line)["path"] == "one.txt"
               for line in captured.out.splitlines() if line.strip())


def test_inventory_falls_back_when_helper_missing(tmp_path, capsys, monkeypatch):
    ws, _run = _scan_complete(tmp_path)
    # A None sentinel in sys.modules makes the import raise, standing in for the helper not yet
    # existing — the command must degrade to the legacy reader, never error.
    monkeypatch.setitem(sys.modules, "housekeeper.delta.live", None)

    assert main(["--workspace", str(ws), "inventory"]) == 0
    captured = capsys.readouterr()
    assert "legacy inventory" in captured.err
    assert captured.out.strip()


def test_inventory_uses_live_reader_when_available(tmp_path, capsys, monkeypatch):
    ws, run_id = _scan_complete(tmp_path)

    live_rows = [
        {"path": "live/a", "entry_type": "file", "size_bytes": 10},
        {"path": "live/b", "entry_type": "directory", "size_bytes": 0},
    ]
    seen = {}

    def _iter_live(database, config, rid):
        seen["run_id"] = rid
        return iter(live_rows)

    fake = types.ModuleType("housekeeper.delta.live")
    fake.live_generation = lambda database, config, rid: 7
    fake.iter_live_entries = _iter_live
    monkeypatch.setitem(sys.modules, "housekeeper.delta.live", fake)

    assert main(["--workspace", str(ws), "inventory", str(run_id)]) == 0
    captured = capsys.readouterr()
    assert "live inventory (generation 7)" in captured.err
    assert seen["run_id"] == run_id
    streamed = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert streamed == live_rows


def test_inventory_refuses_partial_run(config, database):
    run_id = database.create_scan_run("/synthetic", "fingerprint", "cfg")  # RUNNING, not COMPLETE
    with pytest.raises(SystemExit):
        main(["--workspace", str(config.workspace), "inventory", str(run_id)])


def test_inventory_without_complete_run_errors(tmp_path):
    with pytest.raises(SystemExit):
        main(["--workspace", str(tmp_path / "hk"), "inventory"])
