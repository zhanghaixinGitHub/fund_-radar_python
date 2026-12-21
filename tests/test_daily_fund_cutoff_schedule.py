"""只用隔离目录、模拟持仓和公开响应，核对三只基金各自的开工截点。"""

import json
from datetime import datetime
from hashlib import sha256

import httpx
import pytest
from app.integrations import fund_pilot_markets as markets
from app.services import fund_daily_profiles as profiles
from app.services import fund_pilot_analysis as analysis
from app.services import fund_pilot_collection as collector
from app.services.fund_daily_discovery import collect, review_hints
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import daily_information_cutoff, scheduled_information_cutoff
from app.services.prediction_window_v2 import POLICY

AT = datetime.fromisoformat("2026-12-17T07:05:00+08:00")
CUTOFF = AT.replace(minute=0)
CODE = "017437"


def _state(code):
    window = {
        "generation_policy": POLICY, "calendar_version": "mock",
        "window_open_at": "2026-12-16T16:00:00+00:00", "base_nav_date": "2026-12-16",
        "target_nav_date": "2026-12-17", "deadline_at": "2026-12-18T00:00:00+08:00",
    }
    return {
        "owner_user_id": "isolated", "scope": [code], "scope_selection": select_single_holding(code, [code]),
        "supplement_run_id": "test-" + code, "status": "READY_FOR_DISPATCH", "funds": {},
        "checked_at": AT.isoformat(), "window": window,
    }


def _portfolio(*_):
    return {"reports": {CODE: {"id": "report"}},
            "watch": [{"security": "ABC.US", "symbol": "ABC", "name": "测试", "quote_id": "105.ABC"}]}


def test_preserves_original_batch_day_captures_and_reruns():
    window = _state(CODE)["window"]
    assert scheduled_information_cutoff(window, CODE) == CUTOFF
    assert daily_information_cutoff(window, AT.replace(day=18), CODE) == CUTOFF
    early = AT.replace(hour=6, minute=58)
    assert daily_information_cutoff(window, early, CODE) == early
    old = {**window, "window_open_at": "2026-12-16T00:00:00+08:00"}
    assert daily_information_cutoff(old, AT, CODE) == AT.replace(day=16, hour=0, minute=30)
    with pytest.raises(ValueError, match="TIMEZONE"):
        daily_information_cutoff(window, AT.replace(tzinfo=None), CODE)


@pytest.mark.parametrize(("stamp", "expected"), [
    ("2026-12-16T00:30:00+08:00", "2026-12-14"),
    ("2026-12-17T00:30:00+08:00", "2026-12-15"),
    ("2026-12-17T07:00:00+08:00", "2026-12-16"),
    ("2026-12-25T02:00:00+08:00", "2026-12-24"),
    ("2026-12-28T07:00:00+08:00", "2026-12-24"),
    ("2027-07-14T07:00:00+08:00", "2027-07-13"),
    ("2029-01-04T07:00:00+08:00", None),
])
def test_us_market_uses_latest_completed_session(stamp, expected):
    session = markets.completed_us_day(datetime.fromisoformat(stamp))
    assert (session.isoformat() if session else None) == expected


@pytest.mark.parametrize("code", ["002112", "008888", CODE])
def test_checklist_and_retries_keep_fund_cutoff(tmp_path, monkeypatch, code):
    monkeypatch.setattr(profiles, "now", lambda: AT)
    monkeypatch.setattr("app.services.fund_daily_checklist_dates.calendar", lambda: ([], "mock"))
    monkeypatch.setattr(analysis, "exposure", _portfolio)
    directory = tmp_path / "run"
    directory.mkdir()
    state = _state(code)
    rows = [{"fund_code": code, "fund_name": code}]
    records = profiles.save_profiles(directory, rows, window=state["window"])
    expected = CUTOFF if code == CODE else AT.replace(hour=0, minute=30)
    tasks = {r["field"]: r for r in profiles.save_pending(directory, state, records=records)}
    assert {"advice_ledger", "advice_conditions", "prediction_exposure"} <= tasks.keys()
    for key in ("MATERIALS", "NOTICES", "VALUATION_CALENDAR"):
        assert tasks[key]["information_cutoff"] == expected.isoformat()
    if code == "008888":
        assert tasks["TARGET:159995"]["information_cutoff"] == expected.isoformat()
    text = (tmp_path / "fund-supplements" / f"{code}.md").read_text(encoding="utf-8")
    assert f"北京时间 {expected:%H:%M} 前" in text
    from app.services.fund_daily_topics import OPTIONAL, TOPICS

    for key, (label, _, _) in TOPICS[code].items():
        assert label in text
        assert tasks["analysis_" + key]["information_cutoff"] == expected.isoformat()
    assert (OPTIONAL in tasks) == (code == CODE)
    if code == CODE:
        assert "prediction_overseas_alignment" in tasks
        assert "00:30" not in text and "事后核对" in text
        for key in ("FX", "CLOSE:NDX.US", "CLOSE:QQQ.US", "CLOSE:ABC.US"):
            assert tasks[key]["information_cutoff"] == expected.isoformat()
            assert tasks[key]["required_date"] is None
        monkeypatch.setattr(analysis, "exposure", lambda *_: pytest.fail("同轮不得重选观察名单"))
        repeated = profiles.save_profiles(directory, rows, window=state["window"])
        reloaded = profiles.read_checklist_profile(directory, code)
        assert reloaded["market_references"] == repeated[code]["market_references"]
        assert "ABC.US" in repeated[code]["market_references"]


def test_discovery_freezes_market_responses_but_never_invents_publication_times(tmp_path, monkeypatch):
    state = _state(CODE)
    directory = tmp_path / "run"
    directory.mkdir()
    versioned_save(directory / "run.json", state)
    monkeypatch.setattr(analysis, "exposure", _portfolio)
    profiles.save_profiles(directory, [{"fund_code": CODE, "fund_name": CODE}], window=state["window"])
    monkeypatch.setattr(collector, "exposure", lambda *_: pytest.fail("应沿用同轮已冻结的观察名单"))
    monkeypatch.setattr(collector, "check_nav", lambda *_: {})
    monkeypatch.setattr(collector, "sleep", lambda *_: None)
    received = {}

    def get(request):
        url = str(request.url)
        if url == markets.FX:
            doc = {"head": {"rep_code": 200}, "data": {"searchlist": ["USD/CNY"]},
                   "records": [{"date": "2026-12-16", "values": [7.1]}, {"date": "2026-12-17", "values": [7.2]}]}
        elif url.startswith(markets.PRICE):
            symbol = url.removeprefix(markets.PRICE).split(",")[0]
            assert ",2026-12-16,26," in url
            doc = {"code": 0, "data": {symbol: {"day": [["2026-12-16", 1, 2, 3, 1, 10],
                                                        ["2026-12-17", 1, 4, 5, 1, 20]]}}}
        elif url.startswith(markets.REAL):
            received[url] = (b"<feed><entry><id>daily_treasury_real_yield_curve</id>"
                             b"<updated>2026-12-16T21:00:00Z</updated><NEW_DATE>2026-12-16</NEW_DATE>"
                             b"<TC_10YEAR>1.2</TC_10YEAR></entry></feed>")
            return httpx.Response(200, content=received[url])
        else:
            return httpx.Response(403)
        received[url] = json.dumps(doc).encode()
        return httpx.Response(200, content=received[url])

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        result = collect(directory, state, client=client, clock=lambda: AT, check_budget=lambda *_: None)
        assert collect(directory, state, client=client, clock=lambda: AT, check_budget=lambda *_: None) == result
    assert result["cutoff"] == CUTOFF.isoformat() and result["evidence_eligible"] is False
    for key in ("fx", "price_us.NDX", "price_usQQQ.OQ", "price_usABC.OQ", "real_yield"):
        sample = result["details"]["samples"][key]
        path = directory / sample["raw_path"]
        assert path.parent == directory / "worker-evidence" / CODE / "observations"
        assert path.read_bytes() == received[sample["url"]]
        assert sha256(path.read_bytes()).hexdigest() == sample["response_sha256"]
        assert sample["observed_at"] == AT.isoformat()
        assert [r["trade_date"] for r in sample["rows"]] == ["2026-12-16"]
        assert "published_at" not in sample["rows"][0] and sample["rows"][0]["timing"] == "SESSION_REVIEW"
    from app.services.fund_daily_supplements import DailySupplements

    hints = review_hints(directory, CODE, result["identity"])
    service = DailySupplements(directory, state, {})
    for key in ("FX", "CLOSE:NDX.US", "CLOSE:QQQ.US", "CLOSE:ABC.US"):
        task = {"fund_code": CODE, "field": key, "information_cutoff": result["cutoff"], "required_date": None}
        hint = service.acquire(task, {}, {}, {}, {}, {})
        assert hint == hints[key] and hint["status"] == "REVIEW_REQUIRED"
        assert all(hint[k] for k in ("attempted_at", "attempted_source", "summary", "next_source",
                                     "evidence_ref", "evidence_sha256", "observations"))
        assert hint["observations"]["raw_sha256"] == hint["evidence_sha256"]
    (directory / result["details"]["samples"]["fx"]["raw_path"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="PILOT_MARKET_RESPONSE_READBACK"):
        review_hints(directory, CODE, result["identity"])


@pytest.mark.parametrize("partial", [False, True])
def test_017437_actual_freeze_and_calendar_gap_share_cutoff(tmp_path, monkeypatch, partial):
    from app.commands import fund_prediction_v2_sources as command
    from app.services.prediction_daily_guidance import review_guidance

    window = _state(CODE)["window"]
    material = {"fund_code": CODE, "documents": [], "facts": {}}
    path, request = tmp_path / "pack.json", tmp_path / "request.json"
    versioned_save(path, material)
    handoff = {"materials_path": str(path), "materials_hash": command.digest(material)}
    inventory = {"owner_hash": "owner", "scope": [CODE], "profiles": [{"fund_code": CODE, "fund_name": "测试QDII"}]}
    versioned_save(request, {
        "format": "FUND_PREDICTION_V2_DAILY_ANALYSIS_REQUEST", "owner_hash": inventory["owner_hash"],
        "policy_hash": command.digest(command.policy_v2()), "fund_code": CODE, "window": window,
        "materials_input_hash": command.materials_input_identity(material), "review_guidance": review_guidance(),
        **handoff,
    })

    def missing(*args, **kwargs):
        raise ValueError("COMPREHENSIVE_CALENDAR_POLICY_REQUIRED")

    def prepare(*args, **kwargs):
        return {**handoff, **material, "window": window, "as_of": AT.isoformat(), "time_context": {}}

    monkeypatch.setattr(command, "local_path", lambda p: p)
    monkeypatch.setattr(command, "registered_materials", lambda *args, **kwargs: handoff)
    monkeypatch.setattr(command, "window", lambda _: window)
    monkeypatch.setattr(command, "prepare", missing if partial else prepare)
    monkeypatch.setattr(command, "review_calendar", missing)
    monkeypatch.setattr(command, "_partial_calendar_materials", prepare)
    output = tmp_path / "sources"
    result = command.freeze_sources(output, analysis_requests=[request], holdings_provider=lambda: inventory, clock=AT)
    assert result["frozen_count"] == 1
    if partial:
        assert read(output / "funds" / CODE / "partial-input.json")["information_cutoff"] == CUTOFF.isoformat()
    else:
        for horizon in ("T1", *command.HORIZONS):
            data = read(output / "funds" / CODE / horizon / "input.json")["input"]
            assert data.get("data", data)["information_cutoff"] == CUTOFF.isoformat()
