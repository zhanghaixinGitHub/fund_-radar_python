"""008888 本地演练。复核已签收的两层持仓和收盘，按可见财报试算估值区间。"""

import re
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from hashlib import sha256
from pathlib import Path

from app.services import fund_008888_collection_replay as replay
from app.services import fund_008888_exposure as exposure
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import trading_day
from app.services.fund_008888_exposure import CODE, ETF, INVALID, Q3, _check, _text
from app.services.fund_daily_budget import runtime_deadline
from app.services.fund_daily_guard import supplement_deadline
from app.services.fund_exposure_common import PROJECT, read
from app.services.shared_extraction import PDF_LOCK

FY = "2025-12-31"
METRICS = ("pe_static", "pe_ttm", "pb")
HALF_STEP = Decimal("0.005")


def _number(value):
    result = Decimal(str(value).replace(",", ""))
    _check(result.is_finite(), "NON_FINITE")
    return result


def _range(values):
    # 向外取整，避免把范围边界误写成一个更窄的区间。
    return [str(x.quantize(Decimal("0.01"), rounding=mode))
            for x, mode in zip(values, (ROUND_FLOOR, ROUND_CEILING), strict=True)]


def _session(directory, binding, cutoff, as_of):
    root = directory.parent / "daily-recovery/funds" / CODE
    path = root / "armed.json"
    ticket = read(path) if path.is_file() else {}
    if ticket.get("enabled") is True and ticket.get("day") == binding["day"]:
        marker = read(root / "active-session.json")
        _check(ticket["identity"] == binding and ticket["run_dir"] == str(directory)
               and ticket["fund_code"] == CODE and ticket["thread_id"]
               and all(marker[k] == ticket[k] for k in ("thread_id", "enabled", "armed_at", "day", "fund_code")),
               "LIVE_BINDING")
        armed = replay._time(ticket["armed_at"])
        end = min(runtime_deadline(ticket), replay._time(binding["window"]["deadline_at"]))
        collection_end = supplement_deadline(ticket) or armed + timedelta(minutes=30)
        _check(cutoff <= armed <= as_of <= end, "LIVE_TIME")
        return armed, end, min(collection_end, as_of), ticket
    quality = read(root / "reports" / binding["day"] / "execution-quality.json")
    armed, end = replay._time(quality["armed_at"]), replay._time(quality["deadline_at"])
    _check(quality["binding_hash"] == digest(binding) and quality["fund_code"] == CODE
           and quality["day"] == binding["day"] and replay._time(quality["planned_at"]) == cutoff <= armed
           and armed <= as_of <= end <= min(armed + timedelta(minutes=120),
                                             replay._time(binding["window"]["deadline_at"])), "BINDING")
    return armed, end, min(armed + timedelta(minutes=30), as_of), None


def _current(directory, binding, tasks, ticket, armed, end, limit):
    """运行中的首份签收无需旧版目录。只认本轮派工、合并、签收和现行清单完全一致的回执。"""
    control = read(directory / "commander.json")
    receipt = read(directory / "worker-receipts" / f"{CODE}.json")
    ledger = read(directory / "supplement-funds" / f"{CODE}.json")
    token = replay.receipt_id(receipt)
    saved, order = control["accepted_receipts"][token], receipt["dispatch"]
    sequence, assignment = order["sequence"], order["assignment_id"]
    _check(control["identity"] == binding == receipt["identity"] and receipt["reviewed_by"]
           and ledger["fund_code"] == receipt["fund_code"] == CODE
           and all(ledger[k] == binding[k] for k in ("day", "job_id", "window"))
           and replay._item_digest(ledger["items"]) == replay._item_digest(receipt["items"]), "LIVE_LEDGER")
    bare = {k: v for k, v in order.items() if k != "assignment_id"}
    events = control["events"]
    _check(type(sequence) is int and 1 <= sequence <= len(events) and order["run_dir"] == str(directory)
           and assignment == digest([binding, ticket["thread_id"], ticket["armed_at"], bare]), "LIVE_ORDER")
    start = events[sequence - 1]
    merge, accept = [r for r in events[sequence:] if r.get("receipt_id") == token
                     and r["action"] in ("MERGE", "ACCEPT")]
    _check([r["action"] for r in (start, merge, accept)] == ["DISPATCH", "MERGE", "ACCEPT"]
           and all(r["fund_code"] == CODE and r["assignment_id"] == assignment for r in (start, merge, accept))
           and saved["assignment_id"] == assignment and saved["worker"] == order["worker"]
           and start["at"] == order["dispatched_at"] and all(start[k] == v for k, v in order.items())
           and saved["accepted_at"] == accept["at"]
           and accept == next(r for r in reversed(events) if r["action"] == "ACCEPT" and r.get("receipt_id")),
           "LIVE_HANDOFF")
    merged, accepted = replay._time(merge["at"]), replay._time(accept["at"])
    rows = replay._index(receipt["items"])
    _check(armed <= replay._time(start["at"]) <= merged <= accepted <= replay._time(order["deadline_at"]) <= end
           and accepted <= limit and rows.keys() == tasks.keys() and all(
               rows[k].get("required_date") == task.get("required_date") for k, task in tasks.items()), "LIVE_SCOPE")
    return dict(accepted=accepted, merged=merged, rows=rows, receipt=token, ledger=digest(ledger))


def _batch(directory, cutoff, as_of):
    _check(directory.parent == PROJECT / ".local-runs", "RUN_PATH")
    state = read(directory / "run.json")
    binding = replay.identity(state)
    day = str(cutoff.date())
    _check(binding["scope"] == [CODE] and binding["day"] == day
           and replay._time(replay.scope_of(state).cutoff) == cutoff, "BATCH")
    armed, end, limit, ticket = _session(directory, binding, cutoff, as_of)
    catalog = read(directory / "supplement-catalog.json")
    _check(all(binding[k] == catalog[k] for k in ("job_id", "window")), "CATALOG")
    tasks = replay._index(catalog["tasks"])
    if ticket:
        snapshot = _current(directory, binding, tasks, ticket, armed, end, limit)
    else:
        history = replay._history(directory, binding, tasks, armed, end)
        snapshot = next((h for h in reversed(history) if h["accepted"] <= limit), None)
    _check(snapshot is not None, "NO_ACCEPTED_RECEIPT")
    trade_day = trading_day(binding["window"], cutoff)

    def observed(field):
        task = tasks[field]
        item = replay._item(directory, task, snapshot, armed, cutoff)
        required = trade_day if field.startswith("CLOSE:") else binding["window"]["base_nav_date"]
        _check(item["state"] == "verified" and replay._time(task["information_cutoff"]) == cutoff
               and item["required_date"] == required, "NOT_VERIFIED")
        return snapshot["rows"][field]["observations"], item["evidence_sha256"]

    return observed, trade_day, dict(receipt_id=snapshot["receipt"], accepted_at=snapshot["accepted"].isoformat(),
                                     ledger_sha256=snapshot["ledger"], evidence_until=limit.isoformat())


def local_review(directory, cutoff, as_of):
    """只读本轮已核的本地资料。保留正式交接原入口，不生成工作回执或签收时间。"""
    from app.services import fund_008888_auto_receipts as auto

    state = read(directory / "run.json")
    groups = (state.get(auto.MARKER) or {}).get("groups", {})
    if "quotes" not in groups:
        return None
    binding = replay.identity(state)
    fresh = state.get("sandbox_008888") == "FRESH_V1"
    _check((fresh or directory.parent == PROJECT / ".local-runs") and binding["scope"] == [CODE]
           and replay._time(replay.scope_of(state).cutoff) == cutoff
           and (str(cutoff.date()) >= auto.FIRST or fresh and str(cutoff.date()) == "2026-12-21"),
           "LOCAL_SCOPE")
    if fresh:
        from app.services.fund_008888_sandbox_identity import bound

        bound(directory, state)
        armed = replay._time(state["created_at"])
        limit = min(armed + timedelta(minutes=30), replay._time(binding["window"]["deadline_at"]), as_of)
        _check(cutoff <= armed <= limit <= replay._time(state["checked_at"]), "FRESH_TIME")
    else:
        armed, _, limit, _ = _session(directory, binding, cutoff, as_of)
    checked = replay._time(groups["quotes"]["at"])
    _check(armed <= checked <= limit, "LOCAL_TIME")
    ledger = read(directory / "supplement-funds" / f"{CODE}.json")
    source = read(directory / "source-rechecks.json")
    _check(all(ledger[k] == binding[k] for k in ("day", "window", "job_id")) and ledger["fund_code"] == CODE
           and source["job_id"] == binding["job_id"] and source["day"] == binding["day"]
           and source["base_nav_date"] == binding["window"]["base_nav_date"]
           and source["items"] == ledger["items"], "LOCAL_LEDGER")
    # 每次只读复核整份清单一次，后续逐股只读取这次通过的对应原件。
    _check(auto.audit(directory, state, ledger["items"]) is not None, "LOCAL_AUDIT")
    day = trading_day(binding["window"], cutoff)
    fields = {}
    for row in ledger["items"]:
        name = row["field"]
        price = name.startswith("CLOSE:")
        if not price and name not in {"MATERIALS", "TARGET:159995"}:
            continue
        group = groups.get("quotes" if price else "disclosures", {})
        if name not in group.get("verified", []):
            continue
        _check(row["auto_receipt"] == auto.VERSION and row["status"] == "REUSED_VERIFIED"
               and row["attempted_at"] == group["at"] and armed <= replay._time(group["at"]) <= limit
               and row["required_date"] == (day if price else binding["window"]["base_nav_date"])
               and replay._time(row["information_cutoff"]) == cutoff, "LOCAL_FIELD")
        fields[name] = row
    summary = dict(basis="LOCAL_ORIGINAL_REVIEW", quote_checked_at=checked.isoformat(),
                   ledger_sha256=digest(ledger), evidence_until=limit.isoformat(), remote_recheck=False)
    return dict(identity=binding, rows=fields, day=day, summary=summary)


def _close(observed, symbol, day, cutoff, local=False):
    obs, version = observed("CLOSE:" + symbol)
    quote, ref = obs["quote"], obs["source"]
    visible = "available_at" if local else "published_at"
    if local:
        _check(ref["visibility_basis"] == "RECEIVED_BY" and ref["available_at"] == ref["received_at"]
               and obs["local_check"]["remote_recheck"] is False and quote["symbol"] == symbol, "LOCAL_TIME")
    if local and symbol == "159995.SZ" and ref["url"] != "https://api.tushare.pro":
        from app.services import fund_008888_free_close as free

        item, raw = free.original(ref["receipt"])
        q = free.request(symbol, day)
        values = free.public.parse(q, raw)
        _check(item["url"] == ref["url"] == q["url"] and item["sha256"] == ref["raw_sha256"] == version
               and ref["raw_path"] == str(free.raw_path(version)) and ref["received_at"] == item["received_at"]
               and ref["receipt"] == obs["local_check"]["first_receipt"]
               and quote["source_ref"] == ref["id"] == f"reference-quote:{symbol}:{version}"
               and replay._time(ref[visible]) < cutoff and quote["date"] == day
               and _number(quote["close"]) == _number(values["close"]) > 0, "QUOTE_BINDING")
        return _number(values["close"]), {k: ref[k] for k in ("url", "raw_path", "raw_sha256", visible, "received_at")}
    _check(ref["raw_sha256"] == version and ref["url"] == "https://api.tushare.pro"
           and quote["source_ref"] == ref["id"] == f"reference-quote:{symbol}:{version}"
           and replay._time(ref[visible]) <= cutoff and quote["date"] == day, "QUOTE_BINDING")
    raw = exposure._raw(ref["raw_path"], version, 1_000_000)
    row, = raw["data"]["items"]
    fields = raw["data"]["fields"]
    item = dict(zip(fields, row, strict=True))
    close = _number(item["close"])
    _check(len(fields) == len(item) and raw["code"] == 0 and not raw["data"]["has_more"]
           and item["ts_code"] == symbol and date.fromisoformat(item["trade_date"]).isoformat() == day
           and close == _number(quote["close"]) > 0, "QUOTE_VALUE")
    return close, {k: ref[k] for k in ("url", "raw_path", "raw_sha256", visible, "received_at")}


def _holdings(observed, cutoff):
    # 两份报告都从这一次回执定位。旧批次的目录与现在的基金快照不会覆盖当时版本。
    reports, periods = {}, set()
    for code, (field, _) in exposure.QUARTER.items():
        info, proof = observed(field)
        ref = info["source"]
        _check(ref["url"] == exposure.BODY_URL and ref["params"] == exposure.announcement_params(ref["article_id"])
               and ref["file"] == f"sources/{ref['sha256']}.json"
               and date.fromisoformat(ref["published_on"]) < cutoff.date(), "BOOK_VERSION")
        raw = exposure._raw(info["raw_path"], ref["sha256"], 512 * 1024)
        data = raw["data"]
        body = data["notice_content"]
        own = code == CODE
        m = re.match(re.escape(ref["title"]) + r"(\d{4})年(\d{1,2})月(\d{1,2})日", _text(body))
        _check(m, "REPORT_HEADER")
        period = date(*map(int, m.groups()))
        _check((period.month, period.day) in {(3, 31), (6, 30), (9, 30), (12, 31)}
               and period < date.fromisoformat(ref["published_on"]), "REPORT_END")
        periods.add(str(period))
        _check(raw["success"] == 1 and data["art_code"] == ref["article_id"] and data["notice_title"] == ref["title"]
               and data["notice_date"][:10] == ref["published_on"] and "基金主代码159995" in _text(body)
               and any(
                   s["stock"] == code and (not own or s["short_name"].endswith("联接C")) for s in data["security"]),
               "BOOK_IDENTITY")
        weights, share = exposure._positions({"body": body}, own)
        _, marker, table = body.partition("前十名股票投资明细")
        pairs = re.findall(r"(?m)^[ \t]*\d{1,2}[ \t]+(\d{6})[ \t]+(\S+)[ \t]+[\d,]+[ \t]+[\d,]+\.\d{2}", table[:3500])
        _check(marker and len(weights) == len(pairs) == 10 and set(weights) == dict(pairs).keys(), "BOOK_ROWS")
        stocks = {key + (".SH" if key.startswith("6") else ".SZ"): name for key, name in pairs}
        reports[code] = dict(code=code, target=share, stocks=stocks, weights={k: weights[k[:6]] for k in stocks},
                             version=ref["sha256"], received_at=ref["received_at"], published_on=ref["published_on"],
                             path=info["raw_path"], evidence_sha256=proof)
    book = exposure._combine(reports[CODE], reports[ETF])
    book["as_of"], = periods
    for code, report in reports.items():
        book["reports"][code].update(path=report["path"], evidence_sha256=report["evidence_sha256"])
    return book


def _annual(report):
    """仅查年报首页及合并利润表相邻页。用已核目录定位，原件金额、单位和列序必须一致。"""
    ref = report["original"]
    raw, receipt = exposure.lookup_original(report["url"], "pdf", 20_000_000, version=report["id"])
    _check(receipt == ref and len(raw) == ref["byte_count"] and sha256(raw).hexdigest() == ref["sha256"],
           "ANNUAL_VERSION")
    proof = report["from"]["netProfit"]
    page = proof["page"]
    with PDF_LOCK, exposure.document_pdfium(raw) as doc:
        def extract(n):
            with closing(doc[n - 1]) as current, closing(current.get_textpage()) as text:
                return _text(text.get_text_bounded())

        _check(len(doc) == report["pages"] and 1 <= page <= len(doc) and "2025年年度报告" in extract(1), "ANNUAL")
        body = "".join(extract(n) for n in range(max(1, page - 3), page + 1))
    _, heading, table = body.rpartition("合并利润表")
    unit = proof["unit"]
    _check(heading and unit in ("元", "千元") and "单位：" + unit in table[:150]
           and "2025年度2024年度" in table[:150], "ANNUAL_UNIT")
    value = _number(report["values"]["netProfit"])
    scale, digits = (1, 2) if unit == "元" else (1000, 0)
    amounts = ""
    for amount in (value, _number(proof["previous"])):
        text = f"{amount / scale:,.{digits}f}"
        _check(_number(text) * scale == amount, "ANNUAL_SCALE")
        amounts += text
    _check(re.search(r"归属于母公司股东的净利润(?:（净亏损以“-”号填列）)?/?" + re.escape(amounts), table),
           "ANNUAL_PROFIT")
    return value


def _share_bounds(text, symbol):
    """股本科目是金额。用三名股东的持股数和披露至两位小数的持股比例交叉约束总股数。"""
    _, title, body = text.partition("持股比例")
    _check(title, "SHARE_TABLE")
    shares, fraction = r"(\d{1,3}(?:,\d{3})+)", r"(\d{1,2}\.\d{2})"
    sz = symbol.endswith(".SZ")
    pattern = r"(?:自然人|法人|其他|未知)" + (fraction + "%" + shares if sz else shares + fraction)
    pairs = re.findall(pattern, body[:950])[:3]
    _check(len(pairs) == 3 and len(set(pairs)) == 3, "SHARE_ROWS")
    counts, lows, highs = [], [], []
    for pair in pairs:
        amount, percent = map(_number, reversed(pair) if sz else pair)
        _check(amount > 0 and HALF_STEP < percent <= 100, "SHARE_VALUE")
        counts.append([int(amount), str(percent)])
        lows.append((amount * 100 / (percent + HALF_STEP)).to_integral_value(rounding=ROUND_CEILING))
        highs.append((amount * 100 / (percent - HALF_STEP)).to_integral_value(rounding=ROUND_FLOOR))
    low, high = max(lows), min(highs)
    _check(high >= low >= sum(n for n, _ in counts), "INCONSISTENT_SHARES")
    # 境外注册公司的股本面值可能不是一元，优先取报告中明确披露的已发行股数。
    if match := re.search(r"截至本报告期末，本公司已发行([\d,]+)股，其中", text):
        actual = _number(match[1])
        _check(low <= actual <= high, "ISSUED_SHARES")
        low = high = actual
    return (low, high), counts


def _book_value(text):
    _, heading, balance = text.partition("合并资产负债表")
    unit = re.search(r"单位：(千?元)", balance[:160])
    _check(heading and unit, "BALANCE_UNIT")
    thousands = unit[1] == "千元"
    amount = r"(-?\d{1,3}(?:,\d{3})+)" if thousands else r"(-?[\d,]+\.\d{2})"
    m = re.search(r"归属于母公司所有者权益(?:（或股东权益）)?合计" + amount, balance)
    _check(m, "PARENT_EQUITY")
    return _number(m[1]) * (1000 if thousands else 1)


def _facts(issuer, stock, cutoff):
    code = stock["code"]
    reports = issuer["sources"][code]["financials"]
    quarter, = [r for r in reports if r["values"]["endDate"] == Q3]
    annual, = [r for r in reports if r["values"]["endDate"] == FY]
    refs = {}
    for report in (annual, quarter):
        ref, catalog = report["original"], report["catalog"]
        exposure._dates(report["published"], ref["received_at"], cutoff)
        exposure._dates(report["published"], catalog["received_at"], cutoff)
        _check(report["values"]["publishedDate"] == report["published"]
               and report["values"]["sourceUrl"] == report["url"], "ISSUER_SOURCE")
        refs[report["values"]["endDate"]] = dict(url=report["url"], sha256=ref["sha256"],
                                                published_on=report["published"], received_at=ref["received_at"],
                                                profit_page=report["from"]["netProfit"]["page"])
    pages, mode = exposure._pdf(quarter)
    refs[Q3]["mode"] = mode
    figures = exposure._figures(quarter, pages, code, stock["name"])
    text = _text("".join(pages))
    bounds, holders = _share_bounds(text, code)
    annual_profit = _annual(annual)
    nine, prior = figures["netProfit"]
    return dict(shares=bounds, holders=holders, annual_profit=annual_profit, ytd=nine, prior_ytd=prior,
                equity=_book_value(text), cash=figures["operatingCashflow"][0]), refs


def _value(facts, stock, close):
    annual = facts["annual_profit"]
    trailing = annual + facts["ytd"] - facts["prior_ytd"]
    shares = facts["shares"]
    caps = [close * n for n in shares]
    result = dict(code=stock["code"], name=stock["name"], weight_pct=stock["combined_pct"], close=str(close),
                  shares=[int(n) for n in shares], holders_shares_pct=facts["holders"], profit_ttm_cny=str(trailing),
                  **{k + "_cny": str(facts[k]) for k in ("annual_profit", "ytd", "prior_ytd", "equity", "cash")})
    yields = {}
    for key, numerator in zip(METRICS, (annual, trailing, facts["equity"]), strict=True):
        result[key] = _range([cap / numerator for cap in caps]) if numerator > 0 else None
        # 合并时按盈利收益率加权，亏损不剔除。单股亏损或负净资产时不展示正倍数。
        yields[key] = sorted(numerator / cap for cap in caps)
    return result, yields


def _aggregate(rows):
    weights = [_number(r["weight_pct"]) for r, _ in rows]
    total = sum(weights, Decimal(0))
    result = dict(count=len(rows), coverage_pct=str(total))
    for key in METRICS:
        bounds = [sum(w * item[key][i] for w, (_, item) in zip(weights, rows, strict=True)) for i in (1, 0)]
        result[key] = _range([total / n for n in bounds]) if total and min(bounds) > 0 else None
    result["negative_operating_cash_weight_pct"] = str(sum(
        w for w, (r, _) in zip(weights, rows, strict=True) if _number(r["cash_cny"]) < 0))
    # 观察合并市盈率对单一公司利润的依赖。仅在其区间下限也高于其他公司上限时指出第一名。
    contributions = [(w * item["pe_ttm"][0], w * item["pe_ttm"][1], row)
                     for w, (row, item) in zip(weights, rows, strict=True)]
    if len(contributions) > 1 and all(lo > 0 for lo, _, _ in contributions):
        contributions.sort(key=lambda x: x[0])
        low, high, stock = contributions.pop()
        if low > max(x[1] for x in contributions):
            others = sum(x[0] for x in contributions), sum(x[1] for x in contributions)
            remaining = total - _number(stock["weight_pct"])
            result["earnings_concentration"] = dict(
                name=stock["name"], weight_pct=stock["weight_pct"],
                share_of_covered_earnings_pct=_range([100 * low / (low + others[1]), 100 * high / (high + others[0])]),
                pe_ttm_without_stock=_range([remaining / others[1], remaining / others[0]]))
    return result


def _etf(directory, observed, day, cutoff, as_of, *, local=False):
    close, quote = _close(observed, ETF + ".SZ", day, cutoff, local)
    root = directory / "worker-evidence" / CODE / "observations"
    ref = read(root / "market-checks.json")["nav-" + ETF]
    seen = replay._time(ref["observed_at"])
    path = Path(ref["path"]).resolve()
    _check(date.fromisoformat(day) <= seen.date() and seen <= as_of and path.parent == root and ref["status"] == 200
           and ref["url"] == "https://www.chinaamc.com/product/fundLishijingzhi.do?fundcode=" + ETF, "NAV_SOURCE")
    raw = path.read_bytes()
    _check(0 < len(raw) == ref["size"] <= 500_000 and ref["sha256"] == sha256(raw).hexdigest(), "NAV_HASH")
    text = raw.decode("utf-8")
    _check(re.search(r'id="fundcode"[^>]*value="159995"', text) and "单位净值" in text, "NAV_IDENTITY")
    nav, = re.findall(re.escape(day) + r"</td>\s*<td><span>([\d.]+)</span></td>", text)
    price = _number(nav)
    _check(price > 0, "NAV_VALUE")
    return dict(day=day, close=str(close), nav=nav, premium_pct=f"{(close / price - 1) * 100:.6f}",
                usable_at_cutoff=seen <= cutoff), dict(etf_quote=quote, etf_nav=ref)


def analyze(directory: Path, cutoff: datetime, as_of: datetime) -> dict:
    """只读接收时限内的原始材料，不读取当时的模型判断，不写入业务验收。"""
    _check(cutoff.tzinfo is not None and as_of.tzinfo is not None and cutoff <= as_of, "TIMEZONE")
    cutoff, as_of, directory = cutoff.astimezone(ZONE), as_of.astimezone(ZONE), Path(directory).resolve()
    verified, gaps, details, brief, sources = [], [], {}, {}, {}
    result = dict(brief=brief, details=details, sources=sources, verified=verified, gaps=gaps,
                  fund_code=CODE, cutoff=cutoff.isoformat(), as_of=as_of.isoformat())
    try:
        local = local_review(directory, cutoff, as_of) if (directory / "run.json").is_file() else None
        if local:
            day, binding = local["day"], local["summary"]

            def observed(field):
                row = local["rows"][field]
                return row["observations"], row["evidence_sha256"]

            brief["verification"] = "本轮本地原件复核，未据此确认正式工作交接或远端查变。"
        else:
            observed, day, binding = _batch(directory, cutoff, as_of)
        sources.update(binding)
    except INVALID:
        gaps.append("BATCH_OR_ACCEPTED_EVIDENCE_UNVERIFIED")
        return result
    try:
        etf, refs = _etf(directory, observed, day, cutoff, replay._time(binding["evidence_until"]), local=bool(local))
        details["etf"] = etf
        sources.update(refs)
        verified.append("ETF_SAME_DATE_COMPARISON")
        if etf["usable_at_cutoff"]:
            brief["etf_premium_pct"] = etf["premium_pct"]
        else:
            gaps.append("ETF_NAV_PUBLICATION_TIME_UNPROVEN")
    except INVALID:
        gaps.append("ETF_NAV_OR_PRICE_UNVERIFIED")
    try:
        book = _holdings(observed, cutoff)
    except INVALID:
        gaps.append("DISCLOSED_HOLDINGS_VERSION_UNVERIFIED")
        return result
    sources["holdings"] = book["reports"]
    details["holdings"] = book["top10"]
    first = book["top10"][0]
    brief.update(trade_day=day, holdings_at=book["as_of"], largest=[first["name"], first["combined_pct"]],
                 top10_pct=book["covered_pct"], outside_top10_pct=book["uncovered_pct"])
    verified.append("DISCLOSED_CONCENTRATION")
    gaps.extend(["POST_REPORT_SHARES_UNVERIFIED", "FULL_PORTFOLIO_AND_SECTOR_VALUATION_UNKNOWN"])
    try:
        issuer = exposure._local(exposure.ISSUERS)
        _check(book["as_of"] == Q3 and digest(issuer) == exposure.ISSUER_REFS and issuer["fundCode"] == CODE
               and issuer["fundReportId"] == book["reports"][CODE]["version"]
               and replay._time(issuer["storage"]["checked_at"]) <= cutoff, "ISSUER_VERSION")
    except INVALID:
        gaps.append("ISSUER_EVIDENCE_UNVERIFIED")
        return result
    sources["issuer_index"] = dict(path=str(exposure.ISSUERS), sha256=digest(issuer),
                                   checked_at=issuer["storage"]["checked_at"])
    values, sources["issuers"] = [], {}
    for stock in book["top10"]:
        code = stock["code"]
        try:
            close, ref = _close(observed, code, day, cutoff, local=bool(local))
            facts, docs = _facts(issuer, stock, cutoff)
            values.append(_value(facts, stock, close))
            sources["issuers"][code] = dict(close=ref, reports=docs)
        except INVALID:
            gaps.append("ISSUER_OR_QUOTE_UNVERIFIED:" + code)
    details["stocks"] = [row for row, _ in values]
    if values:
        verified.append("DISCLOSED_VALUATION_SCENARIO")
        brief["scenario"] = _aggregate(values)
        brief["basis"] = ("按三季末股东比例四舍五入反推股数范围，假设季后股数未变。用当日A股价和披露权重合并，"
                          "静态市盈率用2025年利润，滚动市盈率用截至2026年三季末的近四季利润，市净率用归母净资产。"
                          "仅为覆盖股票的情景值，未核季后股本变化及全行业估值。")
    return result
