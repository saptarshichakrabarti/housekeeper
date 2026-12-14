import hashlib
import json
import os

import pytest

from housekeeper.database import Database
from housekeeper.history import history, reconcile

RUN = "transaction-abc"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _setup(tmp_path, rows):
    """rows: (src_bytes|None, dst_bytes|None, status, log_status|None)"""
    db = Database(tmp_path / "db" / "h.db")
    db.initialize()
    (tmp_path / "db" / "manifests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "dst").mkdir(exist_ok=True)
    log = []
    for i, (sb, db_bytes, status, log_status) in enumerate(rows):
        s, d = tmp_path / "src" / f"f{i}", tmp_path / "dst" / f"f{i}"
        if sb is not None:
            s.write_bytes(sb)
        if db_bytes is not None:
            d.write_bytes(db_bytes)
        db.connect().execute(
            """INSERT INTO move_transactions(transaction_run_id,source_path,destination_path,
               expected_size,expected_hash,expected_hash_algorithm,status) VALUES(?,?,?,?,?,?,?)""",
            (RUN, str(s), str(d), 3, _digest(b"abc"), "sha256", status),
        )
        if log_status:
            log.append({"source_path": str(s), "destination_path": str(d), "status": log_status})
    db.connect().commit()
    (tmp_path / "db" / "manifests" / f"{RUN}.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in log)
    )
    return db


def _classes(db):
    return [r["classification"] for r in reconcile(db, RUN)]


def test_classification_table(tmp_path):
    db = _setup(
        tmp_path,
        [
            (b"abc", None, "PREPARED", None),  # source intact
            (b"abc", b"abc", "PREPARED", None),  # both
            (None, b"abc", "PREPARED", None),  # repair candidate
            (None, b"abc", "MOVED", "MOVED"),  # consistent
            (None, None, "FAILED", None),  # both missing
            (b"abc", b"zzz", "FAILED", None),  # mismatch
        ],
    )
    assert _classes(db) == [
        "SOURCE_INTACT",
        "BOTH_VERIFIED",
        "RECEIPT_REPAIR_CANDIDATE",
        "CONSISTENT_MOVED",
        "CONFLICT",
        "CONFLICT",
    ]
    json.dumps(reconcile(db, RUN))  # JSON ready


def test_read_only_and_idempotent(tmp_path):
    db = _setup(tmp_path, [(b"abc", b"abc", "PLANNED", None)])
    db.close()
    files = sorted(p for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".db-wal")
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files if "-shm" not in p.name}
    first = reconcile(db, RUN)
    assert reconcile(db, RUN) == first
    history(db)
    after = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}
    assert before == after


def test_symlink_never_followed(tmp_path):
    db = _setup(tmp_path, [(None, None, "FAILED", None)])
    real = tmp_path / "real"
    real.write_bytes(b"abc")
    os.symlink(real, tmp_path / "dst" / "f0")
    row = reconcile(db, RUN)[0]
    assert row["destination_state"] == "UNSAFE"
    assert row["classification"] == "CONFLICT"
    assert real.read_bytes() == b"abc"


def test_missing_parent_is_unavailable_not_absent(tmp_path):
    db = _setup(tmp_path, [(b"abc", None, "PREPARED", None)])
    db.connect().execute(
        "UPDATE move_transactions SET destination_path=?", (str(tmp_path / "offline" / "f0"),)
    )
    db.connect().commit()
    assert _classes(db) == ["UNAVAILABLE"]


def test_truncated_log_and_disagreement(tmp_path):
    db = _setup(tmp_path, [(None, b"abc", "PREPARED", "MOVED")])
    log = tmp_path / "db" / "manifests" / f"{RUN}.jsonl"
    log.write_text(log.read_text() + '{"source_pa')
    row = reconcile(db, RUN)[0]
    assert row["log_unreadable_lines"] == 1
    assert any("log says MOVED" in n for n in row["notes"])
    assert row["requires_confirmation"]


def test_history_separates_dry_runs_and_flags_unfinished(tmp_path):
    db = _setup(tmp_path, [(b"abc", None, "PLANNED", None)])
    db.connect().execute(
        """INSERT INTO move_transactions(transaction_run_id,source_path,destination_path,status)
           VALUES('transaction-dry','/x','/y','DRY_RUN')"""
    )
    db.connect().commit()
    h = history(db)
    assert [r["run_id"] for r in h["dry_runs"]] == ["transaction-dry"]
    run = h["runs"][0]
    assert run["unfinished"] and run["receipt"]["present"]
    assert run["recovery_action"].endswith(RUN)


def test_unknown_run_and_bad_id(tmp_path):
    db = _setup(tmp_path, [(b"abc", None, "PLANNED", None)])
    with pytest.raises(ValueError):
        reconcile(db, "nope")
    with pytest.raises(ValueError):
        reconcile(db, "../evil")
