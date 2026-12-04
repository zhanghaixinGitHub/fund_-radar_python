"""已核实境内实际投向的多周期衔接，不借旧名称过滤放宽境外准入。"""

from contextlib import nullcontext
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import comprehensive_multi_prediction as service
from app.services.direction_1d_protocol import digest
from app.services.prediction_contract import PredictionFailure


@pytest.mark.parametrize("code", ["014978", "017437", "018853"])
def test_verified_thanksgiving_restores_twentieth_valuation_day(code):
    import json

    from app.services.fund_daily_profiles import profiles

    proof = profiles()[code]["verified_valuation_dates"]
    sessions = tuple(date.fromisoformat(day) for day in proof["counted_sessions"])
    contract = {"kind": "PROSPECTUS", "codes": [code], "body": proof["valuation_day_clause"], "body_hash": "own"}
    exchange = {
        "kind": "EXCHANGE_CALENDAR",
        "url": "https://www.nyse.com/markets/hours-calendars",
        "body_hash": "us",
        "body": json.dumps({"year": 2026, "closed_dates": ["2026-11-26"], "early_close_dates": ["2026-11-27"]}),
    }
    packet = {
        "fund_code": code,
        "calendar_evidence": {
            "policy": "QDII_CNY_VERIFIED_SESSION_V1", "prospectus_ref": "own", "calendar_refs": {"US": "nyse"},
        },
        "window": {"target_nav_date": "2026-11-19"},
        "companies": [],
        "market": {"US_REFERENCE": {"valuation_market": "US"}},
    }
    docs = {"own": contract, "nyse": exchange}
    resolved, _, _ = service._matched_future_sessions(packet, docs, sessions, sessions[-1], "cn")
    assert len(resolved) == 20 and resolved[-1] == date(2026, 12, 16)

    contract["body"] = "本基金的估值日为本基金相关的证券交易场所的交易日。"
    resolved, end, _ = service._matched_future_sessions(packet, docs, sessions, sessions[-1], "cn")
    assert end == date(2026, 11, 25)
    assert len(resolved) == 5


@pytest.mark.parametrize("code, end_day", [("014978", 24), ("017437", 24), ("018853", 23)])
def test_christmas_early_close_uses_verified_share_calendar(code, end_day):
    import json

    from app.services.fund_daily_profiles import profiles
    from app.services.prediction_window_v2 import POLICY
    from app.services.trading_calendar import load_live_calendars

    proof = profiles()[code]["verified_valuation_dates"]
    sessions = tuple(day for calendar in load_live_calendars() for day in calendar.sessions)
    own = {"kind": "PROSPECTUS", "codes": [code], "body": proof["valuation_day_clause"], "body_hash": "own"}
    exchange = {
        "kind": "EXCHANGE_CALENDAR",
        "url": "https://www.nyse.com/trade/hours-calendars",
        "body_hash": "nyse",
        "body": json.dumps({
            "year": 2026,
            "closed_dates": [
                "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
                "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
            ],
            "early_close_dates": ["2026-11-27", "2026-12-24"],
            "source_text": "Core Trading Session closes at 4:00 p.m.",
        }),
    }
    data = {
        "fund_code": code,
        "calendar_evidence": {
            "policy": "QDII_CNY_VERIFIED_SESSION_V1", "prospectus_ref": "own", "calendar_refs": {"US": "nyse"},
        },
        "window": {
            "generation_policy": POLICY, "base_nav_date": "2026-11-26", "target_nav_date": "2026-11-27",
        },
        "companies": [],
        "market": {"US_REFERENCE": {"valuation_market": "US"}},
    }
    resolved, end, _ = service._matched_future_sessions(
        data, {"own": own, "nyse": exchange}, sessions, date(2026, 12, 31), "cn"
    )
    assert end == date(2026, 12, end_day)
    assert len([day for day in resolved if day >= date(2026, 11, 27)]) == end_day - 4


@pytest.mark.parametrize("data", [{}, {"calendar_evidence": None}, {"calendar_evidence": {}}])
def test_existing_fund_without_supplementary_calendar_keeps_original_path(data, monkeypatch):
    from app.services import prediction_features

    observed = []
    existing_calendar = object()

    def read(code, cutoff):
        observed.append((code, cutoff))
        return {"calendar": existing_calendar}

    monkeypatch.setattr(prediction_features, "read_fund_data", read)
    now = datetime.fromisoformat("2026-10-17T21:00:00+08:00")
    assert service.review_calendar(data, "013330", now) is existing_calendar
    assert observed == [("013330", now)]


def test_verified_domestic_packet_uses_own_calendar_and_rechecks_each_gate(monkeypatch):
    from app.services import comprehensive_calendar, prediction_features, trading_calendar

    definition = SimpleNamespace(coverage_start=date(2026, 1, 1), coverage_end=date(2026, 12, 31))
    past = SimpleNamespace(sessions=(date(2026, 10, 14),), definition=definition, content_hash="past")
    current = SimpleNamespace(sessions=(date(2026, 10, 15),), definition=definition, content_hash="current")
    monkeypatch.setattr(trading_calendar, "load_calendar", lambda: past)
    monkeypatch.setattr(trading_calendar, "load_current_calendar", lambda: current)
    monkeypatch.setattr(service, "get_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(None)))
    monkeypatch.setattr(service.repo, "profiles", lambda *args: [{"fund_code": "008603"}])
    seen = []

    def verify(profile, material, documents, window):
        seen.append((profile, material, documents, window))
        return material.get("originals_verified", False)

    monkeypatch.setattr(comprehensive_calendar, "verified_domestic_window", verify)
    monkeypatch.setattr(prediction_features, "read_fund_data", lambda *args: pytest.fail("不得回到旧名称过滤"))
    packet = {
        "fund_code": "008603",
        "calendar_evidence": {"policy": "CN_NAV_DISCLOSED_DOMESTIC_ASSETS_V1"},
        "time_context": {"baseline_complete": True},
        "window": {"calendar_version": digest(["past", "current"])},
        "documents": [{"id": "own-report", "body": "原文"}],
        "originals_verified": True,
    }
    at = datetime.fromisoformat("2026-10-14T18:00:00+08:00")
    result = service.review_calendar(packet, "008603", at)
    assert result.calendar_id == "CN_NAV_DISCLOSED_DOMESTIC_ASSETS_V1"
    assert result.required_base(at) == date(2026, 10, 14)
    assert seen[0][2] == {"own-report": packet["documents"][0]}
    packet["originals_verified"] = False
    with pytest.raises(PredictionFailure, match="仍待核验"):
        service.review_calendar(packet, "008603", at)
    packet["originals_verified"] = True
    packet["time_context"]["baseline_complete"] = False
    with pytest.raises(PredictionFailure, match="仍待核验"):
        service.review_calendar(packet, "008603", at)
    packet["time_context"]["baseline_complete"] = True
    packet["window"]["calendar_version"] = "changed"
    with pytest.raises(PredictionFailure, match="仍待核验"):
        service.review_calendar(packet, "008603", at)


@pytest.mark.parametrize(
    "market,closed,expected",
    [
        ("HK", ["2026-12-24"], date(2026, 12, 23)),
        ("JP", ["2026-11-03"], date(2026, 11, 2)),
    ],
)
@pytest.mark.parametrize("separator", ["", "/期货", "、期货"])
@pytest.mark.parametrize("common", ["", "共同"])
def test_foreign_calendar_extension_stops_before_first_actual_difference(market, closed, expected, separator, common):
    """即使主窗口核验通过，也不能越过中外假期差异或半日市推断未来估值。"""
    import json

    from app.services.fund_valuation_sessions import hk_closed_dates

    days = tuple(
        date(2026, 10, 1) + timedelta(days=i)
        for i in range(92)
        if (date(2026, 10, 1) + timedelta(days=i)).weekday() < 5
    )
    own = {
        "kind": "PROSPECTUS",
        "codes": ["019449"],
        "body_hash": "own",
        "body": "本基金的估值日为本基金相关的证券" + separator + "交易场所的" + common + "交易日以及规定的非交易日。",
    }
    if market == "HK":
        body = "Holiday Schedule for Year 2026\nSaturdays, Sundays\n" + "\n".join(
            [*(f"{d} January 2026" for d in range(1, 16)), "24 December 2026"]
        )
        foreign = {
            "kind": "EXCHANGE_CALENDAR",
            "body_hash": "hk",
            "body": body,
            "url": "https://www.hkex.com.hk/cal.pdf",
        }
        assert date(2026, 12, 24) in hk_closed_dates(foreign, 2026)
    else:
        foreign = {
            "kind": "EXCHANGE_CALENDAR",
            "body_hash": "jp",
            "url": "https://www.jpx.co.jp/cal",
            "body": json.dumps({"year": 2026, "closed_dates": closed}),
        }
    e = {
        "policy": "CN_NAV_HK_CONNECT_WINDOW_V1" if market == "HK" else "QDII_CNY_VERIFIED_SESSION_V1",
        "prospectus_ref": "own",
        "calendar_ref": "foreign",
        "calendar_refs": {market: "foreign"},
    }
    data = {
        "fund_code": "019449",
        "calendar_evidence": e,
        "window": {"target_nav_date": "2026-10-20"},
        "companies": [{"code": "00179.HK" if market == "HK" else "8035.JP", "quote": {"valuation_market": market}}],
        "market": {},
    }
    actual, end, source = service._matched_future_sessions(
        data, {"own": own, "foreign": foreign}, days, date(2026, 12, 31), "cn"
    )
    assert end == expected and max(actual) <= expected and source == digest(["cn", "own", foreign["body_hash"]])
    own["codes"] = ["000001"]
    with pytest.raises(PredictionFailure, match="条款"):
        service._matched_future_sessions(data, {"own": own, "foreign": foreign}, days, date(2026, 12, 31), "cn")


@pytest.mark.parametrize("registered_code", ["011066", "010710"])
@pytest.mark.parametrize("problem", [None, "different_fund", "changed_source", "changed_contract", "target_is_half_day"])
def test_verified_hk_half_day_only_extends_matching_fund_calendar(registered_code, problem, monkeypatch):
    from app.services import fund_daily_profiles
    from app.services.prediction_window_v2 import POLICY
    from app.services.trading_calendar import load_live_calendars

    code = "019449" if problem == "different_fund" else registered_code
    proof = fund_daily_profiles.profiles()[registered_code]["verified_hk_half_day"]
    body = "Holiday Schedule for Year 2026\nSaturdays, Sundays\n" + "\n".join(
        [*(f"{d} January 2026" for d in range(1, 16)), "25 December 2026", "24 December 2026"]
    )
    proof = {**proof, "cash_body_hash": digest(body)}
    monkeypatch.setattr(fund_daily_profiles, "profiles", lambda: {registered_code: {"verified_hk_half_day": proof}})
    own = {
        "kind": "PROSPECTUS",
        "codes": [code],
        "body_hash": "own",
        "body": proof["valuation_day_clause"] + "。" + (
            "" if problem == "changed_contract" else proof["closing_price_clause"]
        ),
    }
    exchange = {
        "kind": "EXCHANGE_CALENDAR",
        "url": proof["cash_url"],
        "body_hash": digest(body),
        "body": body + ("\n附注" if problem == "changed_source" else ""),
    }
    material = {
        "fund_code": code,
        "calendar_evidence": {
            "policy": "CN_NAV_HK_CONNECT_WINDOW_V1", "prospectus_ref": "own", "calendar_ref": "hk",
        },
        "window": {
            "generation_policy": POLICY,
            "base_nav_date": "2026-12-23" if problem == "target_is_half_day" else "2026-11-26",
            "target_nav_date": "2026-12-24" if problem == "target_is_half_day" else "2026-11-27",
        },
        "companies": [{"code": "00941.HK"}],
    }
    sessions = tuple(day for cal in load_live_calendars() for day in cal.sessions)
    result, end, _ = service._matched_future_sessions(
        material, {"own": own, "hk": exchange}, sessions, date(2026, 12, 31), "cn"
    )
    interval = [day for day in result if day >= date(2026, 11, 27)]
    assert end == date(2026, 12, 23 if problem else 24)
    assert len(interval) == (19 if problem else 20)


@pytest.mark.parametrize("problem", [None, "different_fund", "changed_contract", "changed_calendar", "cn_closed"])
def test_verified_hk_full_closure_retains_only_the_registered_fund_valuation_day(problem, monkeypatch):
    from app.services import fund_daily_profiles
    from app.services.prediction_window_v2 import POLICY
    from app.services.trading_calendar import load_live_calendars

    code = "010710" if problem == "different_fund" else "011066"
    profile = fund_daily_profiles.profiles()["011066"]
    half_day = profile["verified_hk_half_day"]
    closed_day = profile["verified_hk_closed_valuation_day"]
    contract = "。".join([
        half_day["valuation_day_clause"], half_day["closing_price_clause"], *closed_day["prospectus_clauses"],
    ])
    holidays = "Holiday Schedule for Year 2026\nSaturdays, Sundays\n" + "\n".join(
        [*(f"{d} January 2026" for d in range(1, 16)), "24 December 2026", "25 December 2026", "31 December 2026"]
    )
    profiles = {
        "011066": {
            "verified_hk_half_day": {**half_day, "cash_body_hash": digest(holidays)},
            "verified_hk_closed_valuation_day": {
                **closed_day, "prospectus_body_hash": digest(contract), "cash_body_hash": digest(holidays),
            },
        },
        "010710": {"verified_hk_half_day": {**half_day, "cash_body_hash": digest(holidays)}},
    }
    monkeypatch.setattr(fund_daily_profiles, "profiles", lambda: profiles)
    if problem == "changed_contract":
        contract = contract.replace(closed_day["prospectus_clauses"][1], "")
    if problem == "changed_calendar":
        holidays += "\n附注"
    documents = {
        "own": {"kind": "PROSPECTUS", "codes": [code], "body": contract, "body_hash": digest(contract)},
        "hk": {"kind": "EXCHANGE_CALENDAR", "url": closed_day["cash_url"], "body": holidays,
               "body_hash": digest(holidays)},
    }
    data = {
        "fund_code": code,
        "calendar_evidence": {"policy": "CN_NAV_HK_CONNECT_WINDOW_V1", "prospectus_ref": "own", "calendar_ref": "hk"},
        "window": {"generation_policy": POLICY, "base_nav_date": "2026-11-27", "target_nav_date": "2026-11-30"},
        "companies": [{"code": "00941.HK"}],
    }
    christmas = date(2026, 12, 25)
    sessions = tuple(
        day for cal in load_live_calendars() for day in cal.sessions if problem != "cn_closed" or day != christmas
    )
    result, end, _ = service._matched_future_sessions(data, documents, sessions, date(2026, 12, 31), "cn")
    assert (christmas in result) is (problem is None)
    assert date(2026, 12, 31) not in result
    if problem is None:
        assert end == date(2026, 12, 30)
        assert len([day for day in result if date(2026, 11, 30) <= day <= christmas]) == 20


@pytest.mark.parametrize(
    "problem",
    [
        None,
        "wrong_fund",
        "no_contract",
        "missing_quote",
        "altered_quote",
        "stale_market",
        "wrong_currency",
        "old_calendar",
    ],
)
def test_gold_multi_rechecks_own_daily_valuation_contract_and_target_quote(problem, monkeypatch):
    """真实黄金政策可以衔接，缺本基金条款或当前目标行情时仍拒绝。"""
    from app.services import prediction_features, trading_calendar
    from app.services.prediction_contract import target_dates

    working = "工作日：指上海证券交易所、深圳证券交易所的正常交易日"
    daily = "基金管理人应每个工作日对基金资产估值。但根据基金合同的规定暂停估值时除外。"
    own = {
        "id": "own",
        "kind": "ANNOUNCEMENT",
        "codes": ["021740"],
        "title": "前海开源黄金ETF联接基金基金合同",
        "url": "https://fund.eastmoney.com/gonggao/021740,original.html",
        "body": working + "\n" + daily,
    }
    definition = SimpleNamespace(coverage_start=date(2026, 1, 1), coverage_end=date(2026, 12, 31))
    past = SimpleNamespace(sessions=(date(2026, 11, 11),), definition=definition, content_hash="past")
    future = tuple(
        date(2026, 11, 12) + timedelta(days=i)
        for i in range(50)
        if (date(2026, 11, 12) + timedelta(days=i)).weekday() < 5
    )
    current = SimpleNamespace(sessions=future, definition=definition, content_hash="current")
    monkeypatch.setattr(trading_calendar, "load_calendar", lambda: past)
    monkeypatch.setattr(trading_calendar, "load_current_calendar", lambda: current)
    monkeypatch.setattr(service, "get_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(None)))
    monkeypatch.setattr(
        service.repo,
        "profiles",
        lambda *args: [{"fund_code": "021740", "fund_type": "OTHER", "fund_name": "前海开源黄金ETF联接C"}],
    )
    monkeypatch.setattr(prediction_features, "read_fund_data", lambda *args: pytest.fail("不回到旧黄金类型拒绝分支"))
    packet = {
        "fund_code": "021740",
        "exposure_chain": ["021740", "159812"],
        "calendar_evidence": {
            "policy": "CN_GOLD_ETF_NAV_WINDOW_V1",
            "base_date": "2026-11-11",
            "target_date": "2026-11-12",
            "report_ref": "report",
            "quote_currency": "CNY",
            "valuation_contract_ref": "own",
            "valuation_day_quotes": {"working_day": working, "daily_valuation": daily},
        },
        "documents": [own, {"id": "report", "kind": "REPORT", "codes": ["021740"], "body": "目标基金代码159812"}],
        "time_context": {"baseline_complete": True},
        "window": {
            "calendar_version": digest(["past", "current"]),
            "base_nav_date": "2026-11-11",
            "target_nav_date": "2026-11-12",
        },
        "market": {"159812.SZ": {"date": "2026-11-11", "change_pct": -1}},
    }
    if problem == "wrong_fund":
        own["codes"] = ["000001"]
    elif problem == "no_contract":
        del packet["calendar_evidence"]["valuation_contract_ref"]
    elif problem == "missing_quote":
        del packet["calendar_evidence"]["valuation_day_quotes"]["daily_valuation"]
    elif problem == "altered_quote":
        packet["calendar_evidence"]["valuation_day_quotes"]["working_day"] += "不在原文的内容"
    elif problem == "stale_market":
        packet["market"]["159812.SZ"]["date"] = "2026-11-10"
    elif problem == "wrong_currency":
        packet["calendar_evidence"]["quote_currency"] = "USD"
    elif problem == "old_calendar":
        packet["window"]["calendar_version"] = "old"
    at = datetime.fromisoformat("2026-11-12T01:00:00+08:00")
    if problem:
        with pytest.raises(PredictionFailure, match="仍待核验"):
            service.review_calendar(packet, "021740", at)
    else:
        cal = service.review_calendar(packet, "021740", at)
        assert target_dates(cal, at, "T5_V1")["endDate"] == "2026-11-18"
        assert target_dates(cal, at, "T20_V1")["endDate"] == "2026-12-09"
        assert target_dates(cal, at, "M6_V1")["endDateStatus"] == "PENDING_OFFICIAL_CALENDAR"
