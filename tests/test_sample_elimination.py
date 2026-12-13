"""PR 4: sampling may only ever skip a full read it has *proved* unnecessary. Oracle: full hashing."""

from __future__ import annotations

import os

import pytest

import housekeeper.analysers.sample_elimination as sampling
from housekeeper.analysers.exact_duplicates import find_duplicates
from housekeeper.config import load_config
from housekeeper.database import Database

SIZE = 1000


def _body(first: int, tail: int = 0, middle: int = 0) -> bytes:
    data = bytearray(bytes([first]) * SIZE)
    data[SIZE // 2] = middle
    data[-1] = tail
    return bytes(data)


def _make(root):
    root.mkdir()
    files = {
        # all distinct first bytes: every one is provably unique from its prefix
        **{f"unique{i}.bin": _body(10 + i) for i in range(5)},
        # same prefix, differ only in the last byte: sampling must NOT eliminate, hashing separates them
        "tail-a.bin": _body(50, tail=1),
        "tail-b.bin": _body(50, tail=2),
        # same prefix, differ only in the unsampled middle
        "mid-a.bin": _body(60, middle=1),
        "mid-b.bin": _body(60, middle=2),
        # a true duplicate pair
        "dup-a.bin": _body(70),
        "dup-b.bin": _body(70),
    }
    for name, body in files.items():
        (root / name).write_bytes(body)
    os.link(root / "dup-a.bin", root / "dup-hardlink.bin")
    return files


def _workspace(tmp_path, name, enabled, **overrides):
    config = load_config(workspace_override=tmp_path / name)
    settings = config.section("hashing")["sample_elimination"]
    settings.update(enabled=enabled, minimum_file_bytes=256, prefix_bytes=64, **overrides)
    database = Database(config.database_path)
    database.initialize()
    return config, database


def _groups(database):
    rows = database.fetch_all(
        """SELECT g.full_hash,e.relative_path FROM exact_duplicate_groups g
           JOIN exact_duplicate_members m ON m.group_id=g.id JOIN filesystem_entries e ON e.id=m.entry_id"""
    )
    # find_duplicates reports from verified links without publishing groups; derive them the same way.
    if not rows:
        rows = database.fetch_all(
            """SELECT c.full_hash,e.relative_path FROM entry_content_links l
               JOIN content_objects c ON c.id=l.content_object_id JOIN filesystem_entries e ON e.id=l.entry_id
               WHERE c.id IN (SELECT content_object_id FROM entry_content_links GROUP BY content_object_id HAVING COUNT(*)>1)"""
        )
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r["full_hash"], set()).add(r["relative_path"])
    return sorted(sorted(v) for v in out.values())


def _run(tmp_path, name, enabled, root, **overrides):
    config, database = _workspace(tmp_path, name, enabled, **overrides)
    summary = find_duplicates(database, config, root, report=False)
    return database, summary


def test_sampling_equals_the_full_hash_oracle_and_reads_fewer_bytes(tmp_path):
    root = tmp_path / "src"
    _make(root)
    oracle_db, oracle = _run(tmp_path, "oracle", False, root)
    sampled_db, sampled = _run(tmp_path, "sampled", True, root)
    assert _groups(sampled_db) == _groups(oracle_db)
    assert _groups(oracle_db) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]
    assert sampled["duplicate_groups"] == oracle["duplicate_groups"] == 1
    assert sampled["redundant_bytes"] == oracle["redundant_bytes"]
    stats = sampled["sampling"]
    # The five unique-prefix files are spared; tail/middle pairs and the duplicates are hashed fully.
    assert stats["files_eliminated"] == 5 and stats["bytes_not_read"] == 5 * SIZE
    assert sampled["bytes_hashed"] < oracle["bytes_hashed"]
    assert oracle["bytes_hashed"] - sampled["bytes_hashed"] == 5 * SIZE
    assert stats["sampled_bytes"] > 0
    # An eliminated file gets no content link and no signature: a sample is not an identity.
    unlinked = sampled_db.fetch_all(
        """SELECT e.name FROM filesystem_entries e LEFT JOIN entry_content_links l ON l.entry_id=e.id
           WHERE e.entry_type='file' AND l.entry_id IS NULL ORDER BY e.name"""
    )
    assert [r["name"] for r in unlinked] == [f"unique{i}.bin" for i in range(5)]
    assert sampled_db.fetch_one("SELECT COUNT(*) n FROM file_signatures WHERE entry_id IN "
                                "(SELECT e.id FROM filesystem_entries e WHERE e.name LIKE 'unique%')")["n"] == 0
    assert sampled_db.fetch_one("SELECT COUNT(*) n FROM sample_eliminated")["n"] == 0  # scratch is cleaned


def test_disabled_by_default_and_ignored_with_verify(tmp_path):
    root = tmp_path / "src"
    _make(root)
    config = load_config(workspace_override=tmp_path / "ws")
    assert config.section("hashing")["sample_elimination"]["enabled"] is False
    database, summary = _run(tmp_path, "off", False, root)
    assert summary["sampling"] is None or summary["sampling"]["enabled"] is False
    config, database = _workspace(tmp_path, "verify", True)
    verified = find_duplicates(database, config, root, report=False, verify=True)
    assert verified["sampling"] is None  # --verify keeps the full candidate path


def test_a_changed_file_while_sampled_blocks_every_elimination_in_its_cohort(tmp_path, monkeypatch):
    root = tmp_path / "src"
    _make(root)
    real_open = sampling._open_for_hash

    class Mutating:
        def __init__(self, handle, path):
            self._h, self._path = handle, path

        def __enter__(self):
            self._h.__enter__()
            return self

        def __exit__(self, *exc):
            return self._h.__exit__(*exc)

        def fileno(self):
            return self._h.fileno()

        def read(self, n):
            data = self._h.read(n)
            with open(self._path, "ab") as other:  # the source changes mid-sample
                other.write(b"!")
            return data

        def seek(self, n):
            return self._h.seek(n)

    def opener(path, sequential=True):
        handle = real_open(path, sequential)
        return Mutating(handle, path) if path.name == "unique2.bin" else handle

    monkeypatch.setattr(sampling, "_open_for_hash", opener)
    sampled_db, sampled = _run(tmp_path, "sampled", True, root)
    stats = sampled["sampling"]
    assert stats["files_eliminated"] == 0 and stats["cohorts_unresolved"] == 1 and stats["errors"] >= 1
    assert _groups(sampled_db) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]


def test_an_unreadable_peer_means_no_elimination(tmp_path, monkeypatch):
    root = tmp_path / "src"
    _make(root)
    original = sampling.read_sample

    def flaky(path, *args, **kwargs):
        if path.name == "unique0.bin":
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(sampling, "read_sample", flaky)
    database, summary = _run(tmp_path, "sampled", True, root)
    assert summary["sampling"]["files_eliminated"] == 0
    assert summary["sampling"]["cohorts_unresolved"] == 1
    assert _groups(database) == [["dup-a.bin", "dup-b.bin", "dup-hardlink.bin"]]


def test_cached_peers_without_samples_are_sampled_so_the_whole_cohort_is_compared(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    for i in range(3):
        (root / f"old{i}.bin").write_bytes(_body(20 + i))
    config, database = _workspace(tmp_path, "ws", False)
    find_duplicates(database, config, root, report=False)  # peers now carry full hashes, no samples
    assert database.fetch_one("SELECT COUNT(*) n FROM file_samples")["n"] == 0
    (root / "new.bin").write_bytes(_body(99))
    config.section("hashing")["sample_elimination"]["enabled"] = True
    summary = find_duplicates(database, config, root, report=False)
    stats = summary["sampling"]
    assert stats["files_sampled"] == 4  # three cached peers plus the new file, one read each
    assert stats["files_eliminated"] >= 1 and stats["files_eliminated"] <= 4
    assert summary["duplicate_groups"] == 0
    # A new copy of an old file must still be found: same prefix, so it is hashed in full.
    (root / "copy.bin").write_bytes(_body(20))
    again = find_duplicates(database, config, root, report=False)
    assert again["duplicate_groups"] == 1


def test_a_low_yield_cohort_is_hashed_in_full_after_the_pilot(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    for i in range(40):
        (root / f"same{i:02d}.bin").write_bytes(_body(5, tail=i))  # identical samples: nothing eliminable
    oracle_db, oracle = _run(tmp_path, "oracle", False, root)
    sampled_db, sampled = _run(tmp_path, "sampled", True, root, pilot_files=8)
    stats = sampled["sampling"]
    assert stats["cohorts_bypassed"] == 1 and stats["files_eliminated"] == 0
    assert stats["files_sampled"] == 8  # only the pilot was read
    assert sampled["bytes_hashed"] == oracle["bytes_hashed"] == 40 * SIZE
    assert _groups(sampled_db) == _groups(oracle_db) == []


def test_stored_samples_are_reused_and_revalidated_against_the_live_file(tmp_path):
    root = tmp_path / "src"
    _make(root)
    config, database = _workspace(tmp_path, "ws", True)
    first = find_duplicates(database, config, root, report=False)["sampling"]
    second = find_duplicates(database, config, root, report=False, verify=False)["sampling"]
    # Rescan creates new entry rows, so samples are keyed afresh; within one snapshot reuse is exact.
    assert first["files_sampled"] > 0 and second["files_eliminated"] == first["files_eliminated"]
    entry = database.fetch_one("SELECT entry_id,mtime_ns FROM file_samples LIMIT 1")
    path = database.fetch_one("SELECT absolute_path FROM filesystem_entries WHERE id=?", (entry["entry_id"],))["absolute_path"]
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))  # the file changed since sampling
    from housekeeper.analysers.scope import AnalyserScope

    run_id = database.fetch_one("SELECT MAX(id) n FROM scan_runs")["n"]
    stats = sampling.eliminate_by_sample(database, config, AnalyserScope.for_run(run_id))
    # The stale sample (mtime moved) was not trusted: that file was read again.
    assert stats["files_sampled"] >= 1


@pytest.mark.parametrize("bad", [0, -1, "x", True])
def test_settings_are_validated(bad):
    from housekeeper.config import load_config, validate_config

    config = load_config()
    config.data["hashing"]["sample_elimination"]["prefix_bytes"] = bad
    with pytest.raises(ValueError, match="prefix_bytes"):
        validate_config(config.data)
