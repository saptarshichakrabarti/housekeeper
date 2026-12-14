"""Guarded evidence reads: no links, no TOCTOU, contradictions block, unavailable is not absent."""

import hashlib
import json
import os
import sqlite3

from housekeeper import guarded_evidence as ge
from housekeeper.database import Database
from housekeeper.history import reconcile
from housekeeper.restore_preview import preview_restore

RUN = "transaction-g1"
DATA = b"abc"
SHA = hashlib.sha256(DATA).hexdigest()


def _snapshot(root):
    return {p: p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and p.suffix != ".db"
            and "-wal" not in p.name and "-shm" not in p.name}


def test_probe_states(tmp_path):
    f = tmp_path / "f"
    f.write_bytes(DATA)
    assert ge.probe(str(f), "sha256", SHA, 3)["state"] == "VERIFIED"
    assert ge.probe(str(f), "sha256", SHA, 4)["state"] == "MISMATCH"  # size wins before hashing
    assert ge.probe(str(f), "sha256", "0" * 64, 3)["state"] == "MISMATCH"
    assert ge.probe(str(f), "sha256", None)["state"] == "PRESENT_UNVERIFIED"
    assert ge.probe(str(tmp_path / "nope"), "sha256", SHA)["state"] == "ABSENT"
    assert ge.probe(str(tmp_path / "gone" / "x"), "sha256", SHA)["state"] == "UNAVAILABLE"
    assert ge.probe("relative/x", "sha256", SHA)["state"] == "UNSAFE"
    assert ge.probe(str(tmp_path), "sha256", SHA)["state"] == "UNSAFE"  # directory


def test_symlink_file_dir_and_hardlink_refused(tmp_path):
    real = tmp_path / "real"
    real.write_bytes(DATA)
    os.symlink(real, tmp_path / "link")
    (tmp_path / "d").mkdir()
    os.symlink(tmp_path, tmp_path / "d" / "up")
    os.link(real, tmp_path / "hard")
    assert ge.probe(str(tmp_path / "link"), "sha256", SHA)["state"] == "UNSAFE"
    assert ge.probe(str(tmp_path / "d" / "up" / "real"), "sha256", SHA)["state"] == "UNSAFE"
    assert ge.probe(str(real), "sha256", SHA)["state"] == "UNSAFE"  # nlink 2


def test_swap_during_read_is_unsafe(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(DATA)
    real_read = os.read

    def swapping(fd, n):
        out = real_read(fd, n)
        if out:
            f.write_bytes(b"changed-content")  # same inode, different size: caught after the read
        return out

    monkeypatch.setattr(ge.os, "read", swapping)
    assert ge.probe(str(f), "sha256", SHA)["state"] == "UNSAFE"


def test_entry_replaced_during_read_is_unsafe(tmp_path, monkeypatch):
    f = tmp_path / "f"
    f.write_bytes(DATA)
    real_read = os.read

    def replacing(fd, n):
        out = real_read(fd, n)
        if out:
            os.replace(_other(tmp_path), f)  # new inode at the same name
        return out

    monkeypatch.setattr(ge.os, "read", replacing)
    assert ge.probe(str(f), "sha256", SHA)["state"] == "UNSAFE"


def _other(tmp_path):
    o = tmp_path / "other"
    o.write_bytes(DATA)
    return o


def test_receipt_reader_anchored(tmp_path):
    ws = tmp_path / "ws"
    (ws / "manifests").mkdir(parents=True)
    (ws / "manifests" / "r.jsonl").write_bytes(b"x\n")
    assert ge.read_receipt("manifests/r.jsonl", ws) == ("OK", b"x\n")
    assert ge.read_receipt("manifests/none.jsonl", ws)[0] == "ABSENT"
    assert ge.read_receipt("../escape", ws)[0] == "UNSAFE"
    assert ge.read_receipt("manifests/r.jsonl", ws, limit=1)[0] == "TOO_LARGE"
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(b"secret")
    os.symlink(outside, ws / "manifests" / "l.jsonl")
    assert ge.read_receipt("manifests/l.jsonl", ws) == ("UNSAFE", b"")
    os.symlink(tmp_path, ws / "esc")
    assert ge.read_receipt("esc/outside.jsonl", ws)[0] == "UNSAFE"


def _db(tmp_path, rows, log=None, log_raw=None):
    db = Database(tmp_path / "ws" / "h.db")
    db.initialize()
    (tmp_path / "ws" / "manifests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "dst").mkdir(exist_ok=True)
    conn = db.connect()
    for i, (sb, dbytes, status, restore) in enumerate(rows):
        s, d = tmp_path / "src" / f"f{i}", tmp_path / "dst" / f"f{i}"
        if sb is not None:
            s.write_bytes(sb)
        if dbytes is not None:
            d.write_bytes(dbytes)
        conn.execute(
            """INSERT INTO move_transactions(transaction_run_id,source_entry_id,source_path,destination_path,
               expected_size,expected_hash,expected_hash_algorithm,status,restore_status) VALUES(?,?,?,?,?,?,?,?,?)""",
            (RUN, i + 1, str(s), str(d), 3, SHA, "sha256", status, restore),
        )
    conn.commit()
    rec = tmp_path / "ws" / "manifests" / f"{RUN}.jsonl"
    if log_raw is not None:
        rec.write_bytes(log_raw)
    elif log is not None:
        rec.write_text("".join(json.dumps(r) + "\n" for r in log))
    return db


def _entry(tmp_path, i, status="MOVED", **extra):
    return {"source_path": str(tmp_path / "src" / f"f{i}"), "destination_path": str(tmp_path / "dst" / f"f{i}"),
            "status": status, "expected_hash": SHA, "expected_size": 3, "expected_hash_algorithm": "sha256", **extra}


def test_receipt_symlink_or_unreadable_is_ambiguous_not_consistent(tmp_path):
    db = _db(tmp_path, [(None, DATA, "MOVED", None)])
    outside = tmp_path / "outside.jsonl"
    outside.write_text(json.dumps(_entry(tmp_path, 0)) + "\n")
    os.symlink(outside, tmp_path / "ws" / "manifests" / f"{RUN}.jsonl")
    row = reconcile(db, RUN)[0]
    assert row["log_state"] == "UNSAFE" and row["classification"] == "UNAVAILABLE"
    assert not row["log_present"]


def test_missing_receipt_never_consistent(tmp_path):
    db = _db(tmp_path, [(None, DATA, "MOVED", None)])
    row = reconcile(db, RUN)[0]
    assert row["log_state"] == "ABSENT"
    assert row["classification"] == "RECEIPT_REPAIR_CANDIDATE"


def test_contradictions_block(tmp_path):
    cases = {
        "dup statuses": ([_entry(tmp_path, 0), _entry(tmp_path, 0, "FAILED")], (None, DATA, "MOVED", None)),
        "hash differs": ([_entry(tmp_path, 0, expected_hash="f" * 64)], (None, DATA, "MOVED", None)),
        "size differs": ([_entry(tmp_path, 0, expected_size=99)], (None, DATA, "MOVED", None)),
        "db vs log": ([_entry(tmp_path, 0, "FAILED")], (None, DATA, "MOVED", None)),
        "no record": ([_entry(tmp_path, 9)], (None, DATA, "MOVED", None)),
        "moved, dest absent": ([_entry(tmp_path, 0)], (DATA, None, "MOVED", None)),
        "dry run wrote": ([_entry(tmp_path, 0, "DRY_RUN")], (DATA, DATA, "DRY_RUN", None)),
    }
    for name, (log, row) in cases.items():
        sub = tmp_path / name.replace(" ", "_").replace(",", "")
        sub.mkdir()
        log = [{**r, "source_path": r["source_path"].replace(str(tmp_path), str(sub)),
                "destination_path": r["destination_path"].replace(str(tmp_path), str(sub))} for r in log]
        out = reconcile(_db(sub, [row], log), RUN)[0]
        assert out["classification"] == "CONFLICT", name
        assert out["notes"], name
        assert not out["requires_confirmation"], name


def test_restored_row_with_absent_destination_is_not_a_contradiction(tmp_path):
    db = _db(tmp_path, [(DATA, None, "MOVED", "RESTORED")], [_entry(tmp_path, 0)])
    assert reconcile(db, RUN)[0]["classification"] == "SOURCE_INTACT"


def test_size_mismatch_with_same_hash_field_is_conflict(tmp_path):
    db = _db(tmp_path, [(DATA + b"x", None, "PREPARED", None)])
    assert reconcile(db, RUN)[0]["classification"] == "CONFLICT"


def test_reconcile_writes_nothing(tmp_path):
    db = _db(tmp_path, [(DATA, DATA, "PREPARED", None)], [_entry(tmp_path, 0, "MOVED")])
    db.close()
    before = _snapshot(tmp_path)
    first = reconcile(db, RUN)
    assert reconcile(db, RUN) == first
    assert _snapshot(tmp_path) == before


# --- restore preview -------------------------------------------------------------------------


def _preview_db(tmp_path):
    db = _db(tmp_path, [(None, DATA, "MOVED", None)])
    db.close()
    return db, tmp_path / "src" / "f0", tmp_path / "dst" / "f0"


def _status(db):
    return preview_restore(db, RUN)["files"][0]["status"]


def test_preview_digest_binds_identity_and_size(tmp_path):
    db, _orig, review = _preview_db(tmp_path)
    before = preview_restore(db, RUN)
    assert before["files"][0]["review_identity"][0] == "VERIFIED"
    # same bytes, new inode: status unchanged but digest must change
    tmp = tmp_path / "copy"
    tmp.write_bytes(DATA)
    os.replace(tmp, review)
    after = preview_restore(db, RUN)
    assert after["files"][0]["status"] == "READY"
    assert after["selection_digest"] != before["selection_digest"]
    # recorded size change in the receipt row also changes the digest
    c = sqlite3.connect(db.path)
    c.execute("UPDATE move_transactions SET expected_size=4")
    c.commit()
    c.close()
    assert _status(db) == "HASH_MISMATCH"
    assert preview_restore(db, RUN)["selection_digest"] != after["selection_digest"]


def test_preview_refuses_links_and_missing_identity(tmp_path):
    db, orig, review = _preview_db(tmp_path)
    real = tmp_path / "real"
    real.write_bytes(b"precious")
    os.symlink(real, orig)  # original path is a link: never followed, never overwritten
    assert _status(db) == "UNSAFE_DESTINATION"
    assert real.read_bytes() == b"precious"
    orig.unlink()
    os.link(review, tmp_path / "second")
    assert _status(db) == "UNSAFE_SOURCE"
    os.unlink(tmp_path / "second")
    c = sqlite3.connect(db.path)
    c.execute("UPDATE move_transactions SET expected_hash=NULL")
    c.commit()
    c.close()
    assert _status(db) == "NO_RECORDED_IDENTITY"


def test_preview_offline_original_is_unavailable(tmp_path):
    db, orig, _review = _preview_db(tmp_path)
    orig.parent.rmdir()
    assert _status(db) == "UNAVAILABLE"
    assert not preview_restore(db, RUN)["can_restore_all"]


def test_preview_writes_nothing(tmp_path):
    db, orig, _review = _preview_db(tmp_path)
    before = _snapshot(tmp_path)
    preview_restore(db, RUN)
    assert _snapshot(tmp_path) == before and not orig.exists()
