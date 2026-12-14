"""Restore preview: read-only, receipt-row based, synthetic tmp fixtures only."""

import json

from housekeeper.database import Database
from housekeeper.hashing import compute_full_hash
from housekeeper.restore_preview import preview_restore

TX = "tx1"


def _build(tmp_path, names=("a", "b")):
    db = Database(tmp_path / "ws" / "h.db")
    db.initialize()
    conn = db.connect()
    rows = {}
    for n, name in enumerate(names, start=1):
        review = tmp_path / "review" / f"{name}.bin"
        review.parent.mkdir(parents=True, exist_ok=True)
        review.write_bytes(name.encode() * 10)
        original = tmp_path / "src" / f"{name}.bin"
        original.parent.mkdir(parents=True, exist_ok=True)
        digest = compute_full_hash(review, "sha256", 8_388_608).digest
        conn.execute(
            """INSERT INTO move_transactions(transaction_run_id,source_entry_id,source_path,
               destination_path,expected_size,expected_hash,expected_hash_algorithm,status)
               VALUES(?,?,?,?,?,?,?,'MOVED')""",
            (TX, n, str(original), str(review), 10, digest, "sha256"),
        )
        rows[n] = (original, review)
    conn.commit()
    db.close()
    return db, rows


def _status(result):
    return {f["entry_id"]: f["status"] for f in result["files"]}


def test_ready_and_json_serialisable_and_no_side_effects(tmp_path):
    db, rows = _build(tmp_path)
    result = preview_restore(db, TX)
    json.dumps(result)
    assert _status(result) == {1: "READY", 2: "READY"}
    assert result["can_restore_all"] and result["read_only"]
    assert all(r.exists() for _o, r in rows.values())
    assert not any(o.exists() for o, _r in rows.values())


def test_selection_and_unmatched_ids(tmp_path):
    db, _rows = _build(tmp_path)
    result = preview_restore(db, TX, entry_ids=[2, 99])
    assert _status(result) == {2: "READY"}
    assert result["scope"] == "selection"
    assert result["unmatched_entry_ids"] == [99]
    assert not result["can_restore_all"]


def test_conflicts_and_altered_copies(tmp_path):
    db, rows = _build(tmp_path, ("a", "b", "c", "d"))
    rows[1][0].write_bytes(b"other")  # occupied by different content
    rows[2][0].write_bytes(rows[2][1].read_bytes())  # already satisfied
    rows[3][1].write_bytes(b"tampered")
    rows[4][1].unlink()
    assert _status(preview_restore(db, TX)) == {
        1: "DESTINATION_EXISTS",
        2: "ALREADY_SATISFIED",
        3: "HASH_MISMATCH",
        4: "MISSING_REVIEW_COPY",
    }
    assert rows[1][0].read_bytes() == b"other"


def test_offline_review_volume_is_unavailable_not_missing(tmp_path):
    db, rows = _build(tmp_path, ("a",))
    rows[1][1].unlink()
    rows[1][1].parent.rmdir()  # stands in for an unmounted volume
    assert _status(preview_restore(db, TX)) == {1: "UNAVAILABLE"}


def test_symlinked_review_copy_is_unsafe(tmp_path):
    db, rows = _build(tmp_path, ("a",))
    real = tmp_path / "real.bin"
    real.write_bytes(rows[1][1].read_bytes())
    rows[1][1].unlink()
    rows[1][1].symlink_to(real)
    assert _status(preview_restore(db, TX)) == {1: "UNSAFE_SOURCE"}


def test_unknown_transaction_and_non_moved_rows(tmp_path):
    db, _rows = _build(tmp_path, ("a",))
    assert preview_restore(db, "nope")["transaction_found"] is False
    import sqlite3

    c = sqlite3.connect(db.path)
    c.execute("UPDATE move_transactions SET status='FAILED'")
    c.commit()
    c.close()
    assert _status(preview_restore(db, TX)) == {1: "NOT_MOVED"}


def test_digest_changes_when_state_changes(tmp_path):
    db, rows = _build(tmp_path, ("a",))
    before = preview_restore(db, TX)["selection_digest"]
    rows[1][0].write_bytes(b"x")
    assert preview_restore(db, TX)["selection_digest"] != before
