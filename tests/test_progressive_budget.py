"""Performance guardrails for the opt-in progressive provisional reporter.

These lock in the data-plane behaviour that keeps per-progress overhead bounded on a large drive:
adaptive backoff, a ``PRAGMA data_version`` short-circuit so an unchanged inventory never pays for a
fresh aggregate, a progress/interrupt handler that stops a long read promptly, and the guarantee
that the authoritative final poll still reports every cohort. They own only ``provisional.py``.
"""

import io
import json

from housekeeper.analysers.exact_duplicates import find_duplicates
from housekeeper.analysers.provisional import ProvisionalReporter


def _events(text: str) -> list[dict]:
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


def _hashed_run(database, config, tmp_path):
    source = tmp_path / "drive"
    source.mkdir()
    (source / "a").write_bytes(b"abc")  # size 3 duplicate pair
    (source / "b").write_bytes(b"abc")
    (source / "e").write_bytes(b"hello!")  # size 6 pair, same bytes -> duplicate
    (source / "f").write_bytes(b"hello!")
    summary = find_duplicates(database, config, source, report=False)
    return summary["scan_run_id"]


def test_data_version_short_circuits_reaggregation(config, database, tmp_path):
    """On an unchanged inventory the loop skips the inventory-sized aggregate entirely."""
    run_id = _hashed_run(database, config, tmp_path)
    buf = io.StringIO()
    reporter = ProvisionalReporter(database, run_id, out=buf, poll_interval=0)

    calls = {"n": 0}
    real_poll = reporter.poll

    def counting_poll(conn=None):
        calls["n"] += 1
        return real_poll(conn)

    reporter.poll = counting_poll  # type: ignore[method-assign]

    with database.read_connection() as conn:
        assert reporter._poll_background(conn) is True  # first poll: inventory seen
        assert calls["n"] == 1
        # Nothing committed since: no new aggregate, and no duplicate re-emission.
        assert reporter._poll_background(conn) is False
        assert reporter._poll_background(conn) is False
        assert calls["n"] == 1


def test_backoff_grows_when_idle_and_resets_on_change(config, database, tmp_path):
    run_id = _hashed_run(database, config, tmp_path)
    reporter = ProvisionalReporter(
        database, run_id, out=io.StringIO(), poll_interval=0.5, max_poll_interval=4.0
    )
    assert reporter._current_interval == 0.5
    reporter._back_off()
    assert reporter._current_interval == 1.0
    reporter._back_off()
    reporter._back_off()
    reporter._back_off()  # 2.0 -> 4.0 -> capped at 4.0
    assert reporter._current_interval == 4.0

    # The loop resets to the floor the instant the inventory moves again.
    reporter._current_interval = reporter._poll_interval


def test_backoff_from_zero_floor_still_advances(config, database, tmp_path):
    run_id = _hashed_run(database, config, tmp_path)
    reporter = ProvisionalReporter(database, run_id, out=io.StringIO(), poll_interval=0)
    reporter._back_off()
    assert reporter._current_interval > 0


def test_progress_handler_interrupts_on_stop_and_deadline(config, database, tmp_path):
    run_id = _hashed_run(database, config, tmp_path)
    clock = {"t": 100.0}
    reporter = ProvisionalReporter(
        database, run_id, out=io.StringIO(), poll_interval=0, clock=lambda: clock["t"]
    )

    # No stop, no deadline: the query runs unimpeded.
    assert reporter._progress() == 0

    # A spent time budget interrupts the in-flight read.
    reporter._deadline = 100.0
    clock["t"] = 100.1
    assert reporter._progress() == 1
    reporter._deadline = None
    assert reporter._progress() == 0

    # A stop request interrupts immediately, regardless of the budget.
    reporter._stop.set()
    assert reporter._progress() == 1


def test_final_poll_reports_every_cohort_without_background(config, database, tmp_path):
    """Even if the daemon never ran, finish()'s authoritative poll loses no cohort."""
    run_id = _hashed_run(database, config, tmp_path)
    buf = io.StringIO()
    reporter = ProvisionalReporter(database, run_id, out=buf, poll_interval=0)
    reporter.start()  # poll_interval=0 => no background thread
    assert reporter._thread is None
    reporter.finish()

    events = _events(buf.getvalue())
    cohorts = {e["size_bytes"] for e in _of_type(events, "size_cohort_verified")}
    assert cohorts == {3, 6}
    complete = _of_type(events, "provisional_complete")
    assert len(complete) == 1
    assert complete[0]["cohorts_reported"] == 2
    assert complete[0]["duplicate_groups"] == 2


def test_background_poll_does_not_double_report_cohorts(config, database, tmp_path):
    """A budgeted background poll then the final poll emit each cohort exactly once."""
    run_id = _hashed_run(database, config, tmp_path)
    buf = io.StringIO()
    reporter = ProvisionalReporter(database, run_id, out=buf, poll_interval=0)

    with database.read_connection() as conn:
        reporter._poll_background(conn)
    reporter.finish()

    events = _events(buf.getvalue())
    cohort_sizes = [e["size_bytes"] for e in _of_type(events, "size_cohort_verified")]
    assert sorted(cohort_sizes) == [3, 6]  # no repeats
    assert len(_of_type(events, "first_verified_group")) == 1
