"""008888 的数据均来自 pytest 临时目录，不需要持仓、联网或实际数据库。"""

import json
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from app.services import fund_daily_chip_risk as chip
from app.services import fund_daily_evidence
from app.services.direction_1d_protocol import digest

AT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
DAYS = ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"]
URL = "https://www.chinaamc.com/fund/008888/yjzoust_all.js"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(fund_daily_evidence, "SOURCE_ROOT", tmp_path)
    sessions = [date.fromisoformat(d) for d in [*DAYS, "2026-12-17"]]
    monkeypatch.setattr(chip, "calendar", lambda: (sessions, "test"))
    data = {"fund_code": "008888", "companies": [], "documents": [], "daily_analysis_inputs": {}}

    def add(ref, kind, body, *, url=URL):
        raw = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        path = tmp_path / (ref + ".txt")
        path.write_bytes(raw.encode())
        doc = {"id": ref, "kind": kind, "url": url, "published_at": "2026-12-16T18:00:00+08:00",
               "raw_path": str(path), "raw_sha256": sha256(path.read_bytes()).hexdigest(),
               "body": raw, "body_hash": digest(raw), "source_hash": digest(raw)}
        data["documents"].append(doc)
        return doc

    return data, add


def _risk(case, fund=(100, 90, 105, 84), benchmark=(100, 85, 110, 99)):
    data, add = case
    rows = [{"ts_code": "008888.OF", "nav_date": d, "adj_nav": v} for d, v in zip(DAYS, fund, strict=True)]
    base = [{"fund_code": "008888", "date": d, "level": v} for d, v in zip(DAYS, benchmark, strict=True)]
    add("fund", "FUND_NAV", rows)
    add("base", "CONTRACT_BENCHMARK", base)
    data["daily_analysis_inputs"]["risk_refs"] = {"fund": "fund", "benchmark": "base"}
    return data


def _company(case, n, close):
    data, add = case
    code = f"{600000 + n}.SH"
    ref = "q" + str(n)
    add(ref, "MARKET_DATA", {"ts_code": code, "trade_date": DAYS[-1], "close": close, "pre_close": 100})
    data["companies"].append({"code": code, "weight_pct": 0.0001,
                              "quote": {"date": DAYS[-1], "source_ref": ref, "close": close, "previous_close": 100}})


def _reports(case):
    data, add = case
    fund = "华夏国证半导体芯片联接基金 2026年9月30日 008888\n投资目标基金明细\n 1 名称 10,000.00 90.00\n"
    etf = "华夏国证半导体芯片 2026年 9月30日 159995\n"
    for k, body, w in (("link", fund, "0.10"), ("etf", etf, "5.00")):
        table = "\n".join(f"{n} {600000+n} 公司 1,000 300,000.00 {w}" for n in range(1, 11))
        add(k, "REPORT", body + "前十名股票投资明细\n" + table)
    return data


def test_risk_different_peaks_and_same_window_extra_loss(case):
    data = _risk(case)
    result = chip.analyze(data, AT)
    risk = result["risk"]
    assert risk["fund_drawdown_pct"] == "20.000000" and risk["benchmark_drawdown_pct"] == "15.000000"
    assert risk["fund_peak"] == DAYS[2] and risk["benchmark_peak"] == DAYS[0]
    assert risk["max_drawdown_difference_pp"] == "5.000000"
    assert risk["extra_loss_during_benchmark_drawdown_pp"] == "-5.000000"
    assert risk["down_day_mean_deviation_pp"] == "-2.500000"
    assert risk["down_day_mean_absolute_deviation_pp"] == "7.500000"
    assert risk["benchmark_down_days"] == 2
    assert "CHIP_ALIGNED_RISK" not in result["gaps"]
    assert result["source_refs"] == ["base", "fund"]
    json.dumps(result, allow_nan=False)


def test_no_down_days_is_unknown_not_zero(case):
    result = chip.analyze(_risk(case, benchmark=(100, 101, 102, 103)), AT)
    assert result["risk"]["extra_loss_during_benchmark_drawdown_pp"] is None
    assert result["risk"]["down_day_mean_deviation_pp"] is None and "CHIP_DOWNSIDE_SAMPLE" in result["gaps"]


def test_projected_columns_from_original_sources_and_official_api_query(case):
    data = _risk(case)
    fund, base = data["documents"]
    base["url"] = "https://api.chinaamc.com/chart?fundCode=008888"
    nav = {"code": 0, "data": {"fields": ["nav_date", "ts_code", "unit_nav", "adj_nav", "ann_date"],
                               "items": [[r["nav_date"].replace("-", ""), "008888.OF", 80, r["adj_nav"], r["nav_date"]]
                                         for r in json.loads(fund["body"])]}}
    extra = [{**r, "label": "合同基准"} for r in json.loads(base["body"])]

    def update(doc, text):
        raw = text.encode("utf8")
        Path(doc["raw_path"]).write_bytes(raw)
        doc["raw_sha256"] = sha256(raw).hexdigest()

    update(fund, json.dumps(nav))
    update(base, "var series = " + json.dumps({"data": extra}) + ";")
    assert chip.analyze(data, AT)["risk"]["fund_drawdown_pct"] == "20.000000"
    extra[0]["level"] = 888
    update(base, json.dumps({"data": extra}))
    with pytest.raises(ValueError, match="ORIGINAL_SERIES_MISMATCH"):
        chip.analyze(data, AT)


@pytest.mark.parametrize("problem,reason", [
    ("raw", "DIGEST_MISMATCH"), ("fund_code", "IDENTITY_MISMATCH"), ("index", "SERIES_KIND_MISMATCH"),
    ("cross", "NOT_ALIGNED"), ("duplicate", "SERIES_DATE_INVALID"), ("later", "NOT_VISIBLE"),
    ("domain", "CONTRACT_SOURCE_REQUIRED"), ("future", "DATE_INVALID"),
])
def test_reject_mixed_or_invalid_risk(case, problem, reason):
    data = _risk(case)
    _, add = case
    fund, base = data["documents"]
    if problem == "raw":
        fund["raw_sha256"] = "a" * 64
    elif problem == "index":
        base["kind"] = "MARKET_DATA"
    elif problem == "later":
        fund["published_at"] = "2026-12-17T00:30:01+08:00"
    elif problem == "domain":
        base["url"] = URL.replace(".com/", ".com.example.org/")
    else:
        data["documents"].remove(fund)
        rows = json.loads(fund["body"])
        if problem == "fund_code":
            rows[0]["ts_code"] = "159995.SZ"
        elif problem == "cross":
            rows.pop()
        elif problem == "duplicate":
            rows.append(rows[0])
        elif problem == "future":
            rows[-1]["nav_date"] = "2026-12-17"
        add("fund", "FUND_NAV", rows)
    with pytest.raises(ValueError, match=reason):
        chip.analyze(data, AT)


def test_breadth_and_newer_lookthrough_contribution_not_legacy_weights(case):
    data = _reports(case)
    data["report"] = {"endDate": "2026-06-30"}
    for n in range(1, 23):
        _company(case, n, 110 if n <= 10 else 92)
    result = chip.analyze(data, AT)
    assert result["breadth"]["up"] == 10 and result["breadth"]["down"] == 12
    top = result["top_ten"]
    assert top["priced_weight_pct"] == "46.000000" and top["contribution_pp"] == "4.600000"
    assert top["diverges_from_observed_majority"] is True
    assert top["leader_diverges_from_observed_majority"] is True
    assert result["breadth"]["sample_report_end"] == "2026-06-30" and top["as_of"] == "2026-09-30"
    assert top["rows"][0]["weight_pct"] == "4.600000"
    assert top["rows"][0]["direct_pct"] == "0.100000" and top["rows"][0]["lookthrough_pct"] == "4.500000"
    assert set(result["source_refs"]) == {"link", "etf"} | {f"q{i}" for i in range(1, 23)}


def test_stale_price_does_not_count_as_flat_or_live(case):
    data = _reports(case)
    for n in range(1, 11):
        _company(case, n, 100)
    data["companies"][0]["quote"]["date"] = DAYS[-2]
    result = chip.analyze(data, AT)
    assert result["breadth"]["flat"] == 9 and result["breadth"]["observed"] == 9
    assert result["top_ten"]["diverges_from_observed_majority"] is None
    assert result["top_ten"]["rows"][0]["change_pct"] is None
    assert "CHIP_TOP_TEN_COVERAGE" in result["gaps"]


def test_missing_target_report_and_bad_weights(case):
    data = _reports(case)
    data["daily_analysis_inputs"]["portfolio"] = {"as_of": "2026-09-30", "target_pct": 99,
                                                  "fund_ref": "link", "etf_ref": "etf"}
    with pytest.raises(ValueError, match="SHARE_CHANGED"):
        chip.analyze(data, AT)
    del data["daily_analysis_inputs"]["portfolio"]
    data["documents"].pop()
    result = chip.analyze(data, AT)
    assert result["top_ten"]["contribution_pp"] is None and "CHIP_PORTFOLIO" in result["gaps"]


def test_quote_must_equal_verified_source(case):
    data, _ = case
    _company(case, 1, 105)
    data["companies"][0]["quote"]["close"] = 100
    with pytest.raises(ValueError, match="QUOTE_VALUES_CHANGED"):
        chip.analyze(data, AT)


def test_share_growth_with_declining_profit_and_cash(case):
    data, add = case
    _company(case, 1, 105)
    add("shares", "ETF_SHARES", [{"trade_date": DAYS[-2], "ts_code": "159995.SZ", "fd_share": 80},
                                  {"trade_date": DAYS[-1], "ts_code": "159995.SZ", "fd_share": 90}])
    add("policy", "OFFICIAL_POLICY", "对相关半导体项目提供政策支持")
    add("order", "COMPANY_ANNOUNCEMENT", "600001 披露芯片订单增加")
    add("results", "COMPANY_FINANCIAL", "600001 最新净利润下降，经营现金流减少")
    rows = [
        {"code": "600001.SH", "stage": s, "ref": ref, "quote": quote, "trend": direction}
        for s, ref, quote, direction in [
            ("POLICY", "policy", "对相关半导体项目提供政策支持", "UP"),
            ("ORDER", "order", "芯片订单增加", "UP"),
            ("PROFIT", "results", "最新净利润下降", "DOWN"),
            ("CASH", "results", "经营现金流减少", "DOWN"),
        ]
    ]
    data["daily_analysis_inputs"]["operations"] = {"flow_ref": "shares", "evidence": rows}
    result = chip.analyze(data, AT)
    assert result["operations"]["flow"]["share_change_pct"] == "12.500000"
    row = result["operations"]["by_company"]["600001.SH"]
    assert row["share_change_consistent"] is False and row["order_profit_cash_all_up"] is False
    assert "CHIP_OPERATIONS" not in result["gaps"]
    rows[-1]["quote"] = "经营现金流增长"
    with pytest.raises(ValueError, match="EVIDENCE_INVALID"):
        chip.analyze(data, AT)


def test_no_materials_cannot_be_used_as_zero(case):
    data, _ = case
    result = chip.analyze(data, AT)
    assert result["risk"] is None and result["operations"]["flow"] is None
    assert result["breadth"]["up_pct"] is None and result["top_ten"]["contribution_pp"] is None
    assert {"CHIP_OPERATIONS", "CHIP_FLOW", "CHIP_ALIGNED_RISK", "CHIP_PORTFOLIO"} <= set(result["gaps"])
