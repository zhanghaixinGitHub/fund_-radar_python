"""五日明细只读，不能扩展单日首收和基准身份的范围。"""

from types import SimpleNamespace

import pytest
from app.services import fund_008888_supplement_market as market
from app.services.direction_1d_protocol import digest

DAYS = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
TARGET, A, B = market.series.ETFS


@pytest.fixture
def sample(tmp_path, monkeypatch):
    scope = SimpleNamespace(fund_code="008888", owner_hash="owner", cutoff="2026-12-21T00:30:00+08:00")
    ctx = dict(days=DAYS, owner_hash=scope.owner_hash)
    rows = [dict(breadth=dict(date=d, matched=10), turnover_cny=1000) for d in DAYS[1:]]
    etf = dict(daily={d: dict(turnover_cny=200) for d in DAYS[1:]})
    shares = {c: dict(daily={d: dict(delta_10k=v) for d in DAYS[1:]})
              for c, v in zip(market.series.ETFS, (-1, 0, 3), strict=True)}
    daily = {d: dict(total_10k_cny="3.420000") for d in DAYS[1:]}
    dated = {TARGET: DAYS[-2:], A: [], B: DAYS[-1:]}
    detail = dict(shares=dict(by_code=shares), estimated=dict(daily=daily), etf=etf,
                  top10=dict(daily=rows), dated_membership=dated)
    sealed = dict(scope=digest(ctx), days=DAYS, status="CAPTURED", formal=False, details=detail,
                  current_matches=list(market.series.ETFS), overlap_checks={TARGET: DAYS[-2:]})
    brief = dict(status="CAPTURED", through=DAYS[-1], daily=[], basis="固定样本", verified_each_day=False,
                 sample_10k=10, by_fund_10k={TARGET: -5, A: 0, B: 15}, industry_status="ACCESS_REQUIRED")
    part = dict(brief=brief, sources=dict(window=digest(sealed)))
    monkeypatch.setattr(market, "scope_of", lambda state: state)
    monkeypatch.setattr(market, "read", lambda path: scope if path.name == "run.json" else sealed)
    monkeypatch.setattr(market.series, "HOME", tmp_path)
    monkeypatch.setattr(market.series, "context", lambda at: ctx)
    monkeypatch.setattr(market.rolling, "daily_view", lambda directory, cutoff, end: part)
    return SimpleNamespace(directory=tmp_path, scope=scope, part=part, sealed=sealed,
                           review=lambda: market.review(tmp_path, scope, guard=lambda: None))


def test_review_preserves_trade_order_zero_and_actual_coverage(sample):
    result = sample.review()
    assert result["by_day"][-1] == [DAYS[-1], -1, 0, 3, "3.42", 200, 1000]
    assert result["base"] == DAYS[0] and [d[0] for d in result["by_day"]] == DAYS[1:]
    assert result["dated_membership"][TARGET] == DAYS[-2:] and not result["verified_each_day"]
    assert result["first_close_overlap"] == DAYS[-2:] and result["industry_flow"] is None
    assert not result["formal"] and not result["actual_cash_flow"]
    assert result["version"] == digest([sample.part["brief"], sample.part["sources"]])
    assert list(sample.directory.iterdir()) == []


def test_incomplete_days_never_become_zero_or_a_smaller_sample(sample):
    detail = sample.sealed["details"]
    del detail["shares"]["by_code"][A]["daily"][DAYS[-1]]
    detail["top10"]["daily"][-1]["breadth"]["matched"] = 9
    detail["etf"]["daily"][DAYS[-1]] = None
    assert market._detail(sample.sealed)["by_day"][-1] == [DAYS[-1], -1, None, 3, None, None, None]
    assert sample.review() == {}  # 封存内容变动，不能继续用刚才的校验结果。


def test_unsealed_window_returns_partial_brief_only(sample):
    sample.part["brief"].update(status="REVIEW", gaps=["未齐"])
    result = sample.review()
    assert result["gaps"] == ["未齐"] and not result["formal"] and "by_day" not in result


@pytest.mark.parametrize("stop", [1, 2, 3])
def test_stop_is_not_swallowed_during_review(sample, stop):
    calls = []

    def guard():
        calls.append(1)
        if len(calls) == stop:
            raise ValueError("STOP")

    with pytest.raises(ValueError, match="STOP"):
        market.review(sample.directory, sample.scope, guard=guard)


def test_wrong_binding_and_misaligned_day_rejected(sample):
    assert market.review(sample.directory, SimpleNamespace(fund_code="002112", cutoff=sample.scope.cutoff),
                         guard=lambda: None) == {}
    sample.sealed["details"]["top10"]["daily"][0]["breadth"]["date"] = DAYS[-1]
    sample.part["sources"]["window"] = digest(sample.sealed)
    assert sample.review() == {}
