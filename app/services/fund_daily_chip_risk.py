"""008888 的同窗风险、披露股行情与经营兑现核查。全程只读，不改月评或决定预测方向。"""

import json
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from app.services.direction_1d_protocol import ZONE, calendar
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_evidence import _original_path, _raw_bytes, validate_reading_evidence

CODE = "008888"
ETF = "159995"
STAGES = {"POLICY", "ORDER", "PROFIT", "CASH"}
_ZERO = Decimal(0)


def _num(value, *, positive=False):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("CHIP_NUMBER_INVALID") from None
    if not n.is_finite() or n < 0 or positive and n == 0:
        raise ValueError("CHIP_NUMBER_INVALID")
    return n


def _pct(value):
    return f"{value:.6f}" if value is not None else None


def _rows(doc):
    """行情以外的结构化数据也要能从原始响应逐行还原。"""
    body = json.loads(doc["body"])
    rows = body if isinstance(body, list) else [body]
    if not rows or not all(isinstance(r, dict) for r in rows):
        raise ValueError("CHIP_SERIES_ROWS_REQUIRED")
    original = _raw_bytes(*_original_path(doc)).decode("utf-8-sig")
    # 管理人有时把原表封装成变量赋值。只截取 JSON 部分，不执行脚本。
    wrapped = re.fullmatch(r"\s*(?:(?:var|let|const)\s+)?[\w$.]+\s*=\s*([\[{].*[\]}])\s*;?\s*", original, re.S)
    raw = json.loads(wrapped[1] if wrapped else original)
    if raw == body:
        return rows
    if isinstance(raw, dict) and raw.get("code") not in (None, 0, "0", 200, "200"):
        raise ValueError("CHIP_ORIGINAL_SERIES_UNAVAILABLE")
    if isinstance(raw, dict):
        raw = raw.get("data", raw)
    if isinstance(raw, dict) and "fields" in raw and "items" in raw:
        fields = raw["fields"]
        if len(fields) != len(set(fields)):
            raise ValueError("CHIP_ORIGINAL_COLUMNS_INVALID")
        raw = [dict(zip(fields, item, strict=True)) for item in raw["items"]]
    if isinstance(raw, dict):
        raw = raw.get("rows", [raw])
    if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
        raise ValueError("CHIP_ORIGINAL_SERIES_MISMATCH")
    # 冻结行可以只保留必需列，但日期、份额、值和保留的附加字段都要能逐一对上原件。
    identity, day = {
        "FUND_NAV": ("ts_code", "nav_date"),
        "CONTRACT_BENCHMARK": ("fund_code", "date"),
        "ETF_SHARES": ("ts_code", "trade_date"),
    }[doc["kind"]]
    indexed = {}
    for source in raw:
        if day in source and identity in source:
            key = (source[identity], date.fromisoformat(source[day]))
            indexed.setdefault(key, []).append(source)
    for row in rows:
        matches = indexed.get((row[identity], date.fromisoformat(row[day])), [])
        if len(matches) != 1 or any(matches[0].get(k) != v for k, v in row.items() if k != day):
            raise ValueError("CHIP_ORIGINAL_SERIES_MISMATCH")
        if doc["kind"] == "FUND_NAV" and matches[0].get("ann_date") and not row.get("ann_date"):
            row["ann_date"] = matches[0]["ann_date"]
    return rows


def _series(doc, kind, today):
    if doc["kind"] != kind:
        raise ValueError("CHIP_SERIES_KIND_MISMATCH")
    nav = kind == "FUND_NAV"
    if not nav:
        url = urlsplit(doc["url"])
        if not url.hostname or not (url.hostname == "chinaamc.com" or url.hostname.endswith(".chinaamc.com")):
            raise ValueError("CHIP_CONTRACT_SOURCE_REQUIRED")
    result = {}
    for row in _rows(doc):
        if (row.get("ts_code") != "008888.OF" if nav else row.get("fund_code") != CODE):
            raise ValueError("CHIP_SERIES_IDENTITY_MISMATCH")
        day = date.fromisoformat(row["nav_date" if nav else "date"])
        if day in result or day >= today or (row.get("ann_date") and date.fromisoformat(row["ann_date"]) >= today):
            raise ValueError("CHIP_SERIES_DATE_INVALID")
        result[day] = _num(row["adj_nav" if nav else "level"], positive=True)
    return result


def _drawdown(curve, days):
    peak = start = end = days[0]
    loss = _ZERO
    for day in days[1:]:
        if curve[day] > curve[peak]:
            peak = day
        current = 100 * (1 - curve[day] / curve[peak])
        if current > loss:
            loss, start, end = current, peak, day
    return loss, start, end


def _risk(refs, get, today, days, gaps):
    if refs is None:
        gaps["CHIP_ALIGNED_RISK"] = "缺同窗复权净值与华夏逐日合同基准，不能用裸指数、单位净值或月评排名替代。"
        return None
    fund = _series(get(refs["fund"]), "FUND_NAV", today)
    bench = _series(get(refs["benchmark"]), "CONTRACT_BENCHMARK", today)
    dates = sorted(fund)
    if len(dates) < 2 or fund.keys() != bench.keys():
        raise ValueError("CHIP_SERIES_NOT_ALIGNED")
    # 缺失交易日会把多日涨跌误记为单日偏离。未知日历范围仍可按样本报告最大回撤。
    known = [d for d in days if dates[0] <= d <= dates[-1]]
    if days and dates[0] >= days[0] and dates[-1] <= days[-1] and dates != known:
        raise ValueError("CHIP_SERIES_MISSING_SESSION")
    if dates != known:
        gaps["CHIP_RISK_CALENDAR"] = "估值日历未覆盖整个样本，下跌日偏离只取已核连续估值日。"
    return aligned_risk(fund, bench, known, gaps)


def aligned_risk(fund, bench, known, gaps):
    """供已按相同交易日、币种和合同版本核实的净值与基准序列共同使用。"""
    dates = sorted(fund)
    if len(dates) < 2 or fund.keys() != bench.keys():
        raise ValueError("CHIP_SERIES_NOT_ALIGNED")
    f, f0, f1 = _drawdown(fund, dates)
    b, b0, b1 = _drawdown(bench, dates)
    pairs = set(zip(known, known[1:], strict=False))
    deviations = [
        (fund[d] / fund[p] - bench[d] / bench[p]) * 100
        for p, d in zip(dates, dates[1:], strict=False) if (p, d) in pairs and bench[d] < bench[p]
    ]
    if not deviations:
        gaps["CHIP_DOWNSIDE_SAMPLE"] = "同窗内无可核实的基准下跌日，偏离不能填零。"
    return {
        "start": str(dates[0]), "end": str(dates[-1]), "observations": len(dates),
        "fund_drawdown_pct": _pct(f), "fund_peak": str(f0), "fund_trough": str(f1),
        "benchmark_drawdown_pct": _pct(b), "benchmark_peak": str(b0), "benchmark_trough": str(b1),
        "max_drawdown_difference_pp": _pct(f - b),
        # 两次最大回撤的端点可能不同。额外损失必须比较相同的起止日，正数表示基金跌得更多。
        "extra_loss_during_benchmark_drawdown_pp": (
            _pct(100 * (bench[b1] / bench[b0] - fund[b1] / fund[b0])) if b else None),
        "benchmark_down_days": len(deviations),
        "down_day_mean_deviation_pp": _pct(sum(deviations) / len(deviations)) if deviations else None,
        "down_day_mean_absolute_deviation_pp": (
            _pct(sum(map(abs, deviations)) / len(deviations)) if deviations else None),
        "basis": "同窗复权净值与合同基准。偏离为基金减基准，额外损失为基准减基金，均为百分点。",
    }


def _breadth(companies, session, get, gaps):
    prices, missing = {}, []
    for code, company in companies.items():
        quote = company.get("quote") or {}
        if session is None or not quote.get("source_ref") or quote.get("date") != str(session):
            missing.append(code)
            continue
        doc = get(quote["source_ref"])
        rows = json.loads(doc["body"])
        matches = [r for r in (rows if isinstance(rows, list) else [rows])
                   if r.get("ts_code") == code and date.fromisoformat(r["trade_date"]) == session]
        if doc["kind"] != "MARKET_DATA" or len(matches) != 1:
            raise ValueError("CHIP_QUOTE_IDENTITY_MISMATCH")
        close, prior = (_num(matches[0][field], positive=True) for field in ("close", "pre_close"))
        if close != _num(quote["close"]) or prior != _num(quote["previous_close"]):
            raise ValueError("CHIP_QUOTE_VALUES_CHANGED")
        prices[code] = (close / prior - 1) * 100
    if missing or not prices:
        gaps["CHIP_BREADTH_COVERAGE"] = "缺同日可核收盘的股票单列，不用旧行情、默认零涨跌或缺价股票参与分母。"
    up, down = sum(p > 0 for p in prices.values()), sum(p < 0 for p in prices.values())
    size = len(prices)
    return prices, {
        "date": str(session) if session else None, "universe": "披露股票样本，不代表全行业或实时仓位",
        "observed": size, "total": len(companies), "missing": sorted(missing), "up": up, "down": down,
        "flat": size - up - down, "up_pct": _pct(Decimal(up * 100) / size) if size else None,
        "down_pct": _pct(Decimal(down * 100) / size) if size else None,
    }


def _report(doc, cutoff):
    if doc.get("kind") not in {"REPORT", "FUND_REPORT"} or not public_by_cutoff(doc, cutoff):
        return None
    body = doc["body"]
    head = re.sub(r"\s+", "", body[:650])
    day = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", head)
    if not day or "华夏国证半导体芯片" not in head:
        return None
    code = CODE if "联接基金" in head else ETF
    period = date(*map(int, day.groups()))
    if code not in body or period > cutoff.date():
        return None
    return code, period


def _positions(doc, own):
    """只认披露表内的代码和净资产权重。缺层不能按零持仓相加。"""
    body = doc["body"]
    marker = re.search(r"前十名股票投资明细|所有股票投资明细", body)
    if not marker:
        return {}, None
    table = body[marker.end():][:3500]
    rows = re.findall(r"(?m)^[ \t]*(\d{1,2})[ \t]+(\d{6})[ \t]+[^\n]*?[\d,]+\.\d{2}[ \t]+(\d+\.\d+)[ \t]*\r?$", table)
    selected = {}
    for rank, code, weight in rows:
        if int(rank) != len(selected) + 1 or code in selected or len(selected) == 10:
            break
        selected[code] = _num(weight)
    share = None
    if own and (section := re.search(r"投资目标基金明细", body)):
        m = re.search(r"[\d,]+\.\d{2}[ \t]+(\d+\.\d+)[ \t]*\r?$", body[section.end():][:560], re.M)
        share = _num(m[1], positive=True) if m else None
    if any(v > 100 for v in selected.values()) or (share is not None and share > 100):
        raise ValueError("CHIP_PORTFOLIO_WEIGHT_INVALID")
    return selected, share


def _portfolio(spec, docs, cutoff, companies, get, gaps):
    reports = {}
    for ref, doc in docs.items():
        if key := _report(doc, cutoff):
            reports.setdefault(key, []).append(ref)
    latest = max((period for _, period in reports), default=None)
    if spec is not None:
        latest_explicit = date.fromisoformat(spec["as_of"])
        if latest != latest_explicit:
            raise ValueError("CHIP_PORTFOLIO_PERIOD_CHANGED")
    result = []
    selected = []
    for code, field in ((CODE, "fund_ref"), (ETF, "etf_ref")):
        available = reports.get((code, latest), [])
        if spec is not None:
            if spec[field] not in available:
                raise ValueError("CHIP_PORTFOLIO_REPORT_MISMATCH")
            available = [spec[field]]
        # 同期多份原文兼容排版差异。只采用能完整提取的表格，拒绝不一致版本。
        candidates = {}
        for ref in available:
            weights, share = _positions(docs[ref], code == CODE)
            if weights and (code != CODE or share is not None):
                candidates.setdefault((tuple(weights.items()), share), ref)
        if len(candidates) > 1:
            raise ValueError("CHIP_PORTFOLIO_REPORT_CONFLICT")
        if not candidates:
            if spec is not None:
                raise ValueError("CHIP_PORTFOLIO_UNREADABLE")
            gaps["CHIP_PORTFOLIO"] = "最新同季联接与目标基金报告不全或持仓表未读出，不沿用旧仓位推算前十。"
            return None, None, []
        ((positions, share), ref), = candidates.items()
        get(ref)
        selected.append((dict(positions), share))
    (direct, share), (underlying, _) = selected
    symbols = {code.split(".")[0]: code for code in companies}
    for ticker in direct.keys() | underlying.keys():
        code = symbols.get(ticker)
        if not code or ticker not in direct or ticker not in underlying:
            gaps["CHIP_EXPOSURE_INCOMPLETE"] = "两层披露或行情名单未完全匹配，未知部分不补零。"
            continue
        weight = direct[ticker] + share * underlying[ticker] / 100
        result.append((code, weight, direct[ticker], underlying[ticker]))
    if spec is not None:
        if "target_pct" in spec and _num(spec["target_pct"]) != share:
            raise ValueError("CHIP_PORTFOLIO_SHARE_CHANGED")
        if "holdings" in spec:
            supplied = {r["code"]: (_num(r["direct_pct"]), _num(r["etf_pct"])) for r in spec["holdings"]}
            expected = {c: (own, etf) for c, _, own, etf in result}
            if len(supplied) != len(spec["holdings"]) or supplied != expected:
                raise ValueError("CHIP_PORTFOLIO_HOLDINGS_CHANGED")
    if sum(r[1] for r in result) > 100:
        raise ValueError("CHIP_PORTFOLIO_WEIGHT_INVALID")
    return latest, share, sorted(result, key=lambda r: (-r[1], r[0]))[:10]


def _contribution(portfolio, prices, breadth, companies, gaps):
    day, share, positions = portfolio
    rows, covered, total = [], _ZERO, _ZERO
    for code, weight, own, etf in positions:
        change = prices.get(code)
        if change is not None:
            total += weight * change / 100
            covered += weight
        rows.append({"code": code, "weight_pct": _pct(weight), "direct_pct": _pct(own),
                     "etf_pct": _pct(etf), "lookthrough_pct": _pct(weight - own), "change_pct": _pct(change),
                     "source_ref": companies[code]["quote"]["source_ref"] if change is not None else None,
                     "contribution_pp": _pct(weight * change / 100) if change is not None else None})
    incomplete = (not rows or len(rows) < 10 or any(r["change_pct"] is None for r in rows)
                  or "CHIP_EXPOSURE_INCOMPLETE" in gaps)
    if incomplete:
        gaps["CHIP_TOP_TEN_COVERAGE"] = "只计算两层同季披露且报价齐全的股票，缺口另查。"
    up_major, down_major = 2 * breadth["up"] > breadth["observed"], 2 * breadth["down"] > breadth["observed"]
    divergent = None if incomplete or not breadth["observed"] else bool(
        (total > 0 and down_major) or (total < 0 and up_major))
    leader = prices.get(positions[0][0]) if positions else None
    leader_diverges = None if incomplete or leader is None else bool(
        (leader > 0 and down_major) or (leader < 0 and up_major))
    return {"as_of": str(day) if day else None, "target_fund_pct": _pct(share), "rows": rows,
            "leader_diverges_from_observed_majority": leader_diverges,
            "priced_weight_pct": _pct(covered), "contribution_pp": _pct(total) if rows and covered else None,
            "diverges_from_observed_majority": divergent, "basis": "按披露权重估算的价格贡献，不是实际基金回报。"}


def _operations(spec, get, symbols, sessions, gaps):
    rows, by_name, flow = [], {}, None
    if "flow_ref" in spec:
        doc = get(spec["flow_ref"])
        if doc["kind"] != "ETF_SHARES":
            raise ValueError("CHIP_FLOW_SOURCE_REQUIRED")
        history = {}
        for row in _rows(doc):
            day = date.fromisoformat(row["trade_date"])
            if (row["ts_code"] != "159995.SZ" or day in history or not sessions or day > sessions[-1]):
                raise ValueError("CHIP_FLOW_IDENTITY_INVALID")
            history[day] = _num(row["fd_share"], positive=True)
        if len(sessions) >= 2 and all(day in history for day in sessions[-2:]):
            start, end = sessions[-2:]
            delta = (history[end] / history[start] - 1) * 100
            flow = {"date": str(end), "previous": str(start), "share_change_pct": _pct(delta),
                    "trend": "UP" if delta > 0 else "DOWN" if delta < 0 else "FLAT",
                    "basis": "目标基金份额变化仅作申赎线索，不当作成交资金或经营改善。"}
    if not flow:
        gaps["CHIP_FLOW"] = "缺少目标基金相邻交易日已公布的份额变化。"
    for row in spec.get("evidence", []):
        code, stage, trend, quote = (row[k] for k in ("code", "stage", "trend", "quote"))
        doc = get(row["ref"])
        if (code not in symbols or stage not in STAGES or stage in by_name.get(code, {})
                or trend not in {"UP", "DOWN", "FLAT", "UNKNOWN"} or not isinstance(quote, str)
                or not quote.strip() or quote not in doc["body"]):
            raise ValueError("CHIP_OPERATIONS_EVIDENCE_INVALID")
        if stage == "POLICY":
            if doc["kind"] not in {"POLICY", "POLICY_TEXT", "OFFICIAL_POLICY"}:
                raise ValueError("CHIP_POLICY_DOCUMENT_REQUIRED")
        elif (doc["kind"] not in {"COMPANY_ANNOUNCEMENT", "ISSUER_FINANCIAL", "COMPANY_FINANCIAL", "FINANCIAL_DATA"}
              or code[:6] not in doc["body"] and code not in doc.get("codes", [])):
            raise ValueError("CHIP_ISSUER_DOCUMENT_REQUIRED")
        by_name.setdefault(code, {})[stage] = trend
        rows.append({"code": code, "stage": stage, "trend": trend, "ref": row["ref"], "quote": quote})
    aligned = {}
    for code, stages in by_name.items():
        profit, cash = stages.get("PROFIT"), stages.get("CASH")
        realized = profit if profit == cash and profit in {"UP", "DOWN", "FLAT"} else None
        aligned[code] = {
            "profit_cash_direction": realized,
            "share_change_consistent": flow["trend"] == realized if flow and realized else None,
            "order_profit_cash_all_up": all(stages[s] == "UP" for s in ("ORDER", "PROFIT", "CASH"))
            if {"ORDER", "PROFIT", "CASH"} <= stages.keys() and "UNKNOWN" not in stages.values() else None,
            "unknown": sorted(s for s in STAGES if stages.get(s, "UNKNOWN") == "UNKNOWN"),
        }
    if not any(not v["unknown"] for v in aligned.values()):
        gaps["CHIP_OPERATIONS"] = "未核到同一公司政策、订单、利润及现金证据，不能仅凭资金或政策推断经营兑现。"
    return {"flow": flow, "evidence": rows, "by_company": aligned,
            "basis": "趋势为逐条原文的审阅判断，同向只表示同时出现，不能据此认定政策导致利润增长。"}


def analyze(data, cutoff, *, analysis=None):
    """输入只取本轮冻结材料。缺项返回稳定原因码，显式错证据直接退回。"""
    if data.get("fund_code") != CODE or cutoff.tzinfo is None:
        raise ValueError("CHIP_ANALYSIS_IDENTITY_INVALID")
    cutoff = cutoff.astimezone(ZONE)
    inputs = (data.get("daily_analysis_inputs") or {}) if analysis is None else analysis
    docs = {d["id"]: d for d in data["documents"]}
    used, gaps = set(), {}

    def get(ref):
        if ref not in docs:
            raise ValueError("CHIP_SOURCE_UNKNOWN")
        used.add(ref)
        return docs[ref]

    companies = {r["code"]: r for r in data.get("companies", [])}
    if (len(companies) != len(data.get("companies", []))
            or any(not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", c) for c in companies)):
        raise ValueError("CHIP_COMPANY_IDENTITY_INVALID")
    days, _ = calendar()
    today = cutoff.date()
    sessions = [d for d in days if d < today] if days and days[0] <= today <= days[-1] else []
    risk = _risk(inputs.get("risk_refs"), get, today, days, gaps)
    prices, breadth = _breadth(companies, sessions[-1] if sessions else None, get, gaps)
    portfolio = _portfolio(inputs.get("portfolio"), docs, cutoff, companies, get, gaps)
    breadth["sample_report_end"] = (data.get("report") or {}).get("endDate")
    top = _contribution(portfolio, prices, breadth, companies, gaps)
    operations = _operations(inputs.get("operations", {}), get, companies, sessions, gaps)
    if used:
        validate_reading_evidence(data, [{"kind": "DOCUMENT", "ref": ref} for ref in sorted(used)], cutoff)
    return {"risk": risk, "breadth": breadth, "top_ten": top, "operations": operations,
            "gaps": sorted(gaps), "gap_details": gaps, "source_refs": sorted(used)}
