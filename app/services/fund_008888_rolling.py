"""008888 五日观察。所见版本仅适用于实际收件之后，不覆盖单日首收或旧预测。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise

from app.services import fund_008888_rolling_source as source
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_etf_roster import roster
from app.services.fund_008888_rolling_metrics import calculate
from app.services.fund_008888_rolling_source import ETFS, HOME, chip, load, query
from app.services.fund_exposure_common import now, read
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY, Proofs, check
from app.services.prediction_trial_v2 import save_once

INVALID = (ValueError, LookupError, TypeError, ArithmeticError, FileNotFoundError)
ACCESS = "行业大单分类资金缺少已登记的独立来源，不用成交额或基金份额填补。"


def requests(days, *, stocks=None):
    stocks = tuple(stocks) if stocks is not None else source.stocks_for(days)
    for api, symbols in (("fund_share", ETFS), ("fund_basic", ETFS), ("fund_daily", ETFS),
                         ("daily", stocks), ("fund_nav", ETFS)):
        for code in symbols:
            yield query(api, code, days, stocks=stocks)


def _previous(ctx, day):
    sessions, version = calendar()
    days = [d.isoformat() for d in sessions if d.isoformat() <= day][-6:]
    check(len(days) == 6 and days[-1] == day and version == ctx["calendar"], "WRONG_BASIS")
    return dict(ctx, days=days)


def _window_end(day):
    return datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(0, 30), ZONE)


def _coverage(ctx, group, at, home):
    # 每一个收盘日必须有当时已收到的基准登记。周末补取不能反推周五之前已看过登记。
    days = ctx["days"]
    checked = {s: [] for s in ETFS}
    for day in days:
        prior = _previous(ctx, day)
        for code in group["current_matches"]:
            try:
                entry = load(prior, query("fund_basic", code, prior["days"]), min(at, _window_end(day)), home=home)
                if not entry:
                    continue
                row, ref = entry
                current = group["sources"][code]["fund_basic"]
                if (ref["sha256"] and row["benchmark"] == current["benchmark"] and row["status"] == "L"
                        and row["market"] == "E" and row["name"] == current["name"]
                        and row["type"] == "股票型" and date.fromisoformat(row["found_date"]).isoformat()
                        == group["details"][code]["founded_on"]
                        and date.fromisoformat(row["list_date"]).isoformat() == current["listed_on"]
                        and not row["delist_date"] and row["invest_type"] == "被动指数型"
                        and row["management"] == group["details"][code]["manager"]
                        and datetime.fromisoformat(ref["checked_at"]) < _window_end(day)):
                    checked[code].append(day)
            except INVALID:
                continue
    return checked


def _first_check(ctx, code, records, at):
    """原有 14 份单日首收始终独立。重叠日不相符时不采用该证券的区间统计。"""
    checked, proofs = [], Proofs(DEFAULT_DIRECTORY)
    for day, row in records.items():
        req = chip._query(code, day, (chip.TARGET, *ctx["weights"]))
        key = chip._binding(req, ctx["grant"], ctx["owner_hash"], ctx["roster"])
        if not proofs.path(chip.SECTION, digest(key)).is_file():
            continue
        _, raw, _ = chip._first(proofs, key, ctx["grant"], at, _window_end(day))
        first = chip._row(raw, req)
        check(first == row, "CONFLICT")
        checked.append(day)
    return sorted(checked)


def _unchanged(ctx, req, current, at, home):
    """跨日对照上一窗口的重叠日期。更正不覆盖旧窗口，当前窗口留待核。"""
    if req["api"] == "fund_basic":
        return
    prior = _previous(ctx, ctx["days"][-2])
    request = query(req["api"], req["params"]["ts_code"], prior["days"], stocks=ctx.get("weights"))
    before = load(prior, request, at, home=home)
    if before:
        levels = before[0]
        check(all(current[d] == levels[d] for d in current.keys() & levels.keys()), "CONFLICT")


def _comparable(days, code, prices, navs):
    """份额可比需同时检查昨收与复权系数；净值不齐不把份额差额解释成净申赎。"""
    quotes, nav = prices.get(code, {}), navs.get(code, {})
    for left, right in pairwise(days):
        if any(d not in quotes or d not in nav for d in (left, right)):
            return False
        if quotes[left]["close"] != quotes[right]["pre_close"]:
            return False
        a, b = nav[left], nav[right]
        if (Decimal(str(a["adj_nav"])) * Decimal(str(b["unit_nav"]))
                != Decimal(str(b["adj_nav"])) * Decimal(str(a["unit_nav"]))):
            return False
        if any(quotes[right].get(k) for k in ("split", "corporate_action")):
            return False
        if code == chip.TARGET and right == "2026-07-06":
            return False
    return True


def estimates(days, symbols, shares, navs):
    """每只先按当日单位净值折算，再汇总金额。只表达样本申赎规模估计。"""
    daily = {}
    for left, right in pairwise(days):
        by_code = {}
        for code in symbols:
            units, nav = shares.get(code, {}), navs.get(code, {})
            if left in units and right in units and right in nav:
                delta = Decimal(str(units[right])) - Decimal(str(units[left]))
                by_code[code] = delta * Decimal(str(nav[right]["unit_nav"]))
        if not symbols or len(by_code) != len(symbols):
            return None
        daily[right] = {"per_etf_10k_cny": {s: str(v) for s, v in by_code.items()},
                        "total_10k_cny": str(sum(by_code.values()))}
    return dict(method="当日份额差额（万份）乘同日单位净值（元），各基金分别计算后相加，单位万元",
                daily=daily, five_day_10k_cny=str(sum(Decimal(r["total_10k_cny"]) for r in daily.values())),
                actual_cash_flow=False, industry_flow=False)


def evaluate(ctx, prices, shares, navs, group, dated):
    days = ctx["days"]
    gap = []
    safe = {}
    for code in ETFS:
        if set(shares.get(code, {})) == set(days) and _comparable(days, code, prices, navs):
            safe[code] = shares[code]
        else:
            gap.append(code + " 份额、净值、复权系数或行情连续性待核，暂停计算份额变化。")
    complete = set(group["current_matches"]) == set(ETFS) and set(safe) == set(ETFS)
    fixed = list(ETFS) if complete else []
    dated_all = complete and all(dated.get(code) == days for code in ETFS)
    stats = calculate(days, prices, safe, fixed, ctx["weights"])
    units = stats["details"]["shares"]
    scale = estimates(days, fixed, safe, navs)
    if not dated_all:
        gap.append("缺各交易日当时的连续基准登记。只能按当前同基准的固定样本观察，不能认定整段跟踪不变。")
    if not complete:
        gap.append("三只样本身份或可比性不全，不缩小名单凑合计。")
    label = "逐日核过基准的三只样本" if dated_all else "按最新登记固定三只样本" if complete else "分只核对"
    # 仅当前同基准时，不让通用计算器的 eligible/aggregate 被当成连续有效的同指数证明。
    units["sample_codes"] = units.pop("eligible")
    units["sample_aggregate"] = units.pop("aggregate")
    changes = stats["brief"]["shares"]
    if "aggregate" in changes:
        changes["fixed_sample"] = changes.pop("aggregate")
    stats["brief"].update(sample_basis=label, verified_each_day=dated_all,
                          estimated_10k_cny=scale["five_day_10k_cny"] if scale else None,
                          industry_flow=None, industry_status="ACCESS_REQUIRED")
    stats["details"].update(estimated=scale, dated_membership=dated, reported_levels_10k=shares)
    stats["gaps"].extend([*gap, ACCESS])
    return stats


def _szse_prices(ctx, at):
    """仅复用本机同授权的六份深交所首收。五日计算保留真实基数日，不用昨收补缺。"""
    from app.services import fund_008888_free_close as free
    from app.services.fund_close_recovery import PUBLIC_FROM

    symbol, days = chip.TARGET, ctx["days"]
    check(ctx["fund_code"] == chip.CODE and ctx["purpose"] == "ROLLING_RESEARCH_ONLY"
          and ctx["owner_hash"] == chip._owner(), "DENIED")
    check(len(days) == 6 and days == _previous(ctx, days[-1])["days"]
          and date.fromisoformat(days[0]) >= PUBLIC_FROM, "WRONG_BASIS")
    current = max(now(), at)
    prices, refs = {}, {}
    version = free.grant(symbol, at)["version"]
    for day in days:
        item, raw, grant, _ = free.first(symbol, day, current, ctx["owner_hash"],
                                          cutoff=min(at, _window_end(day)))
        check(item["source_code"] == "SZSE" and grant["version"] == version == item["grant"], "DENIED")
        row = free.public.parse(free.request(symbol, day), raw)
        check(row["pre_close_basis"] == "qss" and row["ts_code"] == symbol
              and date.fromisoformat(row["trade_date"]).isoformat() == day, "WRONG_BASIS")
        prices[day] = row
        refs[day] = dict(receipt=digest(item), sha256=item["sha256"], received_at=item["received_at"])
    check(all(prices[left]["close"] == prices[right]["pre_close"]
              for left, right in pairwise(days)), "CONFLICT")
    check(free.grant(symbol, at)["version"] == version and chip._owner() == ctx["owner_hash"], "DENIED")
    return prices, refs


def review(ctx, at, *, home=HOME):
    nav_ctx = dict(ctx, grant=source.grant_at(at, source.NavProvider))
    check(nav_ctx["grant"]["version"] == ctx["grant"]["version"], "DENIED")
    days = ctx["days"]
    prices, shares, navs, basics, refs, problems, overlaps = {}, {}, {}, {}, {}, {}, {}
    for req in requests(days, stocks=ctx["weights"]):
        api, code = req["api"], req["params"]["ts_code"]
        key = api + "/" + code
        binding = nav_ctx if api == "fund_nav" else ctx
        if source.disabled(api, days):
            problems[key] = "PAID_API_DISABLED"
            continue
        try:
            entry = load(binding, req, at, home=home)
            if not entry:
                problems[key] = "MISSING"
                continue
            values, ref = entry
            _unchanged(binding, req, values, at, home)
            if api == "fund_basic":
                basics[code] = {**values, **ref}
            else:
                check(set(values) == set(days), "TRUNCATED")
                if api == "daily" or (api == "fund_daily" and code == chip.TARGET):
                    overlaps[code] = _first_check(ctx, code, values, at)
                target = {"fund_share": shares, "fund_nav": navs}.get(api, prices)
                target[code] = values
            refs[key] = ref
        except INVALID as exc:
            problems[key] = chip._reason(exc)
    # 只替代场内价格这一项的计算输入。不计入原区间回执数，不补签净值、份额或当批查变。
    szse = {}
    if source.disabled("fund_daily", days[:1]):
        try:
            prices[chip.TARGET], szse = _szse_prices(ctx, at)
        except INVALID as exc:
            problems["SZSE/" + chip.TARGET] = "MISSING" if isinstance(exc, FileNotFoundError) else chip._reason(exc)
    group = roster(date.fromisoformat(days[0]), date.fromisoformat(days[-1]), at, basics)
    if set(group["current_matches"]) != set(ETFS):
        problems["roster"] = "REVIEW"
    dated = _coverage(ctx, group, at, home)
    stats = evaluate(ctx, prices, shares, navs, group, dated)
    coverage_gaps = [gap for gap in group["gaps"] if not (
        stats["brief"]["verified_each_day"] and "缺观察区间" in gap)]
    result = dict(status="CAPTURED" if not problems else "REVIEW", scope=digest(ctx), days=days, refs=refs,
                  problems=problems, overlap_checks=overlaps, current_matches=group["current_matches"],
                  roster_proof=digest(group["sources"]), roster_gaps=coverage_gaps, **stats,
                  formal=False, original_batch_modified=False)
    times = [v["checked_at"] for v in refs.values()]
    if szse:
        result["szse_receipts"] = szse
        times.extend(v["received_at"] for v in szse.values())
    result["available_at"] = max(times, key=datetime.fromisoformat, default=None)
    return result


def _confirmed(path, verified):
    """首次封存后可以再收到相符的单日首收。历史对照只增不减，不改已封存的回执。"""
    prior = read(path)
    previous, current = prior["overlap_checks"], verified["overlap_checks"]
    check(set(previous) == set(current) and all(set(days) <= set(current[k]) for k, days in previous.items())
          and dict(verified, overlap_checks=previous) == prior, "VERSION_CHANGED")
    return prior


def seal(ctx, at, *, home=HOME):
    verified = review(ctx, at, home=home)
    if verified["status"] == "CAPTURED":
        check(source.context(now()) == ctx, "VERSION_CHANGED")
        path = Proofs(home).path("windows", digest(ctx))
        if path.is_file():
            return _confirmed(path, verified)
        save_once(path, verified)
    return verified


def daily_view(directory, cutoff, end, *, home=HOME):
    """只读原件。固定本轮持仓和截点，不用最新状态文件替代原件或冒充每日首收。"""
    from app.services.fund_008888_daily_scope import FIRST, trading_day
    from app.services.fund_008888_sequences import _holdings
    from app.services.fund_f03_preparation import scope_of

    check(FIRST <= cutoff <= end, "LATE")
    run = read(directory / "run.json")
    scope = scope_of(run)
    ctx = source.context(cutoff)
    check(scope.fund_code == chip.CODE and scope.owner_hash == ctx["owner_hash"]
          and datetime.fromisoformat(scope.cutoff) == cutoff
          and trading_day(run["window"], cutoff) == ctx["days"][-1], "WRONG_BASIS")
    holdings = _holdings(directory, cutoff, end)
    check(holdings["reports"] == ctx["roster"]["reports"]
          and {s["code"]: s["combined_pct"] for s in holdings["top10"]} == ctx["weights"], "WRONG_SHARE")
    result = review(ctx, cutoff, home=home)
    check(result["available_at"] and datetime.fromisoformat(result["available_at"]) <= cutoff, "LATE")
    if result["status"] == "CAPTURED":
        result = _confirmed(Proofs(home).path("windows", digest(ctx)), result)
    brief, rows = result["brief"], []
    details = result["details"]
    for day, stock in zip(ctx["days"][1:], details["top10"]["daily"], strict=True):
        b = stock["breadth"]
        group = details["shares"]["sample_aggregate"]
        estimate = details["estimated"]
        rows.append([day, b["up"] if b["matched"] == 10 else None,
                     b["down"] if b["matched"] == 10 else None, stock["combined_pp"],
                     group["daily"][day]["delta_10k"] if group else None,
                     round(float(estimate["daily"][day]["total_10k_cny"]), 2) if estimate else None])
    basket = brief["top10"]
    etf = brief["etf"] or {}
    compact = dict(through=brief["through"], checked=len(result["refs"]), status=result["status"],
                   etf_daily_pct=[(details.get("etf", {}).get("daily", {}).get(day) or {}).get("return_pct")
                                  for day in ctx["days"][1:]],
                   received_by=result["available_at"], return_pct=etf.get("return_pct"),
                   drawdown_pct=etf.get("max_drawdown_pct"), coverage_pct=basket["coverage_pct"],
                   top10_pp=basket["combined_pp"], basis=brief["sample_basis"],
                   verified_each_day=brief["verified_each_day"],
                   by_fund_10k={k: v["five_day_delta_10k"] for k, v in details["shares"]["by_code"].items()},
                   sample_10k=brief["shares"].get("fixed_sample", {}).get("five_day_delta_10k"),
                   estimate_10k_cny=brief["estimated_10k_cny"], industry_status=brief["industry_status"],
                   columns="交易日、前十上涨及下跌家数、贡献百分点、样本增减万份、估算万元",
                   daily=rows, limits="区间实收，不补签单日首收。按各自当日单位净值估算，非实际现金或行业净流入。",
                   gaps=result["gaps"][:3])
    if result.get("szse_receipts"):
        compact.update(etf_source="SZSE", limits="159995 场内价由六份深交所首收复算，不替代净值、份额或本批查变。")
    return dict(brief=compact, sources={"window": digest(result)}, formal=False,
                participation=participation(details["top10"]["five_day"]))


def participation(five):
    """逐股首尾复算已由 calculate 核验。缺行情者不入表，也不把已列小计当全体。"""
    return dict(columns="披露前十代码、五日涨跌%、估算贡献百分点。按首尾价，非全行业或基金收益。",
                rows=[[code[:6], row["change_pct"], row["contribution_pp"]]
                      for code, row in sorted(five["by_stock"].items())])
