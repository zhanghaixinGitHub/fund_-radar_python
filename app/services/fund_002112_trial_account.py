"""002112 试跑前只读检查。历史披露只作对照，交易条件和各周期收益假设留到原轮核验。"""

import json
import re
from datetime import datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.commands.holding_advice_inventory import core_engine
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_account import _QUERY, _day, _funding_matches, settled_availability
from app.services.fund_comprehensive_materials import checked_documents
from app.services.fund_daily_allocation import analyze
from app.services.fund_daily_evidence import _original_path, _raw_bytes, validate_reading_evidence
from app.services.fund_daily_supplements import funding_evidence
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_pilot_analysis import exposure
from app.services.fund_ready_account import _holdings, _owner
from app.services.simulation_market import read_market
from app.services.simulation_recovery_ledger import _ACCOUNT, _HISTORY, _PLANS, HISTORY_DAYS, _state

CODE = "002112"
_FIRST_SEEN = "2026-10-28T00:32:37.812454+08:00"
# 仅供试跑前复验的四份历史原件。正式轮另按本轮截止时刻选择最新披露。
_ARCHIVE = PROJECT / ".local-runs/daily-prediction-20261216-fund-002112/funds/002112/materials-normalized.json"
_BASELINE = {
    "report": "db5ebee310f17752f7534e36f0f1b49f598bed8c89d21f90662c48d3cc7b68fe",
    "prospectus": "ff5f52bf001cecdc4bfe9a53c001d14bca90aca4fca21a3e692b3127866d6dfa",
    "contract": "96f1923bdb03518af5a76d761e76520d9cf9f59b6598efa18b8aefca0526b04e",
    "fees": "19f28b6be77898c37a226cd316baf4f3fa4ce35c617a1e0ef46a1efaad83270d",
}
_BENCHMARK = "中国战略新兴产业成份指数收益率×85%+中债-综合全价(总值)指数收益率×15%"
_RATES = [("PURCHASE", 0, None, 0), ("REDEEM", 0, 6, Decimal("0.015")),
          ("REDEEM", 7, 29, Decimal("0.005")), ("REDEEM", 30, None, 0)]


def _require(ok, reason):
    if not ok:
        raise ValueError("DEBON_ACCOUNT_" + reason)


def _num(value):
    value = Decimal(str(value))
    _require(value.is_finite() and value >= 0, "NUMBER")
    return value


def _materials(at):
    old = read(_ARCHIVE)
    selected = []
    for name, sha in _BASELINE.items():
        kind = "REPORT" if name == "report" else "ANNOUNCEMENT"
        rows = [d for d in old["documents"] if d.get("raw_sha256") == sha and d.get("kind") == kind]
        _require(len(rows) == 1 and rows[0]["codes"] == [CODE] and rows[0]["body_scope"] == "FULL_TEXT", "SOURCE")
        doc = rows[0]
        response = json.loads(_raw_bytes(*_original_path(doc)))
        raw = response["data"]
        _require(response.get("success") == 1 and raw["art_code"] and raw["art_code"] in doc["id"]
                 and raw["notice_content"] == doc["body"] and raw["notice_title"] == doc["title"]
                 and any(s["stock"] == CODE for s in raw["security"])
                 and raw["notice_date"][:10] == doc["published_date"], "ORIGINAL")
        selected.append(doc)
    packet = dict(fund_code=CODE, report=old["report"], documents=selected)
    # 旧档未保存 source_hash。用现有冻结入口检查正文后只在内存生成当前格式的阅读回执。
    packet["documents"] = checked_documents(at, CODE, packet)
    _require(all(d["source_hash"] == d["body_hash"] and not d["body_truncated"] for d in packet["documents"]),
             "FULL_TEXT")
    refs = [dict(kind="DOCUMENT", ref=d["id"]) for d in packet["documents"]]
    validate_reading_evidence(packet, refs, at)
    return packet


def disclosed(at):
    """重验本版季报原件及实际前十，给收盘预取和本轮复核提供相同名单。"""
    _require(at.tzinfo is not None and datetime.fromisoformat(_FIRST_SEEN) <= at, "DISCLOSURE_TIME")
    primary = exposure(CODE, at)
    info = primary["reports"].get(CODE) or {}
    key = _BASELINE["report"]
    _require(info.get("id") == key and info["endDate"] == "2026-09-30"
             and info["publishedDate"] == "2026-10-27", "DISCLOSURE_CHANGED")
    path = PROJECT / "data/fund-materials/market-maintenance/sources" / (key + ".json")
    raw = json.loads(_raw_bytes(*_original_path(dict(raw_path=str(path), raw_sha256=key))))
    data = raw["data"]
    _require(raw["success"] == 1 and data["art_code"] == "AN202610271830992072"
             and data["notice_date"][:10] == info["publishedDate"] and data["attach_url"] == info["sourceUrl"]
             and any(s["stock"] == CODE for s in data["security"]), "REPORT_ORIGINAL")
    section = data["notice_content"].split("5.3.1 ")[-1].split("5.4 报告期末按债券品种")[0]
    stock = re.findall(r"(?m)^\s*(\d{1,2})\s+(\d{6})\s+(\S+)\s+[\d,]+\s+[\d,.]+\s+([\d.]+)\s*$", section)
    expected = [(code, name, _num(weight)) for _, code, name, weight in stock]
    actual = [(row["symbol"], row["name"], _num(row["combined_pct"])) for row in primary["watch"]]
    _require(len(expected) == 10 and expected == actual, "HOLDINGS")
    return dict(primary, reports={CODE: dict(info, received_at=_FIRST_SEEN)})


def allocation(at):
    packet = _materials(at)
    report, *terms = packet["documents"]
    bodies = ["".join(d["body"].split()).replace("*", "×") for d in terms]
    _require(all(_BENCHMARK in b for b in bodies)
             and all("股票占基金资产的比例为0-95%" in b for b in bodies[:2]), "MANDATE")
    _require(all(t in bodies[-1] for t in ("基金交易代码002112", "不收取申购费用", "N＜7日-1.50%",
                                          "7日≤N＜30日-0.50%", "N≥30日-0-", "管理费0.7%", "托管费0.15%",
                                          "活动期间销售服务费为0.1%", "综合费率（年化）持有期间0.96%")), "FEE_TERMS")
    _require("C类基金份额的申购费为0" in bodies[0] and "Y＜7天1.5%7天≤Y＜30天0.5%Y≥30日0" in bodies[0]
             and all(all(t in b for t in ("管理费按前一日基金资产净值的0.7%", "托管费按前一日基金资产净值的0.15%",
                                          "销售服务费按前一日C类基金份额的基金资产净值的0.5%"))
                     for b in bodies[:2]), "FEE_STANDARD")
    result = analyze(packet, at)
    _require(set(result["scenarios"]) == {"lower", "disclosed", "higher"}, "SCENARIOS")
    primary = disclosed(at)
    info = primary["reports"].get(CODE) or {}
    # 新报告出现时旧基线不得冒充最新披露，也不影响正式轮选取新资料。
    _require(info.get("id") == report["raw_sha256"] and info["received_at"] == report["available_at"]
             and info["endDate"] == result["report"]["end_date"]
             and info["publishedDate"] == result["report"]["published_date"], "DISCLOSURE_CHANGED")
    coverage = sum(_num(x["combined_pct"]) for x in primary["watch"])
    return dict(result, originals=dict(_BASELINE), benchmark=_BENCHMARK, equity_limit_pct=95,
                fee_terms_date=terms[-1]["published_date"], top_ten_nav_pct=str(coverage),
                annual_fee_pct=dict(management="0.70", custody="0.15", sales_standard="0.50",
                                    sales_during_promotion="0.10", summary_estimate="0.96"),
                basis="HISTORICAL_DISCLOSURE_ONLY")


def _weights(view):
    known = [r for r in view["watch"] if r["combined_pct"] is not None]
    rows = {r["security"]: _num(r["combined_pct"]) for r in known}
    _require(len(rows) == len(known) and sum(rows.values()) <= 100, "WEIGHTS")
    return rows


def _overlap(held, at):
    """仅用本人其他正份额的公开披露核交集，不返回代码、金额或其他基金的研究数据。"""
    primary = exposure(CODE, at)
    weights = _weights(primary)
    end = primary["reports"].get(CODE, {}).get("endDate")
    _require(not weights or end, "REPORT_PERIOD")
    other = {}
    for key in sorted(set(held) - {CODE}):
        view = exposure(key, at)
        # 避免用别的报告期作交集。联接基金还须匹配底层披露期。
        same = (end and key in view["reports"]
                and all(r.get("endDate") == end for r in view["reports"].values()))
        known = _weights(view) if same else {}
        lower = sum(min(known[k], weights[k]) for k in weights.keys() & known.keys()) if weights and known else None
        other[key] = dict(reports=view["reports"], weights=known, lower=lower)
    return dict(report_end=end, others=len(other), no_weights=sum(not r["weights"] for r in other.values()),
                known_matches=sum(r["lower"] is not None and r["lower"] > 0 for r in other.values()),
                primary_coverage_pct=str(sum(weights.values())) if weights else None,
                version=digest([primary["reports"], weights, other]))


def _inspect(row, expected, at, *, settled=False):
    snapshot = row["snapshot"]
    _require(snapshot["fundCode"] == CODE and digest([CODE, snapshot, row["updated_at"]]) == expected,
             "POSITION_CHANGED")
    units = _num(snapshot["shares"])
    orders = row["orders"] or []
    _require(units > 0 and all(o["side"] in {"BUY", "SELL"} and o["fund_code"] == CODE for o in orders), "ORDER")
    frozen = sum(_num(o["shares"]) for o in orders if o["side"] == "SELL")
    nav = _day(snapshot["navDate"]) if snapshot.get("navDate") else None
    updated = row["updated_at"]
    pending = []
    if (not nav or nav > at.date() or row["issue"] or snapshot.get("issue") or
            not isinstance(updated, datetime) or updated.tzinfo is None or updated > at):
        pending.append("POSITION_REVIEW")
    if not settled and (frozen > units or frozen != _num(snapshot["frozenShares"])
                        or units - frozen != _num(snapshot["availableShares"])):
        pending.append("FROZEN_REVIEW")
    rates = [(r["fee_type"], r["min_days"], r["max_days"], _num(r["rate"])) for r in row["fees"] or []]
    if rates != _RATES:
        pending.append("FEE_SCHEDULE_REVIEW")
    item = dict(version=digest(dict(row)), nav_date=str(nav) if nav else None, positive=True, available=units > frozen,
                pending_buy=sum(o["side"] == "BUY" for o in orders),
                pending_sell=sum(o["side"] == "SELL" for o in orders),
                active_plans=len(row["plans"] or []), fee_schedule_matches=rates == _RATES, pending=pending, review=[])
    return settled_availability(item, row, units, frozen) if settled else item


def bind(owner, held, at, *, preview=False, settled=False):
    """把当轮资金、计划、订单、规则、费率及已披露交集纳入建议版本，不增加入选基金。"""
    if CODE not in held:
        return held, dict(positive=False)
    _require(at.tzinfo is not None, "CLOCK")
    at = at.astimezone(ZONE)
    engine = core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            _require(conn.execute(text(_ACCOUNT), dict(owner=owner)).scalar_one(), "INACTIVE")
            row = conn.execute(_QUERY, dict(u=owner, c=CODE, day=at.date())).mappings().one_or_none()
            _require(row is not None, "POSITION_CHANGED")
            item = _inspect(row, held[CODE]["version"], at, settled=settled or preview)
            # 只查本人其他正份额的代码以比较同报告期交集，不加载其持仓金额、订单、计划及资金。
            own = conn.execute(text("""
                SELECT fund_code FROM sim_position
                WHERE user_id=:owner AND (snapshot->>'shares')::numeric>0
            """), dict(owner=owner)).scalars().all()
            _require(CODE in own and len(set(own)) == len(own), "POSITION_CHANGED")
            if preview:
                _history(item, conn, owner, at)
    finally:
        engine.dispose()
    item["funding_verified"] = _funding_matches(row, funding_evidence(owner, at))
    if not item["funding_verified"]:
        item["pending"].append("FUNDING_REVIEW")
    if preview:
        _market(item, row["snapshot"], at)
    overlap = _overlap(own, at)
    item["overlap"] = overlap
    if overlap["primary_coverage_pct"] is None:
        item["pending"].append("OVERLAP_REVIEW")
    if overlap["no_weights"]:
        item["review"].append("OTHER_DISCLOSURES_INCOMPLETE")
    item["version"] = digest([item["version"], overlap["version"]])
    return {**held, CODE: dict(held[CODE], version=item["version"], pending=item["pending"])}, item


def _history(item, conn, owner, at):
    """使用开机复核相同的到期定义，数据库只返回本人本份额的记录。"""
    first = at.date() - timedelta(days=HISTORY_DAYS - 1)
    params = dict(owner=owner, fund=CODE, today=at.date(), first_day=first,
                  first_instant=datetime.combine(first, time(), ZONE),
                  tomorrow=datetime.combine(at.date() + timedelta(days=1), time(), ZONE))

    def rows(query):
        statement = text("SELECT * FROM (" + query + ") AS current_fund WHERE fund_code=:fund")
        return [dict(r) for r in conn.execute(statement, params).mappings()]

    plans, history = rows(_PLANS), rows(_HISTORY)
    next_date = min((r["execution_date"] for r in plans), default=None)
    item["orders"] = dict(history_days=HISTORY_DAYS, next_plan=str(next_date) if next_date else None,
                          missed=sum(r["n"] for r in history if r["status"] == "MISSED"),
                          skipped=sum(r["n"] for r in history if r["status"] == "SKIPPED"),
                          version=digest([plans, history]))
    if item["orders"]["missed"] or item["orders"]["skipped"]:
        item["review"].append("HISTORICAL_PLAN_EXCEPTIONS")
    if any(_state(r, at) in {"REVIEW", "EXPIRED"} for r in plans):
        item["review"].append("PLAN_REVIEW")


def _separate_dividend(market, at):
    """模拟账本只有汇总状态。单独回放同次分红原件，不能凭旧成功时间消除本次失败。"""
    from app.models.fund import SimulationMarketRefresh
    from app.services.fund_f03_nav import _snapshot
    from app.services.fund_f03_nav_source import TS, Pages, SourceIssue, fetch_dividends
    from app.services.fund_ready_account import _session
    from app.services.fund_stage4_rating_pages import _never_fetch
    from app.services.simulation_recovery_market import RECEIPTS

    checked = market.dividends_verified_at
    with _session() as session:
        state = session.get(SimulationMarketRefresh, CODE)
        if (not state or state.status != market.refresh_status or state.status != "FAILED"
                or state.message != market.refresh_message or state.dividends_verified_at != checked
                or not state.attempted_at <= checked <= at or not state.message
                or "DIVIDEND" in state.message):
            return None
        started = state.attempted_at.astimezone(ZONE)
        original = _snapshot(session, CODE, started.date(), started.date())
        if original.symbol != CODE + ".OF" or TS not in original.grants or original.grants[TS].verified > started:
            return None
        expected = {d.source_event_key: d.content_hash for d in original.dividends}
        pages = Pages(RECEIPTS, started, original.grants, _never_fetch, lambda: None)
        try:
            events, count = fetch_dividends(pages, original.symbol)
            times = [datetime.fromisoformat(r["received_at"]) for r in pages.receipts]
            if (not count or not events or not times or min(times) < started or max(times) != checked
                    or any(not r["reused"] for r in pages.receipts)
                    or len(expected) != len(events) or expected != {e.source_event_key: e.content_hash for e in events}
                    or any(d and d > started.date() for e in events for d in (e.ann_date, e.implementation_ann_date))):
                return None
            return dict(events=len(events), version=digest([p["receipt_sha256"] for p in pages.receipts]))
        except (SourceIssue, ValueError, KeyError, TypeError, FileNotFoundError, RuntimeError):
            return None


def _market(item, snapshot, at):
    """只对照账本行情。不把结算区间证明、当日新净值用于旧轮预测。"""
    start = _day(snapshot["openingDate"])
    market = read_market(CODE, start, at.date(), settlement=True)
    if not market or market.fund_code != CODE or not market.supported or not market.navs:
        item["pending"].append("MARKET_REVIEW")
        return
    last = market.navs[-1]
    if str(last.nav_date) != item["nav_date"] or last.unit_nav != _num(snapshot["unitNav"]):
        item["pending"].append("NAV_REVIEW")
    coverage, verified = market.dividend_coverage, market.dividends_verified_at
    covered = bool(coverage and coverage.fund_code == CODE and coverage.start_date <= start
                   and coverage.end_date >= last.nav_date and coverage.observed_at <= at)
    synced = bool(verified and verified.tzinfo and verified <= at and market.refresh_status == "SUCCEEDED"
                  and verified.astimezone(ZONE).date() >= last.nav_date)
    independent = None
    if market.refresh_status == "FAILED":
        # 净值当晚可能未披露。只允许沿用已核日的读回，缺日与冲突仍单列。
        from app.services.direction_1d_protocol import calendar

        days = [d for d in calendar()[0] if d < at.astimezone(ZONE).date()]
        if (not days or last.nav_date < days[-1] or "CONFLICT" in (market.refresh_message or "")
                or "NAV_GAP_UNKNOWN" not in (market.refresh_message or "")):
            item["pending"].append("NAV_REVIEW")
        else:
            item["review"].append("CURRENT_NAV_RECHECK")
        if verified and verified.tzinfo and verified <= at and verified.astimezone(ZONE).date() >= last.nav_date:
            independent = _separate_dividend(market, at)
    if not (covered or synced or independent):
        item["pending"].append("DIVIDEND_REVIEW")
    events = [e for e in market.dividends if e.ex_date and start <= e.ex_date <= last.nav_date]
    item["dividends"] = dict(verified=bool(covered or synced or independent),
                             status="VERIFIED_SEPARATELY" if independent else market.refresh_status,
                             independent=independent, events=len(events),
                             verified_at=(coverage.observed_at if covered else verified).isoformat()
                             if covered or verified else None, settlement_only=True)
    item["market"] = dict(source=market.source, nav_date=str(last.nav_date), version=last.revision,
                          refresh_status=market.refresh_status)


def review(owner, scope, at):
    """核验当前本人账户，返回去掉金额和其他持仓明细的试跑摘要，不签发建议或交易许可。"""
    _require(scope.fund_code == CODE and _owner(scope) == owner and at.tzinfo is not None
             and datetime.fromisoformat(scope.cutoff) <= at, "BINDING")
    held, item = bind(owner, _holdings(owner, CODE), at, preview=True)
    if not item["positive"]:
        return dict(positive=False, status="SKIPPED_NO_POSITIVE_POSITION", pending=["NO_POSITIVE_POSITION"],
                    execution_approved=False)
    item["allocation"] = allocation(datetime.fromisoformat(scope.cutoff).astimezone(ZONE))
    again, second = bind(owner, _holdings(owner, CODE), at, preview=True)
    _require(held == again and second == {k: v for k, v in item.items() if k != "allocation"}, "LEDGER_CHANGED")
    return dict(item, account_version=digest([held, second]), status="PREVIEW", execution_approved=False,
                at_execution=["CURRENT_CHANNEL", "SUBSCRIPTION", "REDEMPTION", "LIMITS", "SETTLEMENT",
                              "LOT_FEES", "SALES_FEE_PROMOTION", "DISCLOSURE_CHANGES", "FOUR_HORIZON_ALLOCATION"])
