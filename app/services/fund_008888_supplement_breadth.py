"""两份同季报告和样本逐日行情独立复算。统计范围与正式专项分析相同。"""

import json
from datetime import datetime
from decimal import Decimal

from app.services import fund_daily_chip_risk as formula
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_auto_research import breadth
from app.services.fund_008888_daily_scope import CODE, TARGET, trading_day
from app.services.fund_daily_evidence import _original_path, _raw_bytes
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_refresh import same_candidate
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

FIELD = "analysis_breadth"


def _check(ok):
    if not ok:
        raise ValueError("DAILY_CHIP_BREADTH_BASIS")


def calculate(profile, rows, cutoff, day, base, guard):
    """以正式报告表格为权重依据，复核冻结版本。原价、贡献、背离分别留档。"""
    docs, sources, companies = {}, [], {}
    portfolio = profile["market_portfolio"]
    _check(profile["market_cutoff"] == cutoff.isoformat() and portfolio["basis"] == "DISCLOSED_ONLY"
           and portfolio["target"] == TARGET and len(portfolio["watch"]) == 10)

    def source(name, date):
        guard()
        row = rows[CODE, name, date]
        _check(row["status"] in VERIFIED_SOURCE_RESULTS and row["field"] == name
               and row.get("information_cutoff") == cutoff.isoformat() and row["required_date"] == date)
        item, = row["public_sources"]
        path, sha = _original_path(item)
        raw = _raw_bytes(path, sha)
        sources.append(item)
        return row, item, raw

    for name, report in (("MATERIALS", CODE), ("TARGET:" + TARGET, TARGET)):
        row, item, raw = source(name, base)
        _check(row["observations"]["report_id"] == portfolio["reports"][report]["id"] == item["raw_sha256"])
        docs[report] = dict(item, body=json.loads(raw)["data"]["notice_content"])
    for holding in sorted(portfolio["watch"], key=lambda h: h["security"]):
        symbol = holding["security"]
        row, item, raw = source("CLOSE:" + symbol, day)
        quote = row["observations"]["quote"]
        data = json.loads(raw)["data"]
        vector, = data["items"]
        original = dict(zip(data["fields"], vector, strict=True))
        _check(quote["symbol"] == symbol and row["evidence_sha256"] == item["raw_sha256"]
               and original == json.loads(item["body"]) and item["id"] == quote["source_ref"])
        companies[symbol] = {"quote": quote}
        docs[item["id"]] = item
    gaps = {}
    prices, counts = formula._breadth(companies, datetime.fromisoformat(day).date(), docs.__getitem__, gaps)
    spec = dict(as_of=portfolio["as_of"], fund_ref=CODE, etf_ref=TARGET,
                target_pct=portfolio["target_fund_pct"], holdings=[
                    dict(code=h["security"], direct_pct=h["direct_pct"], etf_pct=h["etf_pct"])
                    for h in portfolio["watch"]])
    positions = formula._portfolio(spec, docs, cutoff, companies, docs.__getitem__, gaps)
    contribution = formula._contribution(positions, prices, counts, companies, gaps)
    separate = breadth(portfolio, rows, day)
    _check(not gaps and len(companies) == counts["observed"] == separate["sample"] == 10
           and not counts["missing"] and all(counts[k] == separate[k] for k in ("up", "down", "flat"))
           and Decimal(contribution["priced_weight_pct"]) == Decimal(str(portfolio["coverage_pct"]))
           == Decimal(separate["coverage_pct"])
           and abs(Decimal(contribution["contribution_pp"]) - Decimal(separate["direct_pp"])
                   - Decimal(separate["via_etf_pp"])) <= Decimal("0.000001"))
    leaders = sorted(contribution["rows"], key=lambda r: (-abs(Decimal(r["contribution_pp"])), r["code"]))
    return dict(local_checks=dict(close=separate), breadth=counts, contribution=contribution,
                largest_impacts=[[r["code"], r["contribution_pp"]] for r in leaders[:3]],
                source_version=digest([s["raw_sha256"] for s in sources]), full_industry=False), sources


def collect(directory, state, tasks, rows, guard):
    selected = [t for t in tasks if t["field"] == FIELD and t["fund_code"] == CODE]
    if not selected:
        return {}
    task, = selected
    cutoff = datetime.fromisoformat(scope_of(state).cutoff)
    if task.get("information_cutoff") != cutoff.isoformat() or task["required_date"] != str(cutoff.date()):
        return {}
    guard()
    day = trading_day(state["window"], cutoff)
    checking = False

    def verify_time():
        nonlocal checking
        checking = True
        guard()
        checking = False

    try:
        profile = read(directory / "fund-profiles.json")[CODE]
        observations, sources = calculate(profile, rows, cutoff, day, state["window"]["base_nav_date"], verify_time)
    except (KeyError, TypeError, ArithmeticError, ValueError, FileNotFoundError):
        # 原件缺失、同季披露不一致、行情不全时沿用逐项部分核查。停止信号由调用方传递。
        if checking:
            raise
        return {}
    info = observations["local_checks"]["close"]
    values = observations["contribution"]
    row = dict(status="NEW_VERIFIED", attempted_source="同季联接和目标基金原表及十份同日首收",
               observations=observations, public_sources=sources,
               summary=f"{day} 披露前十 {info['up']} 涨 {info['flat']} 平 {info['down']} 跌，缺价 0。"
                       f"覆盖 {info['coverage_pct']}%，直持、间接贡献分别 {info['direct_pp']}、"
                       f"{info['via_etf_pp']} 个百分点。合计与多数方向"
                       f"{'背离' if values['diverges_from_observed_majority'] else '未见背离'}。仅披露样本。",
               next_source="持仓报告、价格或交易日变更时重算。全板块另核，不外推披露范围。")
    if same_candidate(task, row):
        return {}
    return {task_key(task): row}
