"""Bounded-memory vanished-entry reconciliation on a *real* resume.

A directory interrupted mid-read is LEASED; its listing may be partly committed. When the run
resumes, that directory is replayed, and any entry it no longer contains must be removed — for a
directory of *any* size, in bounded memory (the surviving names stream to the durable
``scan_reconcile_seen`` staging table, never an in-process set), and across *repeated*
interruptions. These tests drive the behaviour through the actual scanner resume path, serial and
parallel, rather than poking work rows directly.
"""

from __future__ import annotations

from housekeeper.core import scan_work
from housekeeper.jobs import JobPaused
from housekeeper.scanner import DriveScanner

# --------------------------------------------------------------------------- helpers


def _one_big_dir(root, files: int, branches: int = 0, branch_files: int = 0):
    """``root/big`` with ``files`` files, optionally ``branches`` subdirs of ``branch_files`` each.

    The subdirectory names sort *before* the files (``branch_`` < ``f_``), so their directory rows
    are among the first entries staged when ``big`` is read.
    """
    root.mkdir(parents=True)
    big = root / "big"
    big.mkdir()
    for b in range(branches):
        sub = big / f"branch_{b:03d}"
        sub.mkdir()
        for f in range(branch_files):
            (sub / f"bf_{f:03d}.txt").write_text(f"{b}-{f}")
    for f in range(files):
        (big / f"f_{f:04d}.txt").write_text(f"file {f}")
    return root


def _interrupt_at_flush(monkeypatch, target: int):
    """Pause the scan immediately after the ``target``-th committed flush.

    A flush commits mid-directory for a directory larger than one batch, so this leaves the current
    directory LEASED with some of its rows durable — exactly the partial-replay state resume must
    reconcile. Returns the real ``_flush`` so the caller can restore it before resuming.
    """
    real_flush = DriveScanner._flush
    count = {"n": 0}

    def flushing(self, *args, **kwargs):
        real_flush(self, *args, **kwargs)
        count["n"] += 1
        if count["n"] >= target:
            raise JobPaused("simulated interruption mid-directory")

    monkeypatch.setattr(DriveScanner, "_flush", flushing)
    return real_flush


def _files_on_disk(root) -> set[str]:
    return {
        str(p.relative_to(root)).replace("\\", "/")
        for p in root.rglob("*")
        if p.is_file()
    }


def _entries(database, run_id=None, kind="file") -> set[str]:
    sql = f"SELECT relative_path FROM filesystem_entries WHERE entry_type='{kind}'"
    params: tuple = ()
    if run_id is not None:
        sql += " AND scan_run_id=?"
        params = (run_id,)
    return {r["relative_path"] for r in database.fetch_all(sql, params)}


def _staging_count(database, run_id) -> int:
    row = database.fetch_one(
        "SELECT COUNT(*) n FROM scan_reconcile_seen WHERE scan_run_id=?", (run_id,)
    )
    return int(row["n"]) if row else 0


def _dir_states(database):
    return {
        r["relative_path"]: r["state"]
        for r in database.fetch_all("SELECT relative_path,state FROM scan_directory_work")
    }


# --------------------------------------------------------------------------- the no-cap invariant


def test_reconciliation_has_no_entry_cap():
    """The old 2M-entry ceiling that silently skipped reconciliation is gone for good."""
    assert not hasattr(scan_work, "RECONCILE_MAX_ENTRIES")


# --------------------------------------------------------------------------- serial


def test_vanished_file_in_replayed_directory_is_removed_on_resume(
    config, database, tmp_path, monkeypatch
):
    root = _one_big_dir(tmp_path / "src", files=40)
    config.section("scanner")["batch_size"] = 5
    real_flush = _interrupt_at_flush(monkeypatch, target=2)
    scanner = DriveScanner(database, config)
    try:
        scanner.scan(root, incremental=False)
    except JobPaused:
        pass
    run_id = scanner.last_run_id
    assert _dir_states(database).get("big") in ("LEASED", "PENDING")
    committed = sorted(_entries(database, run_id))
    assert committed, "the interruption must leave some of big/ committed"

    # Delete a file that was already committed: on resume big/ is replayed and the vanished row,
    # absent from the freshly streamed names, must be reconciled away.
    gone = committed[0]
    (root / gone).unlink()

    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"
    assert not database.fetch_one(
        "SELECT 1 FROM filesystem_entries WHERE scan_run_id=? AND relative_path=?",
        (run_id, gone),
    )
    # The resumed inventory equals what is actually on disk now — nothing stale left behind.
    assert _entries(database, run_id) == _files_on_disk(root)
    # Bounded memory: the staging table is drained as directories complete and empty at the end.
    assert _staging_count(database, run_id) == 0


def test_many_vanished_files_reconciled_in_bounded_memory(
    config, database, tmp_path, monkeypatch
):
    """Several committed files vanish at once; all are reconciled, staging stays drained."""
    root = _one_big_dir(tmp_path / "src", files=60)
    config.section("scanner")["batch_size"] = 4
    real_flush = _interrupt_at_flush(monkeypatch, target=3)
    scanner = DriveScanner(database, config)
    try:
        scanner.scan(root, incremental=False)
    except JobPaused:
        pass
    run_id = scanner.last_run_id
    committed = sorted(_entries(database, run_id))
    assert len(committed) >= 4
    for victim in committed[:3]:
        (root / victim).unlink()

    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert _entries(database, run_id) == _files_on_disk(root)
    assert _staging_count(database, run_id) == 0


def test_reconciliation_survives_repeated_interruptions(
    config, database, tmp_path, monkeypatch
):
    """A directory interrupted *twice* is still a replay the second time and still reconciles."""
    root = _one_big_dir(tmp_path / "src", files=50)
    config.section("scanner")["batch_size"] = 5

    # First interruption, mid-big.
    real_flush = _interrupt_at_flush(monkeypatch, target=2)
    scanner = DriveScanner(database, config)
    try:
        scanner.scan(root, incremental=False)
    except JobPaused:
        pass
    run_id = scanner.last_run_id
    assert _dir_states(database).get("big") in ("LEASED", "PENDING")

    # Second interruption on the first resume: big is re-leased (attempt grows) and still replaying.
    _interrupt_at_flush(monkeypatch, target=1)
    try:
        DriveScanner(database, config).scan(root, resume=True, incremental=False)
    except JobPaused:
        pass
    assert _dir_states(database).get("big") in ("LEASED", "PENDING")
    attempt = database.fetch_one(
        "SELECT attempt FROM scan_directory_work WHERE scan_run_id=? AND relative_path='big'",
        (run_id,),
    )["attempt"]
    assert attempt >= 2, "the replay bit must survive the second interruption"

    # Now a committed file vanishes and the run finishes: it must still be reconciled.
    committed = sorted(_entries(database, run_id))
    gone = committed[0]
    (root / gone).unlink()

    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"
    assert _entries(database, run_id) == _files_on_disk(root)
    assert _staging_count(database, run_id) == 0


def test_resume_without_vanished_entries_keeps_everything(
    config, database, tmp_path, monkeypatch
):
    """Reconciliation must not delete entries that still exist: a plain resume is lossless."""
    root = _one_big_dir(tmp_path / "src", files=30)
    config.section("scanner")["batch_size"] = 5
    real_flush = _interrupt_at_flush(monkeypatch, target=2)
    scanner = DriveScanner(database, config)
    try:
        scanner.scan(root, incremental=False)
    except JobPaused:
        pass
    run_id = scanner.last_run_id

    monkeypatch.setattr(DriveScanner, "_flush", real_flush)
    counts = DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert counts["files"] == 30
    assert _entries(database, run_id) == _files_on_disk(root)
    assert _staging_count(database, run_id) == 0


# --------------------------------------------------------------------------- parallel / orphan subtree


def _directory_rows(database, run_id) -> list[str]:
    """Committed directory paths of a run, root first, then every directory entry it recorded."""
    rows = database.fetch_all(
        "SELECT relative_path FROM filesystem_entries "
        "WHERE scan_run_id=? AND entry_type='directory' ORDER BY relative_path",
        (run_id,),
    )
    return [""] + [r["relative_path"] for r in rows]


def _reconstruct_interrupted_state(database, run_id, *, leased: str) -> None:
    """Rewrite a completed run's durable state into the mid-flight shape resume must reconcile.

    The parent-leased-while-a-child-subtree-is-committed shape is only reached under concurrent
    readers and depends on timing, so the old test raced for it and skipped when it missed. Here it
    is built deterministically from a *real* finished scan: the run's committed ``filesystem_entries``
    are kept untouched (they are the record reconciliation diffs against), the run is marked
    INTERRUPTED, and genuine ``scan_directory_work`` rows are written — every directory DONE except
    ``leased``, which is left LEASED with ``attempt>=1`` so the resume treats it as a replay whose
    listing may be partly committed. No work row is fabricated for a path the scan never recorded.
    """
    connection = database.connect()
    connection.execute("UPDATE scan_runs SET status='INTERRUPTED' WHERE id=?", (run_id,))
    connection.execute("DELETE FROM scan_directory_work WHERE scan_run_id=?", (run_id,))
    for path in _directory_rows(database, run_id):
        if path == leased:
            connection.execute(
                "INSERT INTO scan_directory_work"
                "(scan_run_id,relative_path,hidden,state,lease_owner,attempt) "
                "VALUES(?,?,0,'LEASED',NULL,1)",
                (run_id, path),
            )
        else:
            connection.execute(
                "INSERT INTO scan_directory_work"
                "(scan_run_id,relative_path,hidden,state,attempt) VALUES(?,?,0,'DONE',1)",
                (run_id, path),
            )
    connection.commit()


def test_parallel_resume_reconciles_vanished_orphan_subtree(
    config, database, tmp_path
):
    """A child directory fully scanned while its parent was still leased, then deleted, has its
    whole committed subtree reconciled away when the parent is replayed.

    This parent-leased-while-child-subtree-committed state is only reachable with concurrent
    readers and depends on timing, so it is reconstructed deterministically rather than raced for:
    a full scan commits the real inventory and work rows, which are then rewritten into exactly that
    interrupted shape (``big/`` LEASED as a replay, ``big/branch_000`` and every other directory
    DONE with its subtree committed). The resume then runs parallel for real.
    """
    import shutil

    root = _one_big_dir(tmp_path / "src", files=400, branches=3, branch_files=4)
    config.section("performance")["storage_profile"] = "ssd"
    config.section("performance")["overrides"] = {"traversal_workers": 4}
    config.section("scanner")["batch_size"] = 20

    # A real, complete scan: every file and directory is committed and every directory finished DONE.
    DriveScanner(database, config).scan(root, incremental=False)
    run_id = database.fetch_one(
        "SELECT id FROM scan_runs ORDER BY id DESC LIMIT 1"
    )["id"]

    # Rewrite that finished run into the mid-flight shape: big/ LEASED (a replay), everything else
    # DONE. big/branch_000 is therefore a child fully scanned (DONE, subtree committed) while its
    # parent is still leased — the exact state only concurrency produced before.
    done_branch = "big/branch_000"
    _reconstruct_interrupted_state(database, run_id, leased="big")
    states = _dir_states(database)
    assert states["big"] == "LEASED"
    assert states[done_branch] == "DONE"
    subtree = {p for p in _entries(database, run_id) if p.startswith(done_branch + "/")}
    assert subtree, "the finished branch must have committed files to orphan"

    # Delete the whole finished branch and resume: big/ is replayed, so the branch and every file
    # beneath it — now orphaned — must be reconciled away.
    shutil.rmtree(root / done_branch)

    DriveScanner(database, config).scan(root, resume=True, incremental=False)

    assert database.fetch_one("SELECT status FROM scan_runs")["status"] == "COMPLETE"
    # Neither the branch directory row nor any of its former descendants survive.
    survivors = database.fetch_all(
        "SELECT relative_path FROM filesystem_entries WHERE scan_run_id=? AND "
        "(relative_path=? OR relative_path LIKE ?)",
        (run_id, done_branch, done_branch + "/%"),
    )
    assert survivors == []
    # And the branch's work rows are gone too, so it is never re-walked into a spurious failure.
    work_rows = database.fetch_all(
        "SELECT relative_path FROM scan_directory_work WHERE scan_run_id=? AND "
        "(relative_path=? OR relative_path LIKE ?)",
        (run_id, done_branch, done_branch + "/%"),
    )
    assert work_rows == []
    assert _entries(database, run_id) == _files_on_disk(root)
    assert _staging_count(database, run_id) == 0
