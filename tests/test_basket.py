"""Basket service and template: synthetic in-tmp databases only."""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

from housekeeper.dashboard.filters import filesizeformat, thousands
from housekeeper.database import Database
from housekeeper.review.basket import basket_preview, remove_selection
from housekeeper.review.decisions import create_session, mark_stale_for_entry, record_decision

TEMPLATES = Path(__file__).parents[1] / "src/housekeeper/dashboard/templates"


class Fx:
    def __init__(self, tmp_path):
        self.db = Database(tmp_path / "inv.sqlite")
        self.db.initialize()
        self.c = self.db.connect()
        self.run = self.c.execute(
            "INSERT INTO scan_runs(source_root,source_root_fingerprint,status,completed_at) "
            "VALUES('/r','fp','COMPLETE',CURRENT_TIMESTAMP)"
        ).lastrowid
        self.c.commit()

    def group(self, n=3, size=10, hashed=True):
        """One duplicate group of n files; returns entry ids."""
        gid = self.c.execute(
            "INSERT INTO exact_duplicate_groups(full_hash,size_bytes,member_count) VALUES(?,?,?)",
            (f"h{self.c.total_changes}", size, n),
        ).lastrowid
        ids = []
        for i in range(n):
            eid = self.c.execute(
                "INSERT INTO filesystem_entries(scan_run_id,source_root,absolute_path,relative_path,name,entry_type,size_bytes) "
                "VALUES(?,?,?,?,?,'file',?)",
                (self.run, "r", f"/r/{gid}/{i}", f"{gid}/{i}", str(i), size),
            ).lastrowid
            self.c.execute(
                "INSERT INTO file_signatures(entry_id,full_hash,hash_status) VALUES(?,?,?)",
                (eid, "abc" if hashed else None, "OK"),
            )
            self.c.execute("INSERT INTO exact_duplicate_members(group_id,entry_id) VALUES(?,?)", (gid, eid))
            ids.append(eid)
        self.c.commit()
        self.db.refresh_current_inventory_views()
        return ids


@pytest.fixture
def fx(tmp_path):
    return Fx(tmp_path)


def test_empty_and_chooser(fx):
    assert basket_preview(fx.db)["session"] is None
    a, b = create_session(fx.db, "a"), create_session(fx.db, "b")
    p = basket_preview(fx.db)
    assert p["chooser"] and p["session"] is None and p["rows"] == []
    assert basket_preview(fx.db, a)["session"]["id"] == a
    assert basket_preview(fx.db, 999)["unknown_session"]
    assert b != a


def test_single_session_autoselected(fx):
    sid = create_session(fx.db, "only")
    assert basket_preview(fx.db)["session"]["id"] == sid


def test_counts_keeper_and_removal(fx):
    keep, dup1, dup2 = fx.group()
    sid = create_session(fx.db, "s")
    record_decision(fx.db, sid, "ENTRY", keep, "MARK_KEEP")
    record_decision(fx.db, sid, "ENTRY", dup1, "APPROVE_FOR_REVIEW")
    record_decision(fx.db, sid, "ENTRY", dup2, "APPROVE_FOR_REVIEW")
    p = basket_preview(fx.db, sid)
    assert p["counts"]["selected"] == 2 and p["counts"]["retained"] == 1
    assert p["bytes"]["selected"] == 20 and p["counts"]["eligible"] == 0
    assert all(r["keeper"]["entry_id"] == keep for r in p["rows"])

    remove_selection(fx.db, sid, dup1)
    p = basket_preview(fx.db, sid)
    assert p["counts"]["selected"] == 1 and p["exclusions"] == {"DEFER": 1}
    hist = fx.db.fetch_all(
        "SELECT previous_decision,new_decision FROM review_decision_history WHERE target_id=? ORDER BY id", (dup1,)
    )
    assert [(h[0], h[1]) for h in hist] == [(None, "APPROVE_FOR_REVIEW"), ("APPROVE_FOR_REVIEW", "DEFER")]
    with pytest.raises(ValueError):
        remove_selection(fx.db, sid, dup1)  # no longer selected


def test_stale_and_blocked_stay_visible_and_sorted_first(fx):
    keep, dup1, dup2 = fx.group()
    sid = create_session(fx.db, "s")
    record_decision(fx.db, sid, "ENTRY", keep, "MARK_KEEP")
    record_decision(fx.db, sid, "ENTRY", dup1, "APPROVE_FOR_REVIEW")
    record_decision(fx.db, sid, "ENTRY", dup2, "APPROVE_FOR_REVIEW")
    # Blocked: hash lost after approval. Stale: decision invalidated.
    fx.c.execute("UPDATE file_signatures SET full_hash=NULL WHERE entry_id=?", (dup2,))
    fx.c.commit()
    mark_stale_for_entry(fx.db, dup1)
    p = basket_preview(fx.db, sid)
    assert [r["status"] for r in p["rows"]] == ["stale", "blocked"]
    assert p["rows"][0]["reason_code"] == "DECISION_STALE"
    assert p["rows"][1]["reason_code"] == "NOT_APPROVABLE"
    assert p["counts"]["selected"] == 0 and p["counts"]["stale"] == 1 and p["counts"]["blocked"] == 1


def test_stale_keeper_and_entry_gone_from_current(fx):
    keep, dup1, _dup2 = fx.group()
    sid = create_session(fx.db, "s")
    record_decision(fx.db, sid, "ENTRY", keep, "MARK_KEEP")
    record_decision(fx.db, sid, "ENTRY", dup1, "APPROVE_FOR_REVIEW")
    mark_stale_for_entry(fx.db, keep)
    assert basket_preview(fx.db, sid)["rows"][0]["reason_code"] == "KEEPER_STALE"
    # A newer complete run supersedes the old snapshot: the old entry is preserved, flagged stale.
    fx.c.execute(
        "INSERT INTO scan_runs(source_root,source_root_fingerprint,status,completed_at) "
        "VALUES('/r','fp','COMPLETE',CURRENT_TIMESTAMP)"
    )
    fx.c.commit()
    fx.db.refresh_current_inventory_views()
    p = basket_preview(fx.db, sid)
    assert p["rows"][0]["status"] == "stale"
    assert p["rows"][0]["reason_code"] in {"DECISION_STALE", "ENTRY_NOT_CURRENT"}


def test_eligible_and_pagination(fx):
    ids = fx.group(n=4)
    sid = create_session(fx.db, "s")
    assert basket_preview(fx.db, sid)["counts"]["eligible"] == 4
    for e in ids[1:]:
        record_decision(fx.db, sid, "ENTRY", e, "APPROVE_FOR_REVIEW")
    p = basket_preview(fx.db, sid, limit=2)
    assert len(p["rows"]) == 2 and p["next_offset"] == 2 and p["total_rows"] == 3
    assert p["counts"]["eligible"] == 1
    assert len(basket_preview(fx.db, sid, offset=2, limit=2)["rows"]) == 1


def test_preview_writes_nothing(fx):
    _keep, dup1, _ = fx.group()
    sid = create_session(fx.db, "s")
    record_decision(fx.db, sid, "ENTRY", dup1, "APPROVE_FOR_REVIEW")
    before = fx.c.execute("SELECT COUNT(*) FROM review_decisions").fetchone()[0]
    basket_preview(fx.db, sid)
    assert fx.c.execute("SELECT COUNT(*) FROM review_decisions").fetchone()[0] == before


def test_template_renders_states(fx):
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)
    env.filters.update(filesizeformat=filesizeformat, thousands=thousands)
    tpl = env.get_template("basket.html")
    assert "No review session yet" in tpl.render(basket=basket_preview(fx.db), read_only=False)
    a, _b = create_session(fx.db, "alpha"), create_session(fx.db, "beta")
    assert "Choose a basket" in tpl.render(basket=basket_preview(fx.db), read_only=False)
    keep, dup1, dup2 = fx.group()
    record_decision(fx.db, a, "ENTRY", keep, "MARK_KEEP")
    record_decision(fx.db, a, "ENTRY", dup1, "APPROVE_FOR_REVIEW")
    record_decision(fx.db, a, "ENTRY", dup2, "APPROVE_FOR_REVIEW")
    ready = tpl.render(basket=basket_preview(fx.db, a), read_only=False)
    assert "review validate" in ready and "--dry-run" in ready
    mark_stale_for_entry(fx.db, dup2)
    html = tpl.render(basket=basket_preview(fx.db, a), read_only=False)
    assert f"/basket/{a}/remove" in html and 'name="entry_id"' in html
    assert "re-review them in the wizard" in html and "/wizard" in html
    assert "review export" not in html and "--dry-run" not in html
    assert "/remove" not in tpl.render(basket=basket_preview(fx.db, a), read_only=True)
