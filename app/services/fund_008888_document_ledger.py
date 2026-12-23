"""公告按来源和编号登记。首见、查变、原件、复算分别计时，目录永远不是正文。"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from time import monotonic

from app.integrations.public_fund_reports import report_period
from app.services.direction_1d_protocol import digest

FUNDS = ("008888", "159995")
LIMIT = 6
ISSUES = (TypeError, ValueError, KeyError, ArithmeticError)
PRIORITY = ("FUND_REPORT", "COMPANY_REPORT", "ORDER", "TERMS", "POLICY", "NOTICE")
POLICY_SCOPE = re.compile(
    r"半导体|芯片|集成电路|光刻|晶圆|先进封装|存储器|人工智能|算力|出口管制|实体清单|"
    r"semiconductor|integrated circuits?|advanced computing|lithography|entity list|microelectronics", re.I
)


def _key(row):
    return digest([row["source"], row.get("section", row["entity"]), row["doc_id"]])


def observe(state, page, at, changes):
    """查完整页，包括老报告的新更正。首次仅建近期基线，保留第一批报告，不能宣称历史连续。"""
    group = page["group"]
    source, subject = group.split(":")
    position = state["sources"].setdefault(group, {})
    initial = not position.get("anchors")
    if page["page"] == 1:
        position["outside_scope"] = 0
    today = at.date()
    for row in page["rows"]:
        if (row["source"] != source or row["entity"] != ("POLICY" if row["kind"] == "POLICY" else subject)
                or (row["kind"] == "POLICY" and row.get("section") != subject)
                or not row["doc_id"] or row["kind"] not in PRIORITY):
            raise ValueError("DOCUMENT_CATALOG_BINDING")
        if row.get("published_at"):
            published = datetime.fromisoformat(row["published_at"])
            if published.tzinfo is None or published > at:
                continue
        day = date.fromisoformat(row["published_on"]) if row.get("published_on") else None
        if day and day > today and not row.get("published_at"):
            continue
        key = _key(row)
        prior = state["entries"].get(key)
        if (not prior and row["kind"] == "POLICY" and not POLICY_SCOPE.search(row["title"])
                and not any(s.get("name") and s["name"] in row["title"] for s in state["book"]["top10"])):
            position["outside_scope"] += 1
            continue
        if prior and prior["row"] == row:
            continue
        # 下一轮仍会读到相同的老条目。不能因为已有分页定位就将它们当作当天新增。
        if not prior and day and day < today - timedelta(days=30):
            if row["kind"] not in PRIORITY[:2] or day < today - timedelta(days=185):
                continue
        # 同一来源编号的标题/日期漂移需要查版本，不能套用上次正文。
        changed = bool(prior or row["revision"])
        ambiguous = prior and (not row.get("version") or row["version"] == prior["row"].get("version"))
        entry = dict(row=row, group=group, observed_at=at.isoformat(), page_hash=page.get("response_sha256"),
                     first_seen=prior["first_seen"] if prior else at.isoformat(), attempts=0, new_listing=not initial,
                     status="REVIEW" if ambiguous else "MISSING",
                     reason="VERSION_UNCONFIRMED" if ambiguous else "NEED_ORIGINAL",
                     previous=digest(prior) if prior else None)
        state["entries"][key] = entry
        changes[key] = "baseline" if initial and not prior else ("revised" if changed else "new")
    if page["page"] == 1:
        position["candidate"] = [r["doc_id"] for r in page["rows"][:3]]
    position.update(at=at.isoformat(), status=page["status"], page=page["page"],
                    reason=page.get("reason"), coverage=page.get("coverage"), response=page.get("response_sha256"))
    if not page["more"]:
        if page["status"] == "OK" or (initial and page.get("coverage") == "INITIAL_SAMPLE"):
            if position.get("candidate"):
                position["anchors"] = position["candidate"]
        position.pop("candidate", None)
        if page["status"] == "OK":
            position["complete_at"] = at.isoformat()


def _due(item, at, license_id):
    if item["reason"] == "VERSION_UNCONFIRMED":
        return False
    if item.get("license") != license_id:
        return True
    when = item.get("retry_at")
    return item["status"] == "MISSING" or (when and datetime.fromisoformat(when) <= at)


def process_due(state, changes, *, clock, guard, deadline, permits, license_id, process):
    """同一条目不因巡检重复而重下。授权变化才重新检查受限项，临时性错误有限重试。"""
    entries = state["entries"]
    at = clock()
    queue = [k for k, item in entries.items() if item["group"] in state["sources"] and _due(item, at, license_id)]
    queue.sort(key=lambda k: entries[k]["row"].get("published_on") or "", reverse=True)
    queue.sort(key=lambda k: (not entries[k]["row"]["revision"], PRIORITY.index(entries[k]["row"]["kind"])))
    issued = 0
    for key in queue:
        item = entries[key]
        row = item["row"]
        allowed = permits(row)
        if allowed and (monotonic() + 1 >= deadline or issued >= LIMIT):
            # 一次最多实际处理六件。未开始的授权复核也必须在下轮继续。
            continue
        if item.get("license") != license_id:
            item.update(attempts=0, license=license_id)
        if not allowed:
            result = dict(status="RESTRICTED", reason="NO_DOCUMENT_GRANT")
        else:
            guard()
            issued += 1
            item["attempts"] += 1
            try:
                result = process(row, deadline=deadline, guard=guard, authorize=permits)
            except TimeoutError:
                result = dict(status="ERROR", reason="TIME_BUDGET")
        checked = clock()
        status = result["status"]
        item.update(status=status, reason=result.get("reason", status), checked_at=checked.isoformat(),
                    retry_at=None, result=result)
        if status == "ERROR" and item["attempts"] < 2:
            item["retry_at"] = (checked + timedelta(minutes=30)).isoformat()
        elif status in ("REVIEW", "DOWNLOADED") and item["attempts"] < 2 and result.get("receipt"):
            item["retry_at"] = (checked + timedelta(days=1)).isoformat()
        changes.setdefault(key, "updated")
    return issued


def _facts(entry):
    return entry["result"]["facts"]


def _weights(facts):
    rows = facts["holdings"]
    stocks = {row["stockCode"]: row for row in rows}
    if (len(stocks) != len(rows) or len(stocks) < 10
            or (len(stocks) != 10 and not facts.get("full_disclosure"))
            or not all(re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ|[489][0-9]{5}\.BJ)", symbol)
                       and row["stockName"].strip() and 0 < Decimal(str(row["weightPct"])) <= 100
                       for symbol, row in stocks.items())):
        raise ValueError("INVALID_DISCLOSURE")
    values = {s: Decimal(str(r["weightPct"])) for s, r in stocks.items()}
    if sum(values.values()) > 100:
        raise ValueError("INVALID_WEIGHT")
    return stocks, values


def combine(pair):
    """只在两层持仓可以逐股核对时换季，绝不把未披露仓位当成零。"""
    direct, etf = (pair[c] for c in FUNDS)
    a, b = _facts(direct), _facts(etf)
    period = date.fromisoformat(a["period"])
    if (a["period"] != b["period"] or _family(direct) != _family(etf)
            or (period.month, period.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or a.get("target") != FUNDS[1]):
        raise ValueError("REPORT_PERIOD_OR_TARGET")
    share = Decimal(str(a["target_fund_pct"]))
    left, own = _weights(a)
    right, parts = _weights(b)
    if not 0 < share <= 100 or sum(own.values()) + share > 100:
        raise ValueError("INVALID_ETF_SHARE")
    if left.keys() != right.keys() and not (a.get("full_disclosure") and b.get("full_disclosure")):
        raise ValueError("UNMATCHED_TOP10")
    rows = []
    for code in left.keys() | right.keys():
        if code in left and code in right and left[code]["stockName"] != right[code]["stockName"]:
            raise ValueError("COMPANY_CHANGED")
        weight = own.get(code, Decimal(0))
        part = parts.get(code, Decimal(0))
        via = share * part / 100
        rows.append(dict(code=code, name=(left.get(code) or right[code])["stockName"], direct_pct=str(weight),
                         etf_pct=str(part), via_etf_pct=str(via), combined_pct=str(weight + via)))
    rows.sort(key=lambda r: (-Decimal(r["combined_pct"]), r["code"]))
    # 完整披露可能列出少量北交所股票。未进入前十时无需扩展行情范围。
    if any(r["code"].endswith(".BJ") for r in rows[:10]):
        raise ValueError("UNSUPPORTED_TOP10_MARKET")
    total = sum(Decimal(r["combined_pct"]) for r in rows[:10])
    reports = {}
    for code, entry in pair.items():
        row = entry["row"]
        receipt = entry["result"]["receipt"]
        if (entry["status"] != "VERIFIED" or row["entity"] != code or _facts(entry)["entity"] != code
                or _facts(entry)["kind"] != "FUND_REPORT" or _facts(entry)["doc_id"] != row["doc_id"]
                or period >= date.fromisoformat(row["published_on"]) or row["period"] != str(period)):
            raise ValueError("WRONG_DISCLOSURE")
        reports[code] = dict(version=receipt["sha256"], published_on=row["published_on"], url=row["url"],
                             received_at=receipt["received_at"])
        if receipt.get("storage") == "registered":
            reports[code]["registered"] = True
    return dict(as_of=str(period), basis="DISCLOSED_ONLY", target=FUNDS[1], target_fund_pct=str(share),
                top10=rows[:10], covered_pct=str(total), uncovered_pct=str(100-total),
                both_layers_complete=a.get("full_disclosure") is True and b.get("full_disclosure") is True,
                full_portfolio=False, reports=reports)


def _family(item):
    title = re.sub(r"(?:更正|修订)公告", "", item["row"]["title"])
    return (report_period(title) or (None, None))[1]


def latest_report(items):
    """更正通知本身不一定是更正后的全文。同日冲突不按任意文件顺序取最后一条。"""
    period = max((r["row"]["period"] or "" for r in items), default="")
    if not period:
        return None
    pool = [r for r in items if r["row"]["period"] == period]
    # 二季报与中报、四季报与年报分别共用期末日。后披露的完整报告不能误作同版冲突。
    if pool[0]["row"]["kind"] == "FUND_REPORT":
        full = [r for r in pool if _family(r) in ("HALF", "ANNUAL")]
        if full and len(full) != len(pool):
            others = [r for r in pool if r not in full]
            if (any(_family(r) != "QUARTER" or not r["row"]["published_on"] for r in others)
                    or not all(r["row"]["published_on"] for r in full)
                    or max(r["row"]["published_on"] for r in others) >= max(r["row"]["published_on"] for r in full)):
                return None
            pool = full
    if len(pool) == 1:
        return pool[0]
    revisions = [r for r in pool if r["row"]["revision"]]
    if not revisions or any(not r["row"].get("published_on") for r in pool):
        return None
    latest = max(r["row"]["published_on"] for r in pool)
    current = [r for r in pool if r["row"]["published_on"] == latest]
    return current[0] if len(current) == 1 and current[0]["row"]["revision"] else None


def portfolio(state, base, verify):
    """同季双报告原件重新读回后，才改变后台跟踪范围。疑似更正只作提醒，不能更改旧批。"""
    old = state.get("book") or base
    groups = {c: [] for c in FUNDS}
    for item in state["entries"].values():
        row = item["row"]
        if row["kind"] != "FUND_REPORT" or row["entity"] not in groups:
            continue
        if not row["period"] and row["revision"]:
            return old, "REVISION_PENDING"
        # 首批已核报告由原有严格路径读取。相同季只有新版本或显式修订才能替换。
        if row["period"] and row["period"] >= base["as_of"]:
            groups[row["entity"]].append(item)
    if not any(r["row"]["period"] > base["as_of"] or r["row"]["revision"] or r.get("previous")
               or r.get("new_listing")
               for items in groups.values() for r in items):
        return base, "CURRENT"
    pair = {c: latest_report(items) for c, items in groups.items()}
    try:
        for entry in pair.values():
            if not entry or entry["status"] != "VERIFIED" or not verify(entry):
                return old, "PAIR_PENDING"
        book = combine(pair)
        if book["as_of"] < old["as_of"]:
            return old, "PAIR_PENDING"
        return book, "CURRENT"
    except ISSUES:
        return old, "PAIR_CONFLICT"


def _finance(entries, active):
    from app.services.fund_008888_operations_watch import _metrics, _quarter

    statements = {}
    for period in {item["row"]["period"] for item in entries if item["row"]["period"]}:
        entry = latest_report([e for e in entries if e["row"]["period"] == period])
        if not entry or entry not in active:
            continue
        facts = _facts(entry)
        if facts["period"] != period or not facts.get("flows"):
            continue
        statements[period] = dict(start=period[:4] + "-01-01", end=period, flows=facts["flows"])
    if (not statements or max(statements) != max(item["row"]["period"] or "" for item in entries)
            or any(not item["row"]["period"] and item["row"]["revision"] for item in entries)):
        return {}
    period = max(statements)
    last = date.fromisoformat(period)
    latest = statements[period]
    quarter = _metrics(latest["flows"], date(last.year, 1, 1), last) if last.month == 3 else None
    if last.month in (6, 9, 12):
        prior = (date(last.year, last.month - 2, 1) - timedelta(days=1)).isoformat()
        if prior in statements:
            quarter = _quarter(latest, statements[prior])
    def profit(day, field):
        flow = statements.get(day, {}).get("flows", {}).get("netProfit", {})
        return Decimal(flow[field]) if flow.get(field) is not None else None
    annual = profit(f"{last.year-1}-12-31", "current_cny")
    ytd, prior_ytd = profit(period, "current_cny"), profit(period, "previous_cny")
    trailing = ytd if last.month == 12 else None
    if last.month != 12 and None not in (annual, ytd, prior_ytd):
        trailing = annual + ytd - prior_ytd
    return dict(period=period, quarter=quarter, cumulative=_metrics(latest["flows"], date(last.year, 1, 1), last),
                trailing_profit_cny=str(trailing) if trailing is not None else None)


def recalculate(state, changes, verify):
    """只复算有新原件、撤销或修订的公司，逐份保留订单证据，不跨公告猜测金额或回款。"""
    for entity in {state["entries"][k]["row"]["entity"] for k in changes
                   if state["entries"][k]["row"]["kind"] in ("COMPANY_REPORT", "ORDER")
                   or state["entries"][k].get("previous")}:
        if entity in (*FUNDS, "POLICY"):
            continue
        rows = [entry for entry in state["entries"].values() if entry["row"]["entity"] == entity
                and entry["row"]["kind"] in ("COMPANY_REPORT", "ORDER")]
        if not rows:
            state["derived"].pop(entity, None)
            continue
        try:
            active = [item for item in rows if item["status"] == "VERIFIED" and verify(item)]
            reports = [e for e in rows if e["row"]["kind"] == "COMPANY_REPORT"]
            orders = [e for e in rows if e["row"]["kind"] == "ORDER"]
            result = dict(financials={}, orders={}, evidence_eligible=False)
            if reports:
                result["financials"] = _finance(reports, active)
            if not any(e["row"]["revision"] or e.get("previous") for e in orders):
                result["orders"] = {e["result"]["receipt"]["sha256"]: _facts(e)["stages"]
                                    for e in orders if e in active and _facts(e).get("stages")}
            result["pending"] = len(rows) - len(active)
        except ISSUES:
            result = dict(status="REVIEW", evidence_eligible=False)
        state["derived"][entity] = result
