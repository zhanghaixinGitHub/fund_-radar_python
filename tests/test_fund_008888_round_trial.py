"""跨年日期、单轮摘要和隔离结果读回。测试不碰当前定时票据。"""

from contextlib import nullcontext
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_round_trial as trial
from app.services import fund_008888_round_view as view
from app.services import prediction_window_v2 as public
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import read, save


def test_cross_year_partial_calendar(monkeypatch):
    from app.db import session
    from app.repositories import direction_1d as repo
    from app.services import prediction_contract, prediction_features

    base = date(2026, 12, 18)
    days = tuple(d for i in range(14) if (d := base + timedelta(days=i)).weekday() < 5)
    valuations = SimpleNamespace(sessions=days, coverage_start=days[0], coverage_end=days[-1])
    monkeypatch.setattr(session, "get_engine", lambda: SimpleNamespace(connect=nullcontext))
    monkeypatch.setattr(repo, "profiles", lambda *_: [{"status": "ACTIVE"}])
    monkeypatch.setattr(prediction_features, "public_calendar", lambda *_: valuations)

    def target(_, __, h, **kw):
        if h == "T5_V1":
            return {"endDate": "2026-12-25"}
        raise prediction_contract.PredictionFailure("MISSING", "TEST", "估值日待核")

    monkeypatch.setattr(prediction_contract, "target_dates", target)
    monkeypatch.setattr(public, "calendar", lambda: (days, "v"))
    monkeypatch.setattr(view, "calendar", public.calendar)
    window = public.window(trial.FIRST)
    raw = public.public_dates("008888", trial.FIRST, window)
    assert raw["targetNavDate"] == "2026-12-21" and raw["periods"][2]["endDate"] is None
    assert raw["periods"][3]["nominalEndDate"] == "2027-06-18"
    dates = view.targets(trial.FIRST, window)
    assert [v["target"] for v in dates.values()] == ["2026-12-21", "2026-12-25", "2027-01-15", "2027-06-18"]
    assert all("预计" in dates[k]["basis"] for k in ("T20_V1", "M6_V1"))
    with pytest.raises(ValueError, match="CALENDAR_VERSION"):
        view.targets(trial.FIRST, dict(window, calendar_version="other"))
    # 即使境内交易日历更长，也不得把它的估计日期当成本基金正式估值日。
    extra = days + tuple(date(2027, 1, i) for i in (4, 5, 6, 7, 8, 11, 12, 13, 14, 15, 18))
    monkeypatch.setattr(public, "calendar", lambda: (extra, "v"))
    monkeypatch.setattr(view, "calendar", public.calendar)
    later = view.targets(trial.FIRST, window)
    assert later["T20_V1"]["target"] == "2027-01-18" and "预计" in later["T20_V1"]["basis"]
    assert "tradingCalendarOnly" not in public.public_dates("008888", trial.FIRST, window)["periods"][2]


def test_missing_and_zero_not_confused():
    window = dict(status="CAPTURED", checked=22, daily=[[d, 6, 4, 0, 0, 8] for d in range(5)],
                  etf_daily_pct=[0] * 5, through=4, return_pct=0)
    signals = view.signals({"rolling": window})
    assert signals["market"][-1] == [4, 0, 6, 4, 0, 0] and signals["change_5d_pct"] == 0
    assert signals["pending"] == ["fundamentals"]
    assert "market" not in view.signals({"rolling": dict(window, checked=21)})
    assert "market" not in view.signals({"rolling": dict(window, status="REVIEW")})
    with pytest.raises(ValueError, match="SIGNALS_DATES"):
        view.signals({"rolling": window, "fundamentals": {"status": "CALCULATED", "close": 3}})


@pytest.mark.parametrize("name", ["../dir", "a\\b", "d:/user", ".", "a", " "])
def test_isolated_path(name):
    with pytest.raises(ValueError):
        trial.folder(name)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(trial, "HOME", tmp_path)
    monkeypatch.setattr(trial, "_snapshot", lambda: "original")
    monkeypatch.setattr(trial, "check_storage", lambda: None)
    model = dict(scope="ISOLATED_REPLAY", published=False, batch_key="v", account={"settlement": "待核"},
                 rating={"score": "42.0"})
    trial.save_once(trial.folder("trial") / "input.json", dict(trial="trial", model=model, model_hash=digest(model),
                    original="original", started_at=trial.now().isoformat(), rating=dict(score="42.0", read_back=True)))
    return dict(batch_key="v", periods=[dict(horizon=h, direction="UNRESOLVED", confidence="LOW",
                support="支撑条件", against="反证", reason="不足", gap="证据待核", flip="改判", persistence="持续性")
                for h in PERIODS], advice=dict(decision="AVOID", new_funds="REVIEW_ONLY", reason="数据不足",
                missing=["费用"], reassessment_conditions=["补齐费用"]))


def test_roundtrip_and_changed_receipt(isolated):
    result = trial.finish("trial", isolated)
    assert result["read_back"] and not result["accepted"] and result["conditional_periods"] == 0
    assert not result["published"] and not result["eligible_for_accuracy"] and result["orders"] == 0
    path = trial.folder("trial") / "input.json"
    record = read(path)
    record["model"]["rating"]["score"] = "100"
    save(path, record, replace=True, share_materials=False)
    with pytest.raises(ValueError, match="READBACK"):
        trial.verify("trial")


@pytest.mark.parametrize("problem", ["wrong", "missing", "payment", "period", "original", "order"])
def test_reject_invalid_review(isolated, problem, monkeypatch):
    if problem == "wrong":
        isolated["batch_key"] = "other"
    if problem == "missing":
        isolated["periods"].pop()
    if problem == "payment":
        isolated["advice"]["reason"] = "七个工作日到账"
    if problem == "period":
        isolated["periods"][0]["persistence"] = " "
    if problem == "original":
        monkeypatch.setattr(trial, "_snapshot", lambda: "changed")
    if problem == "order":
        isolated["advice"]["place_order"] = True
    with pytest.raises(ValueError):
        trial.finish("trial", isolated)
    assert not (trial.folder("trial") / "review.json").exists()
