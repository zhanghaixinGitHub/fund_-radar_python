"""按 008888 本轮清单只读核价。单日首收和区间观察分开，均不请求远端。"""

import json
import re
from datetime import date, datetime, time
from decimal import Decimal

from app.services import fund_008888_daily_scope as daily
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_source as series
from app.services import fund_008888_supplement_market as market
from app.services import fund_ready_sources_receipts as indices
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_008888_etf_roster import BENCHMARK, INDEX
from app.services.fund_daily_checklist_dates import MARKET_AT_CUTOFF
from app.services.fund_daily_supplements import task_key
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_sources_receipts import Proofs, check, path_for, receipt

TARGET_FIELD = "prediction_target_159995"
FIELDS = {TARGET_FIELD, *("CLOSE:" + s for s in (*daily.INDICES, chip.TARGET))}


def candidate(task):
    """只识别本基金行情任务。证券是否可用还须核对当批冻结名单、来源及首收绑定。"""
    field = task["field"]
    return task["fund_code"] == chip.CODE and (
        field in FIELDS or bool(re.fullmatch(r"CLOSE:(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ)", field)))


def _source(item, kind, values=None, *, path=None):
    checksum = item["sha256"]
    seen = item["received_at"]
    # 查询收件时刻只能证明最迟已可见，不能把 15 点收盘或接口公告日当作精确发布时间。
    doc = dict(id="local-" + item["api"] + ":" + checksum, kind=kind, url=item["url"] if path else chip.URL,
               raw_path=str(path or path_for(checksum)), raw_sha256=checksum, source_hash=checksum,
               receipt=digest(item), available_at=seen, received_at=seen, visibility_basis="RECEIVED_BY")
    if values is not None:
        body = canonical(values)
        doc.update(body=body, body_hash=digest(body), body_scope="VERIFIED_SOURCE_TRANSFORM")
    return doc


def _index(conn, proofs, symbol, day, cutoff, current):
    query = indices.request(symbol, day)
    grant = indices.permission(conn, cutoff)
    # 缺首收指针时不把后来下载的同日行情倒签成首收。
    first = read(proofs.path("first", digest(query)))
    check(first["grant"] == grant["version"], "DENIED")
    item = receipt(first["locator"])
    indices.validate(item, query, grant, current)
    check(stamp(item["received_at"]) < stamp(cutoff), "LATE")
    raw = indices.original(item)
    latest = read(chip._latest(query))
    indices.validate(latest, query, grant, current)
    comparison = indices.same_response(item, latest, binding=dict(fund_code=chip.CODE, cutoff=stamp(cutoff)))
    return item, raw, grant, latest, comparison


def _security(conn, proofs, symbol, day, cutoff, current, owner, roster):
    check(symbol in roster["symbols"], "WRONG_SHARE")
    query = chip._query(symbol, day, roster["symbols"])
    grant = chip._grant(conn, query["api"], cutoff)
    binding = chip._binding(query, grant, owner, roster)
    item, raw, _ = chip._first(proofs, binding, grant, current, cutoff)
    latest = read(chip._latest(query))
    if latest != item:
        chip._unchanged(raw, chip._validate(latest, query, grant, current)[0])
    return item, raw, grant, latest, None


def _close(record, symbol, day, *, public_query=None):
    item, raw, grant, latest, comparison = record
    check(stamp(item["received_at"]) <= stamp(latest["received_at"]), "VERSION_CHANGED")
    if public_query:
        from app.services import fund_008888_free_close as free

        values = free.public.parse(public_query, raw)
        path = free.raw_path(item["sha256"])
    else:
        values = chip.quote_row(json.loads(raw), symbol, day, item["api"])
        path = None
    check(values["amount"] is not None, "UNVERIFIED")
    source = _source(item, "MARKET_DATA", values, path=path)
    source["id"] = f"reference-quote:{symbol}:{item['sha256']}"
    quote = dict(source_ref=source["id"], date=day, symbol=symbol, close=values["close"],
                 previous_close=values["pre_close"], change_pct=values["pct_chg"],
                 turnover_thousand_cny=values["amount"],
                 closed_at=datetime.combine(date.fromisoformat(day), time(15), ZONE).isoformat())
    # 最新登记只用于排查冲突，未向供应商重查，后收的额外小数位也不进入首收数值。
    local = dict(first_receipt=digest(item), latest_sha256=latest["sha256"], grant=grant["version"],
                 method=comparison["method"] if comparison else "SAME_CONTENT", remote_recheck=False)
    evidence = dict(quote=quote, source={k: v for k, v in source.items() if k != "body"}, local_check=local)
    receipt_text = "官网收盘仅本机核验" if public_query else f"收盘 {values['close']}"
    return dict(status="REUSED_VERIFIED", attempted_source=source["url"], next_source=source["url"],
                summary=f"{symbol} {day} {receipt_text}，已核单日首收原件、授权和本地最新登记。",
                observations=evidence, public_sources=[source], evidence_ref=source["raw_path"],
                evidence_sha256=item["sha256"])


def _series(ctx, api, cutoff):
    days = ctx["days"]
    if api == "fund_nav":
        grant = series.grant_at(cutoff, series.NavProvider)
        check(grant["version"] == ctx["grant"]["version"], "DENIED")
        ctx = dict(ctx, grant=grant)
    query = series.query(api, chip.TARGET, days)
    captured = series.load(ctx, query, cutoff)
    check(captured, "EMPTY")
    values, ref = captured
    item = receipt(ref["receipt"])
    check(item["sha256"] == ref["sha256"] and item["received_at"] == ref["received_at"], "VERSION_CHANGED")
    latest = read(chip._latest(query))
    if latest != item:
        check(receipt(digest(latest)) == latest and stamp(latest["received_at"]) >= stamp(item["received_at"])
              and series.original(latest, query, ctx, chip.now()) == values, "CONFLICT")
    if api != "fund_basic":
        check(set(values) == set(days), "TRUNCATED")
        rolling._unchanged(ctx, query, values, cutoff, series.HOME)
    if api == "fund_daily":
        check(days[-1] in rolling._first_check(ctx, chip.TARGET, values, cutoff), "CONFLICT")
    doc = _source(item, "MARKET_DATA" if api == "fund_daily" else api.upper(),
                  [values[d] for d in days[-2:]] if api == "fund_daily" else None)
    if api == "fund_basic":
        doc["checked_at"] = ref["checked_at"]
    return values, doc


def _daily(ctx, cutoff, day, quote):
    # 单日净值和两日份额由独立请求取证，逐行核对。缺少独立登记时不从区间回填。
    try:
        components, originals = market.daily_components(ctx, cutoff)
    except chip.INVALID as exc:
        return dict(checked={}, gaps={}, reason=chip._reason(exc)), []
    direct = components["checked"]
    if day in direct.get("unit_nav", {}):
        premium = (Decimal(str(quote["close"])) / Decimal(direct["unit_nav"][day]) - 1) * 100
        components["premium_pct"] = f"{premium:.6f}"
    docs = [_source(item, item["api"].upper()) for item in originals]
    components["receipts"] = {item["fields"][-1]: digest(item) for item in originals}
    return components, docs


def _daily_summary(components):
    labels = {"unit_nav": "单位净值", "fd_share": "份额", "adj_nav": "复权净值"}
    if components.get("reason"):
        return "独立日资料未核齐。"
    gaps = ["、".join(gap["dates"]) + labels[key] for key, gap in components["gaps"].items()]
    return "独立回执待核" + "、".join(gaps) + "。" if gaps else "独立日资料已对齐。"


def _target(task, scope, day, cutoff, rows):
    # 仅用各自的单日首收做价格对照。区间收件即使覆盖同一日，也不能替代缺失的单日原件。
    check(task["target_fund"] == "159995" and task["check_key"] == TARGET_FIELD, "WRONG_SHARE")
    etf, index = rows[chip.TARGET], rows[INDEX]
    check(all(r["status"] == "REUSED_VERIFIED" for r in (etf, index)), "UNVERIFIED")
    ctx = series.context(cutoff)
    check(ctx["owner_hash"] == scope.owner_hash and ctx["days"][-1] == day
          and ctx["purpose"] == "ROLLING_RESEARCH_ONLY", "DENIED")
    quote = etf["observations"]["quote"]
    benchmark = index["observations"]["quote"]
    components, direct_docs = _daily(ctx, cutoff, day, quote)
    values, sources = {}, [etf["public_sources"][0], index["public_sources"][0]]
    local_price = sources[0]["url"] != chip.URL
    for api in ("fund_basic", "fund_daily", "fund_nav", "fund_share"):
        try:
            values[api], source = _series(ctx, api, cutoff)
        except chip.INVALID as exc:
            if not direct_docs or chip._reason(exc) in {"CONFLICT", "VERSION_CHANGED"}:
                raise
            market.compare_daily(components, values)
            return dict(status="REVIEW_REQUIRED", attempted_source=chip.URL, next_source=task["next_source"],
                        public_sources=sources[:2] + direct_docs,
                        observations=dict(day=day, symbol=chip.TARGET, quote=quote, index_quote=benchmark,
                                          independent=components, missing_series=api, reason=chip._reason(exc)),
                        summary=(f"159995 {day} 官网收盘仅本机核验。" if local_price else
                                 f"159995 {day} 场内收盘 {quote['close']}。") + _daily_summary(components) +
                                "区间资料未核齐，不据此确认份额变动或跟踪偏离。")
        sources.append(source)
    market.compare_daily(components, values)
    sources.extend(direct_docs)
    basic, prices, nav, shares = (values[k] for k in ("fund_basic", "fund_daily", "fund_nav", "fund_share"))
    previous = ctx["days"][-2]
    check(basic["ts_code"] == chip.TARGET and basic["status"] == "L" and basic["market"] == "E"
          and basic["benchmark"] == BENCHMARK + "×100%" and not basic["delist_date"]
          and date.fromisoformat(basic["list_date"]) <= date.fromisoformat(previous), "WRONG_BASIS")
    check(rolling._comparable([previous, day], chip.TARGET, {chip.TARGET: prices}, {chip.TARGET: nav})
          and prices[day] == json.loads(sources[0]["body"]), "CONFLICT")
    try:
        identity = market.identity(ctx, cutoff, basic, sources[2])
    except chip.INVALID:
        identity = dict(index=INDEX, current_match=False, dated=[])
    unit = Decimal(str(nav[day]["unit_nav"]))
    premium = (Decimal(str(quote["close"])) / unit - 1) * 100
    nav_pct = (Decimal(str(nav[day]["adj_nav"])) / Decimal(str(nav[previous]["adj_nav"])) - 1) * 100
    index_pct = (Decimal(str(benchmark["close"])) / Decimal(str(benchmark["previous_close"])) - 1) * 100
    delta = Decimal(str(shares[day])) - Decimal(str(shares[previous]))
    if "fd_share" in components["checked"] and "fd_share" not in components["gaps"]:
        components["delta_10k"] = str(delta)
    if (identity["current_match"] and "adj_nav" in components["checked"]
            and "adj_nav" not in components["gaps"]):
        # 统一按正式补件器的指数原报涨跌幅比较。与下方按前收复算的数值可能有舍入差别。
        components["difference_vs_reported_index_pp"] = f"{nav_pct - Decimal(str(benchmark['change_pct'])):.6f}"
    observations = dict(symbol=chip.TARGET, day=day, previous_day=previous, quote=quote, unit_nav=str(unit),
                        ann_date=nav[day]["ann_date"], premium_pct=f"{premium:.6f}", shares_10k=str(shares[day]),
                        delta_10k=str(delta), index=INDEX, nav_return_pct=f"{nav_pct:.6f}",
                        index_return_pct=f"{index_pct:.6f}", return_difference_pp=f"{nav_pct - index_pct:.6f}",
                        independent=components, benchmark_identity=identity,
                        purpose=ctx["purpose"], actual_cash_flow=False, industry_flow=False,
                        limits="仅按本次登记比较净值与价格指数的单日涨幅。区间资料不能补签单日首收或证明实际现金流。")
    basis = "单日回执已核" if "premium_pct" in components else "区间观察"
    relation = "当前登记同基准" if identity["current_match"] else "当前基准仍待核"
    price_text = (f"单位净值 {unit}，官网收盘及折溢价仅本机核验" if local_price else
                  f"收盘 {quote['close']}，单位净值 {unit}，折溢价 {premium:.6f}%")
    return dict(status="REVIEW_REQUIRED", attempted_source=chip.URL, public_sources=sources,
                next_source=task["next_source"], observations=observations,
                summary=f"159995 {day} {price_text}（{basis}）。"
                        f"区间原件显示当日份额变动 {delta} 万份。{_daily_summary(components)}"
                        f"{relation}，组合项正式签收仍待核。")


def _pending(task, error):
    reason = "MISSING" if isinstance(error, FileNotFoundError) else chip._reason(error)
    return dict(status="REVIEW_REQUIRED", attempted_source=chip.URL, next_source=task.get("next_source") or chip.URL,
                observations=dict(reason=reason, field=task["field"], day=task["required_date"]),
                summary=f"{task['field']} 本地原件、日期、授权或版本未能核齐，保留待核（{reason}）。")


def collect(directory, state, tasks, *, guard):
    """只读当轮签收候选。不访问旧轮清单或派工记录，不创建事实索引或查变回执。"""
    from app.services import fund_008888_free_close as free
    from app.services.fund_008888_auto_index import QUOTE_POLICY

    selected = [task for task in tasks if candidate(task)]
    if not selected:
        return {}
    guard()
    try:
        scope = scope_of(state)
        cutoff = datetime.fromisoformat(scope.cutoff)
        check(scope.fund_code == chip.CODE and scope.owner_hash == chip._owner()
              and scope_of(read(directory / "run.json")) == scope, "DENIED")
        day = daily.trading_day(state["window"], cutoff)
        profile = read(directory / "fund-profiles.json")[chip.CODE]
        check(profile["market_cutoff"] == scope.cutoff, "WRONG_BASIS")
        proofs = Proofs(chip.DEFAULT_DIRECTORY)
    except chip.INVALID as exc:
        return {task_key(task): _pending(task, exc) for task in selected}

    results, rows, requests = {}, {}, {}
    for task in selected:
        key = task_key(task)
        if (task.get("timing") != MARKET_AT_CUTOFF or task.get("information_cutoff") != scope.cutoff
                or task["required_date"] != day or (task.get("refresh_plan") or {}).get("action") != "DAILY"
                or (task.get("refresh_plan") or {}).get("candidate")):
            results[key] = _pending(task, Unavailable("WRONG_BASIS"))
            continue
        for symbol in ((chip.TARGET, INDEX) if task["field"] == TARGET_FIELD else (task["field"][6:],)):
            requests[symbol] = task
    if not requests:
        return results
    guard()
    roster = None
    if any(symbol not in daily.INDICES for symbol in requests):
        try:
            roster = chip._roster(cutoff)
            check(digest(roster) == profile["market_portfolio"]["roster_version"]
                  and profile["market_portfolio"] == daily._verified(profile, cutoff), "VERSION_CHANGED")
        except chip.INVALID:
            roster = None
    with chip._session() as session:
        conn, current = session.connection(), chip.now()
        for symbol, task in requests.items():
            guard()
            public_query = None
            try:
                check(profile["market_references"][symbol] == chip.URL, "WRONG_BASIS")
                if state.get("quote_policy") == QUOTE_POLICY and symbol in free.public.SOURCES:
                    public_query = free.request(symbol, day)
                    if symbol == chip.TARGET:
                        check(roster and symbol in roster["symbols"], "VERSION_CHANGED")
                    item, raw, grant, _ = free.first(symbol, day, current, scope.owner_hash, cutoff=cutoff)
                    rows[symbol] = _close((item, raw, grant, item, None), symbol, day, public_query=public_query)
                    continue
                if symbol in daily.INDICES:
                    record = _index(conn, proofs, symbol, day, cutoff, current)
                else:
                    check(roster, "VERSION_CHANGED")
                    record = _security(conn, proofs, symbol, day, cutoff, current, scope.owner_hash, roster)
                rows[symbol] = _close(record, symbol, day)
            except chip.INVALID as exc:
                rows[symbol] = _pending(dict(task, field="CLOSE:" + symbol, next_source=chip.URL), exc)
                if public_query:
                    row = rows[symbol]
                    row.update(attempted_source=public_query["url"], next_source=public_query["url"])
                    row["observations"].update(source_code=public_query["source_code"], gap_effect="BLOCK")
                    if row["observations"]["reason"] in free.DENIED:
                        row["status"] = "ACCESS_REQUIRED"
    for task in selected:
        key = task_key(task)
        if key in results:
            continue
        if task["field"] != TARGET_FIELD:
            results[key] = rows[task["field"][6:]]
            continue
        guard()
        try:
            results[key] = _target(task, scope, day, cutoff, rows)
        except chip.INVALID as exc:
            pending = _pending(task, exc)
            # 净值或份额缺件时保留确已核过的价格，不以场内价充当净值，也不计算折溢价。
            checked = [rows[s] for s in (chip.TARGET, INDEX) if rows[s]["status"] == "REUSED_VERIFIED"]
            if checked:
                pending["public_sources"] = [r["public_sources"][0] for r in checked]
                pending["observations"]["prices_only"] = [r["observations"]["quote"] for r in checked]
                pending["summary"] = (f"已核 {len(checked)} 份单日行情。目标基金价格、净值、份额或基准未核齐，"
                                      "折溢价与跟踪偏离待核。")
            results[key] = pending
    return results
