"""原件巡检摘要只供定位，不能触发下载、写回清单或替代正式回执。"""

import json
from datetime import datetime, timedelta

import pytest
from app.commands.fund_daily_focus import main
from app.services import fund_008888_document_watch as watch
from app.services import fund_008888_local as local
from app.services import fund_daily_focus as view
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from tests.test_fund_daily_focus import AT, CODE
from tests.test_fund_daily_focus import case as case

CUTOFF = AT.replace(hour=0, minute=30)
DETAIL = {"section": "local", "field": "documents"}


def test_real_snapshot_isolated_by_account_and_planned_cutoff(case, monkeypatch, tmp_path):
    folder = case()
    monkeypatch.setattr(watch, "PROJECT", tmp_path)
    monkeypatch.setattr(watch, "HOME", tmp_path / "documents")
    monkeypatch.setattr(view, "summary", lambda *a, **kw: dict(
        status="OPEN", stop_new_work=False, supplement_deadline_at=(AT + timedelta(minutes=10)).isoformat()))
    def details():
        return view.focus(folder, CODE, **DETAIL)["local"]["summary"]

    owner = digest(read(folder / "run.json")["owner_user_id"])
    assert "review" in details()
    receipt = watch.HOME / owner / "daily" / (str(CUTOFF.date()) + ".json")
    data = dict(owner_hash=owner, fund_code=CODE, cutoff=CUTOFF.isoformat(),
                as_of=(CUTOFF - timedelta(minutes=45)).isoformat(), new=4, revised=1, verified=0,
                pending=5, gaps=1, impacts=["FUND_REPORT"], items=[], sources={}, portfolio={})
    versioned_save(receipt, data)
    assert details()["new"] == 4
    for changes in ({"owner_hash": "other"}, {"fund_code": "002112"}, {"cutoff": AT.isoformat()},
                    {"as_of": AT.isoformat()}, {"as_of": (CUTOFF - timedelta(days=2)).isoformat()}):
        versioned_save(receipt, dict(data, **changes))
        assert "review" in details()
    versioned_save(receipt, data)
    versioned_save(folder / "run.json", dict(read(folder / "run.json"), sandbox_008888="FRESH_V1"))
    assert "review" in details()


@pytest.fixture
def active(case, monkeypatch):
    folder = case()
    guard = dict(status="OPEN", stop_new_work=False, supplement_deadline_at=(AT + timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(view, "summary", lambda *a, **kw: guard)
    monkeypatch.setattr(local, "daily", lambda *a: {"formal": False, "signals": {"market": [1]}, "version": "base"})
    changes = dict(as_of=(CUTOFF - timedelta(minutes=45)).isoformat(), new=2, revised=1, verified=1,
                   pending=2, gaps=3, version="a" * 64, impacts=["ORDER", "FUND_REPORT"])
    calls = []

    def observe(directory, cutoff, *, expand=False):
        assert directory == folder and cutoff == CUTOFF
        calls.append(expand)
        return changes

    monkeypatch.setattr(watch, "daily_view", observe)
    return folder, guard, changes, calls


def test_overview_binds_versions_without_promoting_or_copying_records(active):
    directory, _, data, calls = active
    before = {p: p.stat().st_mtime_ns for p in directory.rglob("*")}
    data.update(items=[{"title": "原始目录"}], sources={"NDRC": "PARTIAL"})
    full = view.focus(directory, CODE)
    overview = full["local"]["documents"]
    assert not overview["evidence_eligible"] and not full["local"]["formal"]
    assert overview["query"] == "--section local --field documents" and overview["revised"] == 1
    assert "items" not in overview and "sources" not in overview and "version" not in overview
    assert view.focus(directory, CODE, if_version=full["version"])["unchanged"]
    data["version"] = "b" * 64
    changed = view.focus(directory, CODE, if_version=full["version"])
    assert changed["version"] != full["version"] and changed["local"]["version"] != full["local"]["version"]
    assert changed["local"]["signals"] == full["local"]["signals"]
    assert calls == [False] * 3 and before == {p: p.stat().st_mtime_ns for p in directory.rglob("*")}


def test_drilldown_uses_existing_snapshot_and_excludes_private_fields(active, monkeypatch, capsys):
    directory, guard, data, calls = active
    guard.update(supplement_closed=True, supplement_allowed=False)
    monkeypatch.setattr(local, "daily", lambda *a: pytest.fail("不应展开其他资料"))
    data.update(items=[dict(entity="008888", title="基金季报更正", status="REVIEW", url="private",
                            reason="token=private", owner="private")],
                sources={"GOV": "PARTIAL"}, portfolio={"period": "2026-09-30", "changed": False})
    assert main(["--run-dir", str(directory), "--fund-code", CODE, "--section", "local", "--field", "documents"]) == 0
    raw = capsys.readouterr().out.strip()
    doc = json.loads(raw)
    assert "private" not in raw and calls == [True] and doc["before_new_work"] == "EXISTING_ONLY"
    assert doc["local"]["part"] == "documents" and doc["local"]["formal"] is False
    detail = doc["local"]["summary"]
    assert detail["sources"] == data["sources"] and detail["portfolio"] == data["portfolio"]
    assert detail["items"][0]["title"] == "基金季报更正" and detail["evidence_eligible"] is False


def test_stop_unbound_or_unrelated_never_reads_documents(active, monkeypatch):
    directory, guard, _, calls = active
    with pytest.raises(ValueError, match="FOCUS_QUERY"):
        view.focus(directory, "002112", **DETAIL)
    guard.update(status="PAUSED_TOKEN_RESERVE")
    assert "local" not in view.focus(directory, CODE, **DETAIL)
    guard.update(status="OPEN")
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    assert "local" not in view.focus(directory, CODE)
    assert calls == []
    monkeypatch.setenv("CODEX_THREAD_ID", "scheduled")
    responses = iter([guard, dict(guard, stop_new_work=True)])
    monkeypatch.setattr(view, "summary", lambda *a, **kw: next(responses))
    assert "local" not in view.focus(directory, CODE, **DETAIL)
    assert calls == [True]


@pytest.mark.parametrize("stamp", [AT.isoformat(), datetime(2026, 12, 21).isoformat(), "bad"])
def test_invalid_snapshot_does_not_replace_other_readbacks(active, stamp):
    directory, _, data, _ = active
    data.update(as_of=stamp)
    overview = view.focus(directory, CODE)["local"]
    assert overview["signals"]["market"] == [1] and "new" not in overview.get("documents", {})
    assert "review" in view.focus(directory, CODE, **DETAIL)["local"]["summary"]


def test_oversized_details_preserve_guard_and_change_counts(active):
    directory, guard, data, _ = active
    data["items"] = [{"entity": "688498.SH", "kind": "ORDER", "status": "REVIEW", "reason": "原件待核" * 35,
                      "title": "订单进度" * 9} for _ in range(6)]
    doc = view.focus(directory, CODE, **DETAIL)
    assert len(view.encode(doc).encode()) <= 4096 and doc["guard"] == guard and doc["ticket"] == "BOUND"
    part = doc["local"]["summary"]
    assert part["truncated"] and part["pending"] == 2 and not part["evidence_eligible"]
    assert 0 < len(part["items"]) < len(data["items"]) == 6
    data["impacts"] = ["订单" * 1000]
    header = view.focus(directory, CODE)
    assert len(view.encode(header).encode()) <= 4096 and header["guard"] == guard
    assert header["local"]["documents"]["pending"] == 2 and header["local"]["signals"]["market"] == [1]
