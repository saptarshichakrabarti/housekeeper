"""Stop a child process on each side of source removal, using only synthetic files."""

import os
import subprocess
import sys

import pytest

from housekeeper.history import reconcile
from housekeeper.transfer_plan import execute_plan, prepare_plan
from tests.test_transfer_plan import _session

_WORKER = """
import os
import sys
from pathlib import Path
from housekeeper.database import Database
from housekeeper.restore import restore_transaction
from housekeeper.transfer_plan import execute_plan

db_path, mode, target, name, when = sys.argv[1:]
db = Database(Path(db_path))
unlink = os.unlink
def interrupt(path, **kwargs):
    if path == name and "dir_fd" in kwargs:
        if when == "after":
            unlink(path, **kwargs)
        os._exit(73)
    return unlink(path, **kwargs)
os.unlink = interrupt
if mode == "move":
    execute_plan(db, target, yes=True)
else:
    restore_transaction(Path(target), yes=True, database=db)
"""


@pytest.mark.skipif(os.name != "posix", reason="verified transfers require POSIX")
@pytest.mark.parametrize("mode", ["move", "restore"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_process_exit_during_transfer(config, database, tmp_path, mode, when):
    sid, src, _, root = _session(config, database, tmp_path)
    plan = prepare_plan(database, sid, root)
    target = plan["plan_id"]
    if mode == "restore":
        target = str(execute_plan(database, target, yes=True))
    result = subprocess.run(
        [sys.executable, "-c", _WORKER, str(database.path), mode, target, src.name, when],
        timeout=30, check=False,
    )
    assert result.returncode == 73
    tx = database.fetch_one("SELECT transaction_run_id FROM move_transactions")[0]
    evidence = reconcile(database, tx)
    assert evidence == reconcile(database, tx)
    assert len(evidence) == 1
    staged = root / src.name
    retained, removed = (staged, src) if mode == "move" else (src, staged)
    assert retained.read_bytes() == b"identical-payload"
    assert removed.exists() == (when == "before")
    assert all(p.read_bytes() == b"identical-payload" for p in src.parent.iterdir())
