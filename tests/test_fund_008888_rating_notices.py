"""用隔离公告原件和当天查变回执走正式评分入口，不接触实际发布和账户。"""

from contextlib import nullcontext
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_disclosures as disclosures
from app.services import fund_008888_auto_receipts as receipts
from app.services import fund_daily_runtime as runtime
from app.services import fund_market_workflow as workflow
from app.services import fund_ready_notices as notices
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

from test_fund_008888_auto_disclosures import CODE, _save
from test_fund_008888_auto_disclosures import batch as batch

CUTOFF = datetime.fromisoformat("2026-12-22T00:30:00+08:00")
AT = datetime.fromisoformat("2026-12-22T00:34:00+08:00")


@pytest.fixture
def signed(batch, tmp_path, monkeypatch):
    """复用原件样本，在新目录按当天任务、查询、原文和核验时间签每一行。"""
    backend = object.__new__(runtime.LocalDailyBackend)
    directory = backend.directory = tmp_path / ".local-runs" / single_run_name(AT, CODE)
    monkeypatch.setattr(runtime, "PROJECT", tmp_path)
    monkeypatch.setattr(runtime, "workflow_root", lambda: batch.workflow)
    monkeypatch.setattr(runtime, "now", lambda: AT)
    monkeypatch.setattr(notices, "now", lambda: AT)
    state = batch.state
    state.update(window=disclosures.scope.planned_window(CUTOFF), checked_at=AT.isoformat(),
                 supplement_run_id="batch-22")
    backend.owner, backend.settings = state["owner_user_id"], None
    backend.preparation = SimpleNamespace(scope=scope_of(state))
    batch.news["candidate_events"] = []
    _save(batch.workflow / "news/funds/008888.json", batch.news)
    sample = batch.samples["notice_catalog_" + CODE]
    sample["observed_at"] = AT.isoformat()
    token = digest([sample["url"], [CUTOFF.isoformat(), ""], "pilot-v3"])[:32]
    saved = dict(sample, rows=[{k: v for k, v in r.items() if k != "timing"} for r in sample["rows"]])
    _save(directory.parent / "daily-directory-samples/2026-12-22/0030" / (token + ".json"), saved)
    batch.doc.update(identity=disclosures.identity(state), cutoff=CUTOFF.isoformat(), observed_at=AT.isoformat())
    batch.discovery = directory / "worker-evidence/008888/observations/discovery.json"
    _save(batch.discovery, batch.doc)
    profile = read(batch.folder / "fund-profiles.json")
    profile[CODE]["market_cutoff"] = CUTOFF.isoformat()
    _save(directory / "fund-profiles.json", profile)
    tasks = [dict(t, information_cutoff=CUTOFF.isoformat(), required_date=state["window"]["base_nav_date"])
             for t in batch.tasks if t["field"] in {"NOTICES", "MATERIALS"}]
    binding = receipts._binding(state, tasks)
    found = disclosures.collect(directory, state, tasks, guard=lambda: None)
    rows = list(receipts._rows(directory, "disclosures", binding, tasks, found, CUTOFF, AT, write=True).values())
    assert all(row["status"] == "REUSED_VERIFIED" for row in rows)
    group = dict(at=AT.isoformat(), hashes={row["field"]: digest(row) for row in rows},
                 verified=["MATERIALS", "NOTICES"])
    state[receipts.MARKER] = dict(version=receipts.VERSION, binding=binding, groups=dict(disclosures=group))
    _save(directory / "run.json", state)
    bound = dict(job_id=state["supplement_run_id"], window=state["window"])
    _save(directory / "supplement-catalog.json", dict(bound, tasks=tasks))
    _save(directory / "supplement-funds/008888.json", dict(bound, items=rows, day="2026-12-22", fund_code=CODE))
    batch.backend, batch.row = backend, next(row for row in rows if row["field"] == "NOTICES")
    return batch


@pytest.mark.parametrize("event", [False, True])
def test_rating_checks_current_response_and_still_blocks_unreviewed_events(signed, monkeypatch, event):
    """穿过正式评分的公告、持仓和事项筛选，截在更新器前核其入选名单。"""
    from app.services import fund_market_review

    news_path = signed.workflow / "news/funds/008888.json"
    if event:
        signed.news["candidate_events"].append(dict(fund_code=CODE, source_hash="a" * 64))
        _save(news_path, signed.news)
    original = news_path.read_bytes()
    assert signed.news["coverage"]["end"] == "2026-12-19"
    calls = []

    def update(_codes, **options):
        calls.append(options["new_rule_ready_codes"])
        return dict(rated=0, notRated=0, failures=[])

    monkeypatch.setattr(runtime, "assert_daily_budget", lambda *_: None)
    monkeypatch.setattr(fund_market_review, "review_root", lambda: signed.workflow / "reviews")
    monkeypatch.setattr("app.commands.fund_prediction_followthrough.owner_scope", lambda *_: [CODE])
    monkeypatch.setattr("app.services.fund_market_preparation.market_scope", lambda: [dict(fund_code=CODE)])
    monkeypatch.setattr("app.services.fund_rating_pipeline.current_inputs", lambda *_: {})
    monkeypatch.setattr("app.services.fund_rating_inputs.prepare", lambda *_: {})
    monkeypatch.setattr("app.services.fund_rating.update_ratings", update)
    monkeypatch.setattr("app.db.session.get_nav_preview_engine", lambda: None)
    monkeypatch.setattr("app.db.session.get_engine", lambda: None)
    monkeypatch.setattr("sqlalchemy.orm.Session", nullcontext)
    monkeypatch.setattr(workflow, "MarketFundPreparation", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(workflow, "now", lambda: AT)
    monkeypatch.setattr(signed.backend, "get", lambda _: dict(fundCode=CODE))
    result = signed.backend.ratings({}, signed.state)
    assert calls == [set() if event else {CODE}]
    assert result["review_required"] == ([CODE] if event else [])
    assert news_path.read_bytes() == original


@pytest.mark.parametrize("problem", ["directory", "account", "replay", "day", "marker", "query", "body", "unverified",
                                     "events", "changed_archive", "other_fund", "no_receipt"])
def test_archived_date_alone_never_qualifies(signed, monkeypatch, problem):
    backend, state, news, row = signed.backend, signed.state, signed.news, signed.row
    code = CODE
    if problem == "directory":
        backend.directory = signed.folder
    elif problem == "account":
        state["owner_user_id"] += 1
    elif problem == "replay":
        state["scheduled_market_refresh"] = dict(formal=False)
    elif problem == "day":
        monkeypatch.setattr(runtime, "now", lambda: AT.replace(day=23))
    elif problem == "marker":
        state.pop(receipts.MARKER)
    elif problem == "query":
        signed.doc["identity"]["job_id"] = "other"
        _save(signed.discovery, signed.doc)
    elif problem == "body":
        item = next(iter(news["items"].values()))
        (signed.workflow / "news" / item["source"]["file"]).write_bytes(b"changed")
    elif problem == "unverified":
        row["status"] = "REVIEW_REQUIRED"
    elif problem == "events":
        news.pop("candidate_events")
    elif problem == "changed_archive":
        _save(signed.workflow / "news/funds/008888.json", dict(news, candidate_events=[{"changed": True}]))
    elif problem == "other_fund":
        code = "002112"
    else:
        row = None
    assert not backend._rating_notice_current(code, news, row, state)
