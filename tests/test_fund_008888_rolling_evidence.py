"""五日窗口的证据边界。只用内存回执和隔离临时目录。"""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from app.services import fund_008888_rolling as rolling

DAYS = [f"2026-12-{d}" for d in (11, 14, 15, 16, 17, 18)]
AT = datetime.fromisoformat("2026-12-18T23:30:00+08:00")
TARGET, PEER, THIRD = rolling.ETFS


@pytest.fixture
def window(monkeypatch):
    sessions = [date(2026, 12, d) for d in (4, 7, 8, 9, 10, 11, 14, 15, 16, 17, 18)]
    monkeypatch.setattr(rolling, "calendar", lambda: (sessions, "test"))
    ctx = dict(days=DAYS.copy(), weights=dict.fromkeys(rolling.chip.SYMBOLS[1:], "5"), calendar="test",
               grant={"version": "grant"}, owner_hash="owner", roster={"version": "roster"})
    prices = {s: {d: dict(close=100, pre_close=100, amount=2, pct_chg=0) for d in DAYS}
              for s in (*rolling.ETFS, *ctx["weights"])}
    navs, shares = {}, {}
    for code, step in zip(rolling.ETFS, (1, -1, 0), strict=True):
        shares[code] = {day: 100 + i * step for i, day in enumerate(DAYS)}
        navs[code] = {}
        for i, day in enumerate(DAYS):
            unit = 1 + i if code == TARGET else 1.25
            navs[code][day] = dict(unit_nav=unit, adj_nav=unit * 2)
    return dict(ctx=ctx, prices=prices, shares=shares, navs=navs, group={"current_matches": list(rolling.ETFS)},
                dated={code: DAYS.copy() for code in rolling.ETFS})


def test_estimate_prices_each_change_at_its_own_daily_nav_and_keeps_cash_flow_unknown(window):
    result = rolling.evaluate(**window)
    brief, details = result["brief"], result["details"]
    assert brief["verified_each_day"] and brief["shares"]["fixed_sample"]["five_day_delta_10k"] == 0
    # 三只合计份额不变，单位净值各异。按各自当日净值估算的规模仍然有变化。
    scale = details["estimated"]
    assert scale["daily"][DAYS[1]]["per_etf_10k_cny"] == {TARGET: "2", PEER: "-1.25", THIRD: "0.00"}
    assert Decimal(scale["daily"][DAYS[-1]]["total_10k_cny"]) == Decimal("4.75")
    assert Decimal(brief["estimated_10k_cny"]) == Decimal("13.75")
    assert scale["actual_cash_flow"] is scale["industry_flow"] is False
    assert brief["industry_flow"] is None and brief["industry_status"] == "ACCESS_REQUIRED"
    assert rolling.ACCESS in result["gaps"]
    assert "eligible" not in details["shares"] and "aggregate" not in details["shares"]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("missing", ["shares", "navs", "symbols"])
def test_estimates_require_all_sample_members_every_day(window, missing):
    symbols = list(rolling.ETFS)
    if missing == "symbols":
        symbols.clear()
    else:
        del window[missing][PEER][DAYS[2]]
    assert rolling.estimates(DAYS, symbols, window["shares"], window["navs"]) is None


def test_latest_identity_never_backdates_daily_membership(window):
    del window["dated"][PEER][2]
    result = rolling.evaluate(**window)
    assert not result["brief"]["verified_each_day"]
    assert "最新登记" in result["brief"]["sample_basis"]
    assert sorted(result["details"]["shares"]["sample_codes"]) == sorted(rolling.ETFS)
    assert result["details"]["estimated"] and result["details"]["dated_membership"][PEER] == window["dated"][PEER]
    assert any("基准登记" in g for g in result["gaps"])


@pytest.mark.parametrize("break_at", ["identity", "share", "nav", "adj_nav", "pre_close", "split", "corporate_action"])
def test_unsafe_member_suppresses_full_group_without_losing_other_funds(window, break_at):
    day = DAYS[2]
    if break_at == "identity":
        window["group"]["current_matches"].remove(PEER)
    elif break_at == "share":
        del window["shares"][PEER][day]
    elif break_at == "nav":
        del window["navs"][PEER][day]
    elif break_at == "adj_nav":
        window["navs"][PEER][day]["adj_nav"] *= 2
    elif break_at == "pre_close":
        window["prices"][PEER][day].update(pre_close=125, pct_chg=-20)
    else:
        window["prices"][PEER][day][break_at] = True
    out = rolling.evaluate(**window)
    units = out["details"]["shares"]
    assert not out["brief"]["verified_each_day"] and out["brief"]["estimated_10k_cny"] is None
    assert out["details"]["estimated"] is None and units["sample_aggregate"] is None
    assert out["details"]["reported_levels_10k"] == window["shares"]
    assert units["by_code"][TARGET]["five_day_delta_10k"] == 5 and not units["sample_codes"]
    if break_at != "identity":
        assert PEER not in units["by_code"]


def test_known_split_blocks_target_and_scale_even_if_unadjusted_inputs_look_continuous(window):
    days = ["2026-07-03", "2026-07-06", "2026-07-07", "2026-07-08", "2026-07-09", "2026-07-10"]
    window["ctx"]["days"] = days
    for name in ("navs", "shares", "prices"):
        for code, rows in window[name].items():
            window[name][code] = dict(zip(days, rows.values(), strict=True))
    window["dated"] = dict.fromkeys(rolling.ETFS, days)
    out = rolling.evaluate(**window)
    assert out["brief"]["etf"] is None and out["brief"]["shares"][TARGET]["five_day_delta_10k"] is None
    assert out["details"]["estimated"] is None


def test_coverage_requires_matching_registration_checked_before_each_cutoff(window, monkeypatch, tmp_path):
    row = dict(benchmark="基准", status="L", market="E", name="样本", type="股票型", found_date="20200101",
               list_date="20200201", delist_date=None, invest_type="被动指数型", management="管理人")
    group = dict(current_matches=[TARGET], sources={TARGET: dict(
        fund_basic=dict(benchmark="基准", name="样本", listed_on="2020-02-01"))},
        details={TARGET: dict(manager="管理人", founded_on="2020-01-01")})
    cutoffs = []

    def load(ctx, request, at, *, home):
        day = ctx["days"][-1]
        cutoffs.append(at)
        assert request["api"] == "fund_basic" and request["params"]["ts_code"] == TARGET and home == tmp_path
        if day == DAYS[1]:
            return None
        if day == DAYS[2]:
            raise ValueError("LATE")
        basic = dict(row, benchmark="另一基准") if day == DAYS[3] else row
        checked = at if day == DAYS[4] else at - timedelta(seconds=1)
        return basic, dict(sha256="a" * 64, checked_at=checked.isoformat())

    monkeypatch.setattr(rolling, "load", load)
    coverage = rolling._coverage(window["ctx"], group, AT, tmp_path)
    assert coverage == {TARGET: [DAYS[0], DAYS[-1]], PEER: [], THIRD: []}
    assert cutoffs == [datetime.fromisoformat(f"{d}T00:30:00+08:00") + timedelta(days=1) for d in DAYS[:-1]] + [AT]


@pytest.mark.parametrize("api", ["fund_share", "fund_nav", "fund_daily"])
def test_previous_window_compares_only_overlapping_dates_and_rejects_revisions(window, monkeypatch, tmp_path, api):
    current = {"fund_share": window["shares"], "fund_nav": window["navs"], "fund_daily": window["prices"]}[api][TARGET]
    request = rolling.query(api, TARGET, DAYS)
    levels = {"2026-12-10": "prior only", **{d: current[d] for d in DAYS[:-1]}}

    def load(ctx, req, at, *, home):
        assert home == tmp_path and at == AT and ctx["days"] == list(levels)
        assert req["params"]["end_date"] == DAYS[-2].replace("-", "")
        return levels, {}

    monkeypatch.setattr(rolling, "load", load)
    rolling._unchanged(window["ctx"], request, current, AT, tmp_path)
    levels[DAYS[2]] = "revised"
    with pytest.raises(ValueError, match="CONFLICT"):
        rolling._unchanged(window["ctx"], request, current, AT, tmp_path)


def test_first_check_skips_absent_single_day_but_never_replaces_a_conflict(window, monkeypatch, tmp_path):
    ctx = window["ctx"]
    monkeypatch.setattr(rolling, "DEFAULT_DIRECTORY", tmp_path)
    req = rolling.chip._query(TARGET, DAYS[1])
    binding = rolling.chip._binding(req, ctx["grant"], ctx["owner_hash"], ctx["roster"])
    marker = rolling.Proofs(tmp_path).path(rolling.chip.SECTION, rolling.digest(binding))
    marker.parent.mkdir()
    marker.touch()
    values = [TARGET, DAYS[1].replace("-", ""), 101, 100, 1, 20]
    records = {DAYS[0]: {}, DAYS[1]: dict(zip(req["fields"], values, strict=True))}
    raw = json.dumps(dict(code=0, data=dict(fields=req["fields"], items=[values], has_more=False))).encode()

    def first(proofs, key, grant, at, end):
        assert key == binding and grant == ctx["grant"] and proofs.directory == tmp_path and at == AT
        assert end == datetime.fromisoformat("2026-12-15T00:30:00+08:00")
        return {}, raw, {}

    monkeypatch.setattr(rolling.chip, "_first", first)
    assert rolling._first_check(ctx, TARGET, records, AT) == [DAYS[1]]
    records[DAYS[1]]["amount"] = 21
    with pytest.raises(ValueError, match="CONFLICT"):
        rolling._first_check(ctx, TARGET, records, AT)
