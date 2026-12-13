"""PR 2 edges: a killed write replays cleanly, large alias groups stay bounded, and an alias that
changed since the scan gets fresh evidence — never a digest it no longer has.

These complement ``test_identity_writer.py`` (the writer's own contract) by driving the full
``ensure_content_identity`` service through the awkward cases: a crash between batches, a hard-link
group far larger than the follower cap, aliases rewritten after the scan, and content minted across
more than one scan run.
"""

from __future__ import annotations

import os

import pytest

import housekeeper.core.identity as identity_module
from housekeeper.core.identity import ensure_content_identity
from housekeeper.core.identity_writer import IdentityBatch
from housekeeper.scanner import DriveScanner


def _unlinked(database):
    """Every file with no content link yet, inode-mates adjacent — the service's candidate order."""
    return database.reader().fetch_all(
        """SELECT e.id,e.scan_run_id,e.absolute_path,e.size_bytes,e.device_id,e.inode_or_file_id,e.nlink
           FROM filesystem_entries e LEFT JOIN entry_content_links l ON l.entry_id=e.id
           WHERE e.entry_type='file' AND l.entry_id IS NULL
           ORDER BY e.device_id,e.inode_or_file_id,e.id"""
    )


class _CrashOnSecondFlush(IdentityBatch):
    """Commits its first batch, then dies before committing the next.

    The shape of a process killed mid-flush: the open transaction is never written, every earlier
    one is durable. ``max_rows`` is small so a modest corpus spans several batches.
    """

    def __init__(self, database, algorithm, **kwargs):
        kwargs["max_rows"] = 8
        super().__init__(database, algorithm, **kwargs)
        self._nonempty = 0

    def flush(self) -> int:
        if self._rows:
            if self._nonempty >= 1:
                raise RuntimeError("process killed before commit")
            self._nonempty += 1
        return super().flush()


def test_a_process_kill_mid_flush_loses_only_the_open_batch_and_replay_completes(
    config, database, tmp_path, monkeypatch
):
    root = tmp_path / "src"
    root.mkdir()
    for i in range(40):
        (root / f"u{i:03d}.bin").write_bytes(f"body {i}".encode())
    DriveScanner(database, config).scan(root, incremental=False)

    monkeypatch.setattr(identity_module, "IdentityBatch", _CrashOnSecondFlush)
    with pytest.raises(RuntimeError, match="killed before commit"):
        ensure_content_identity(database, config, _unlinked(database), writer="batch", workers=1)
    monkeypatch.undo()

    linked = database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"]
    signed = database.fetch_one("SELECT COUNT(*) n FROM file_signatures")["n"]
    assert linked == 8  # exactly the first committed batch; the open one was lost
    assert signed == linked  # no half-written evidence from the dropped batch

    resumed = ensure_content_identity(database, config, _unlinked(database), writer="batch")
    assert resumed["hashed"] == 40 - linked  # the replay redoes only the unlinked remainder
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links")["n"] == 40
    assert database.fetch_one("SELECT COUNT(*) n FROM file_signatures")["n"] == 40
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 40  # all bodies unique
    # Every surviving link is verified and agrees with its signature: the resume left clean evidence.
    corrupt = database.fetch_one(
        """SELECT COUNT(*) n FROM entry_content_links l
           JOIN content_objects c ON c.id=l.content_object_id
           JOIN file_signatures s ON s.entry_id=l.entry_id
           WHERE l.link_status!='VERIFIED' OR s.hash_status!='OK' OR s.full_hash!=c.full_hash"""
    )["n"]
    assert corrupt == 0


def test_a_large_hardlink_alias_group_reads_once_per_cap_and_links_every_name(
    config, database, tmp_path, monkeypatch
):
    monkeypatch.setattr(identity_module, "FOLLOWER_RUN_CAP", 5)
    root = tmp_path / "src"
    root.mkdir()
    orig = root / "orig.bin"
    orig.write_bytes(b"one shared inode, many names" * 40)
    for i in range(23):  # orig + 23 links = 24 names to a single inode
        os.link(orig, root / f"link{i:02d}.bin")
    DriveScanner(database, config).scan(root, incremental=False)
    assert database.fetch_one("SELECT COUNT(*) n FROM filesystem_entries WHERE entry_type='file'")["n"] == 24

    counts = ensure_content_identity(database, config, _unlinked(database), writer="batch", workers=3)
    # One representative read per 1 + cap names: 24 / 6 = 4 reads, never one per name.
    assert counts["hashed"] == 4
    assert counts["reused"] == 20
    assert counts["hashed"] + counts["reused"] == 24
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 1
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM entry_content_links WHERE link_status='VERIFIED'"
    )["n"] == 24
    assert database.fetch_one("SELECT COUNT(DISTINCT content_object_id) n FROM entry_content_links")["n"] == 1


def test_aliases_rewritten_after_the_scan_get_fresh_evidence_not_the_representatives_digest(
    config, database, tmp_path, monkeypatch
):
    monkeypatch.setattr(identity_module, "FOLLOWER_RUN_CAP", 5)
    monkeypatch.setattr(identity_module, "ORPHAN_RETRY_CHUNK", 2)  # force bounded, multi-chunk draining
    root = tmp_path / "src"
    root.mkdir()
    orig = root / "orig.bin"
    orig.write_bytes(b"shared body" * 100)
    for i in range(23):
        os.link(orig, root / f"link{i:02d}.bin")
    DriveScanner(database, config).scan(root, incremental=False)

    # After the scan, break a subset of the aliases to independent, unique content. The scan recorded
    # them as inode-mates of the representative; their live identity no longer matches it.
    rewritten = ["link05.bin", "link11.bin", "link17.bin", "link22.bin"]
    for i, name in enumerate(rewritten):
        (root / name).unlink()
        (root / name).write_bytes(f"rewritten-unique-{i}".encode() * (7 + i))

    counts = ensure_content_identity(
        database, config, _unlinked(database), writer="batch", record_errors=True, workers=3
    )
    assert counts["errors"] == 0
    # One content object for the still-shared inode, plus one per rewritten alias.
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 1 + len(rewritten)
    assert database.fetch_one(
        "SELECT COUNT(*) n FROM entry_content_links WHERE link_status='VERIFIED'"
    )["n"] == 24

    shared = database.fetch_one(
        "SELECT l.content_object_id c,COUNT(*) n FROM entry_content_links l GROUP BY c ORDER BY n DESC LIMIT 1"
    )
    assert shared["n"] == 24 - len(rewritten)  # every unchanged name still shares the one inode
    for name in rewritten:
        row = database.fetch_one(
            """SELECT l.content_object_id c FROM entry_content_links l
               JOIN filesystem_entries e ON e.id=l.entry_id WHERE e.relative_path=?""",
            (name,),
        )
        assert row["c"] != shared["c"]  # the changed alias took fresh content, not a stale digest


def _entry(database, run: int, path: str, size: int) -> int:
    row = database.connect().execute(
        "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,"
        "suffix,entry_type,size_bytes,scan_status) VALUES(?,?,?,?,?,?,?,?,?) RETURNING id",
        (run, "/s", f"/s/{path}", path, path, "", "file", size, "OK"),
    ).fetchone()
    return int(row[0])


def test_aliases_from_mixed_runs_share_one_content_and_a_relink_moves_only_that_alias(database):
    run_a = database.create_scan_run("/s", "fingerprint-a", "t")
    run_b = database.create_scan_run("/s", "fingerprint-b", "t")  # a later run id than run_a
    a1, a2 = _entry(database, run_a, "a1", 4), _entry(database, run_a, "a2", 4)
    b1, b2 = _entry(database, run_b, "b1", 4), _entry(database, run_b, "b2", 4)
    database.connect().commit()

    batch = IdentityBatch(database, "blake3")
    for entry_id, run in ((a1, run_a), (a2, run_a), (b1, run_b), (b2, run_b)):
        batch.add_success(entry_id, run, 4, "x" * 64, "q")
    batch.flush()

    links = {r["content_object_id"] for r in database.fetch_all("SELECT content_object_id FROM entry_content_links")}
    assert len(links) == 1  # all four aliases, across both runs, point at one content object
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 1
    created = database.fetch_one("SELECT created_by_scan_run_id r FROM content_objects")["r"]
    assert created == min(run_a, run_b)  # provenance is the earliest run that minted the content

    # One run-B alias is rewritten to new content: its link moves, the other three keep one row each.
    batch.add_success(b1, run_b, 4, "y" * 64, "q2")
    batch.flush()
    moved = database.fetch_one(
        "SELECT c.full_hash h FROM entry_content_links l JOIN content_objects c ON c.id=l.content_object_id "
        "WHERE l.entry_id=?",
        (b1,),
    )["h"]
    assert moved == "y" * 64
    assert database.fetch_one("SELECT COUNT(*) n FROM entry_content_links WHERE entry_id=?", (b1,))["n"] == 1
    others = {
        r["content_object_id"]
        for r in database.fetch_all(
            "SELECT content_object_id FROM entry_content_links WHERE entry_id IN (?,?,?)", (a1, a2, b2)
        )
    }
    assert others == links  # the untouched three still share the original content object
    assert database.fetch_one("SELECT COUNT(*) n FROM content_objects")["n"] == 2  # old object survives as a parent
