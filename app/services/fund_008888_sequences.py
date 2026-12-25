"""008888 只读复算。首收原件、交易所事后核对、目录观察三种口径不混用。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from itertools import pairwise, takewhile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from app.integrations.fund_pilot_markets import index_quotes
from app.services import fund_008888_quotes as quotes
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_daily_scope import FIRST, trading_day
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY, path_for, receipt, required_session
from app.services.material_file_access import original_bytes

CODE, TARGET = quotes.CODE, quotes.TARGET
INVALID = (ValueError, KeyError, TypeError, ArithmeticError, FileNotFoundError, BadZipFile, ElementTree.ParseError)
SAMPLES = {
    "sector": "push2his.eastmoney.com", "valuation": "datacenter-web.eastmoney.com",
    "constituents": "www.cnindex.com.cn", "index": "hq.cnindex.com.cn",
    "etf_close": "www.szse.cn", "moneyflow": "api.tushare.pro",
}


def _check(ok):
    if not ok:
        raise ValueError("CHIP_SEQUENCE_UNVERIFIED")


def _time(value):
    instant = datetime.fromisoformat(value) if isinstance(value, str) else value
    _check(isinstance(instant, datetime) and instant.tzinfo is not None)
    return instant.astimezone(ZONE)


def _number(value):
    n = Decimal(str(value))
    _check(n.is_finite())
    return n


def _pct(x, base):
    return round(float((x / base - 1) * 100), 5)


def _unique(rows, key):
    result = {key(r): r for r in rows}
    _check(len(result) == len(rows))
    return result


def _prices(points, days, windows=(1, 5, 20)):
    """每个 N 日窗口要有连续 N+1 个收盘，不把缺日压缩成一个交易日。"""
    result = {}
    for n in windows:
        window = days[-n - 1:]
        if len(window) != n + 1 or not all(d in points for d in window):
            continue
        closes = [_number(points[d]["close"]) for d in window]
        _check(min(closes) > 0)
        peak, peak_day, low, high_day, low_day = closes[0], window[0], 0, None, None
        for d, price in zip(window[1:], closes[1:], strict=True):
            if price > peak:
                peak, peak_day = price, d
            drawdown = _pct(price, peak)
            if drawdown < low:
                low, high_day, low_day = drawdown, peak_day, d
        result[str(n)] = dict(base=window[0], through=window[-1], return_pct=_pct(closes[-1], closes[0]),
                              max_drawdown_pct=low, peak=high_day, trough=low_day)
        if all(points[d].get("amount_cny") is not None for d in window[1:]):
            amounts = [_number(points[d]["amount_cny"]) for d in window[1:]]
            _check(min(amounts) >= 0)
            result[str(n)]["turnover_cny"] = float(sum(amounts))
    return result


def _registered_etf(daily, days):
    """首日基数只取该日原件的昨收。相邻收盘不符或中途缺回执时，截断较长窗口。"""
    points = {}
    for previous, day in reversed(list(pairwise(days[-6:]))):
        row = daily.get(day, {})
        quote = row.get("etf")
        if not quote or (day == days[-1] and not (row["current_recheck"] or row.get("current_local_check"))):
            break
        _check(quote["ts_code"] == TARGET and date.fromisoformat(quote["trade_date"]).isoformat() == day)
        close = _number(quote["close"])
        if day in points and points[day]["close"] != close:
            break
        points[day] = dict(close=close, amount_cny=_number(quote["amount"]) * 1000)
        points[previous] = dict(close=_number(quote["pre_close"]))
    return _prices(points, days, (1, 2, 5))


def _flows(rows, days):
    _check(all(r["board"] == "BK1036" and r["method"] == "EASTMONEY_ORDER_CLASSIFICATION" for r in rows))
    by_day = _unique(rows, lambda r: r["trade_date"])
    result = {}
    for n in (1, 5, 20):
        window = days[-n:]
        if len(window) != n or not all(d in by_day for d in window):
            continue
        values = [_number(by_day[d]["main_net_cny"]) for d in window]
        result[str(n)] = dict(start=window[0], through=window[-1], classified_net_cny=float(sum(values)),
                              positive_days=sum(v > 0 for v in values), negative_days=sum(v < 0 for v in values),
                              trailing_negative_days=len(list(takewhile(lambda v: v < 0, reversed(values)))))
    return result


def _breadth(points, symbols, days):
    rows = []
    for day in days:
        values = {s: _number(points[day, s]) for s in symbols if points.get((day, s)) is not None}
        rows.append(dict(date=day, up=sum(v > 0 for v in values.values()), flat=sum(v == 0 for v in values.values()),
                         down=sum(v < 0 for v in values.values()), matched=len(values),
                         missing=sorted(set(symbols) - values.keys())))
    return rows


def _sample_rows(sample, name, days, as_of):
    # 目录只证明当时看到了哪些样本。来源摘要不等于已留存原文或已核实公开时间。
    url = urlsplit(sample["url"])
    received = _time(sample["observed_at"])
    checksum = sample.get("response_sha256") or sample["selection_sha256"]
    _check(url.scheme == "https" and url.netloc == SAMPLES[name] and sample["status"] == "SAMPLE"
           and received <= as_of and len(checksum) == 64 and len(bytes.fromhex(checksum)) == 32)
    rows = sample["rows"]
    if name == "constituents":
        _check("indexcode=980017" in url.query and all(r["as_of"] == days[-1] for r in rows))
    else:
        _check(all(r["timing"] == "SESSION_REVIEW" and r["trade_date"] in days for r in rows))
    _check(rows)
    return rows, dict(observed_at=sample["observed_at"], url=sample["url"], sample_sha256=checksum,
                      rows_sha256=digest(rows), evidence_eligible=False)


def _observations(folder, identity, days, cutoff, as_of, sources):
    packet = read(folder / "observations/discovery.json")
    _check(packet["identity"] == identity and packet["fund_code"] == CODE and _time(packet["cutoff"]) == cutoff
           and _time(packet["observed_at"]) <= as_of and packet["evidence_eligible"] is False)
    samples = packet["details"]["samples"]
    out, moves = {}, {}
    expected = None
    for name in SAMPLES:
        try:
            rows, source = _sample_rows(samples[name], name, days, as_of)
            if name in {"valuation", "moneyflow"} and expected is None:
                expected = set(quotes.symbols_at(cutoff)) - {TARGET}
            if name == "sector":
                out["sector"] = _flows(rows, days)
            elif name in ("index", "etf_close"):
                _check(all(r["symbol"] == ("980017" if name == "index" else "159995") for r in rows))
                by_day = _unique(rows, lambda r: r["trade_date"])
                if name == "etf_close":
                    by_day = {d: dict(r, amount_cny=_number(r["amount_10k_cny"]) * 10000) for d, r in by_day.items()}
                out[name] = _prices(by_day, days)
            elif name == "valuation":
                points = _unique(rows, lambda r: (r["trade_date"], r["symbol"]))
                moves = {key: r["CHANGE_RATE"] for key, r in points.items()}
                watch = {r["symbol"] for r in packet["details"]["portfolio"]["watch"]}
                _check(watch == {s[:6] for s in expected})
                out["watch"] = _breadth(moves, watch, days[-5:])
            elif name == "constituents":
                members = _unique(rows, lambda r: r["symbol"])
                _check(len(members) == 30 and moves and "watch" in out)
                # 仅固定末日名单观察，不把末日名单回填成历史实际成分。
                out["fixed_last_roster"] = _breadth(moves, members, days[-5:])
            else:
                stocks = _unique(rows, lambda r: r["security"])
                _check(set(stocks) == expected
                       and all(r["trade_date"] == days[-1] for r in rows) and samples[name]["api"] == "moneyflow")
                out["watch_classified_net_10k_cny"] = float(sum(_number(r["net_mf_amount_10k_cny"]) for r in rows))
            sources["sample_" + name] = source
        except INVALID:
            continue
    return out


def _index(folder, days, cutoff, as_of, sources):
    """国证原始日线另算。随后下载的四位收盘不能覆盖截点前首收的两位收盘。"""
    ref = read(folder / "observations/market-checks.json")["index"]
    path, url = Path(ref["path"]).resolve(), urlsplit(ref["url"])
    params = parse_qs(url.query)
    _check(ref["status"] == 200 and path.parent == folder / "observations" and url.scheme == "https"
           and url.netloc == "hq.cnindex.com.cn" and params["indexCode"] == ["980017"]
           and params["endDate"] == [days[-1]] and _time(ref["observed_at"]) <= as_of)
    raw = original_bytes(path, expected_hash=ref["sha256"])
    _check(len(raw) == ref["size"])
    points = _unique(index_quotes(raw, cutoff), lambda r: r["trade_date"])
    _check(days[-1] in points and set(points).issubset(days))
    sources["cnindex"] = dict(ref, public_time_confirmed=False)
    return _prices(points, days)


def _shares(folder, days, cutoff, as_of, sources):
    packet = read(folder / "derived/price-and-flow.json")
    ref = read(folder / "observations/market-checks.json")["szse"]
    path, url = Path(ref["path"]).resolve(), urlsplit(ref["url"])
    _check(ref == packet["source"] and packet["trade_date"] == days[-1] and ref["status"] == 200
           and path.parent == folder / "observations" and url.netloc == "www.szse.cn" and url.scheme == "https"
           and parse_qs(url.query)["CATALOGID"] == ["scsj_fund_jjgm"]
           and _time(ref["observed_at"]) <= _time(packet["checked"]) <= as_of)
    raw = original_bytes(path, expected_hash=ref["sha256"])
    _check(len(raw) == ref["size"])
    with ZipFile(BytesIO(raw)) as book:
        _check(sum(f.file_size for f in book.infolist()) <= 16 * 1024 * 1024)
        created = _time(ElementTree.fromstring(book.read("docProps/core.xml")).findtext("{*}created"))
        _check(created == _time(packet["share_report_created"]) <= min(cutoff, _time(ref["observed_at"])))
        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
    rows = [[("".join(c.itertext())).strip() for c in r] for r in sheet.iterfind(".//{*}row")]
    _check(rows and rows[0] == ["日期", "基金代码", "基金简称", "基金规模(份)"])
    shares = {code: {} for code in ("159995", "159801", "159813")}
    for day, code, _, value in rows[1:]:
        if code not in shares:
            continue
        n = _number(value)
        _check(day in days and day not in shares[code] and n >= 0 and n == int(n))
        shares[code][day] = int(n)
    _check(shares == packet["shares"])
    changes = {}
    for code, series in shares.items():
        changes[code] = {b: series[b] - series[a] for a, b in pairwise(days) if a in series and b in series}
        _check(changes[code][days[-1]] == packet["change"][code])
    sources["szse"] = dict(ref, created_at=created.isoformat(), public_time_confirmed=False)
    return dict(shares=shares, daily_delta_shares=changes, same_index_confirmed=False)


def _original(item, query, as_of):
    _check(all(item[k] == v for k, v in query.items()) and item["file"] == f"raw/{item['sha256']}.json"
           and _time(item["received_at"]) <= as_of < _time(item["expires_at"]))
    raw = original_bytes(path_for(item["sha256"]), expected_hash=item["sha256"])
    return quotes._row(raw, query), raw


def _holdings(directory, cutoff, as_of):
    if cutoff < FIRST:
        record = read(directory / "worker-evidence" / CODE / "derived/holdings-source-check.json")
        _check(_time(record["checked_at"]) <= as_of)
        return record["holdings"]
    profile = read(directory / "fund-profiles.json")[CODE]
    frozen = profile["market_portfolio"]
    _check(_time(profile["market_cutoff"]) == cutoff and profile["target_funds"] == ["159995"]
           and frozen["fund_code"] == CODE and frozen["share"] == "C" and frozen["target"] == "159995"
           and frozen["basis"] == "DISCLOSED_ONLY" and not frozen["weight_missing"])
    holdings = quotes.disclosed_book(cutoff)
    roster = dict(as_of=holdings["as_of"], reports=holdings["reports"],
                  symbols=[TARGET, *(r["code"] for r in holdings["top10"])])
    _check(set(frozen["reports"]) == set(holdings["reports"]) == {CODE, "159995"}
           and frozen["as_of"] == roster["as_of"] and frozen["roster_version"] == digest(roster)
           and _number(frozen["target_fund_pct"]) == _number(holdings["target_fund_pct"])
           and _number(frozen["coverage_pct"]) == _number(holdings["covered_pct"]))
    for code, ref in holdings["reports"].items():
        report = frozen["reports"][code]
        _check(report["id"] == ref["version"] and report["endDate"] == holdings["as_of"]
               and report["publishedDate"] == ref["published_on"])
    for saved, actual in zip(frozen["watch"], holdings["top10"], strict=True):
        _check(saved["security"] == actual["code"] and all(_number(saved[k]) == _number(actual[k])
               for k in ("direct_pct", "etf_pct", "combined_pct")))
    return holdings


def _local_points(row, symbol, days, grant, roster, scope, cutoff, as_of, points, sources):
    """从已整批复核的本地行定位当日原件。前几日仍逐日核首收，缺失即截断。"""
    proof_store = quotes.Proofs(DEFAULT_DIRECTORY)
    local = row["observations"]["local_check"]
    _check(local["remote_recheck"] is False and local["grant"] == grant["version"])
    for day in reversed(days[-5:]):
        query = quotes._query(symbol, day, roster["symbols"])
        binding = quotes._binding(query, grant, scope["owner_hash"], roster)
        day_end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(0, 30), ZONE)
        item, raw, _ = quotes._first(proof_store, binding, grant, max(now(), as_of), min(day_end, cutoff))
        locator = digest(item)
        proof = dict(sha256=item["sha256"], received_at=item["received_at"], receipt=locator,
                     binding_sha256=digest(binding), recheck_sha256=None)
        if day == days[-1]:
            ref = row["observations"]["source"]
            _check(row["evidence_sha256"] == ref["raw_sha256"] == item["sha256"]
                   and row["evidence_ref"] == ref["raw_path"] == str(path_for(item["sha256"]))
                   and locator == local["first_receipt"] == ref["receipt"]
                   and item["received_at"] == ref["available_at"] == ref["received_at"]
                   and _time(item["received_at"]) < cutoff <= _time(row["attempted_at"]) <= as_of)
            proof.update(local_check_sha256=digest(local), remote_recheck=False)
        points[day, symbol] = quotes._row(raw, query)
        sources[day + ":" + symbol] = proof


def _public_etf(row, days, scope, cutoff, as_of, points, sources):
    from app.services import fund_008888_free_close as free

    local = row["observations"]["local_check"]
    for day in reversed(days[-5:]):
        item, raw, grant, _ = free.first(TARGET, day, max(now(), as_of), scope["owner_hash"], cutoff=cutoff)
        _check(grant["version"] == local["grant"])
        locator = digest(item)
        if day == days[-1]:
            ref = row["observations"]["source"]
            _check(row["evidence_sha256"] == ref["raw_sha256"] == item["sha256"]
                   and row["evidence_ref"] == ref["raw_path"] == str(free.raw_path(item["sha256"]))
                   and locator == local["first_receipt"] == ref["receipt"] and ref["url"] == item["url"]
                   and item["received_at"] == ref["available_at"] == ref["received_at"]
                   and _time(item["received_at"]) < cutoff <= _time(row["attempted_at"]) <= as_of)
        points[day, TARGET] = free.public.parse(free.request(TARGET, day), raw)
        sources[day + ":" + TARGET] = dict(sha256=item["sha256"], received_at=item["received_at"],
                                          receipt=locator, source_code=item["source_code"])


def _series(directory, identity, days, cutoff, as_of, sources, *, local=None):
    holdings = _holdings(directory, cutoff, as_of)
    _check(holdings["basis"] == "DISCLOSED_ONLY" and holdings["target"] == "159995"
           and holdings["full_portfolio"] is False)
    stocks = _unique(holdings["top10"], lambda r: r["code"])
    target_weight = _number(holdings["target_fund_pct"])
    _check(len(stocks) == 10 and set(stocks) == set(quotes.symbols_at(cutoff)) - {TARGET} and 0 < target_weight <= 100
           and sum(_number(v["combined_pct"]) for v in stocks.values()) == _number(holdings["covered_pct"]) <= 100)
    # 只有当期两层均明确完整披露，未持有的一侧才可为零。旧档和仅披露前十的口径仍须逐股双边核实。
    complete = cutoff >= FIRST and holdings.get("both_layers_complete") is True
    for stock in stocks.values():
        direct = _number(stock["direct_pct"])
        via = target_weight * _number(stock["etf_pct"]) / 100
        _check(via == _number(stock["via_etf_pct"]) >= 0 and direct >= 0
               and via + direct == _number(stock["combined_pct"]) > 0 and (complete or min(via, direct) > 0))
    roster = dict(as_of=holdings["as_of"], reports=holdings["reports"], symbols=[TARGET, *stocks])
    for code in (CODE, "159995"):
        report = roster["reports"][code]
        _check(date.fromisoformat(report["published_on"]) < cutoff.date() and _time(report["received_at"]) <= cutoff)
    if local:
        _check(local["identity"] == identity and local["day"] == days[-1])
        entries = local["rows"].values()
        sources["local"] = {k: v for k, v in local["summary"].items() if k != "evidence_until"}
    else:
        ledger = read(directory / "source-rechecks.json")
        planned = identity.get("window", {}).get("base_nav_date", days[-1])
        _check(ledger["job_id"] == identity["job_id"] and ledger["base_nav_date"] == planned)
        entries = [r for r in ledger["items"] if not r.get("auto_receipt")]
    verified = _unique([r for r in entries if r.get("status") == "REUSED_VERIFIED"
                        and r.get("fund_code") == CODE and r["field"].startswith("CLOSE:")
                        and r.get("required_date") == days[-1] and _time(r["attempted_at"]) <= as_of
                        and _time(r["information_cutoff"]) == cutoff], lambda r: r["field"])
    scope = dict(owner_hash=identity["owner_hash"], fund_code=CODE, batch_id=identity["job_id"], cutoff=stamp(cutoff))
    points, grants = {}, {}
    # 由本轮凭据直达同版查变指针，不逐日扫描所有历史查变文件。
    for row in verified.values():
        try:
            symbol = row["field"].split(":")[1]
            if symbol not in roster["symbols"]:
                continue
            if local and symbol == TARGET and row["observations"]["source"]["url"] != quotes.URL:
                _public_etf(row, days, scope, cutoff, as_of, points, sources)
                continue
            query = quotes._query(symbol, days[-1], roster["symbols"])
            api = query["api"]
            if api not in grants:
                grants[api] = quotes._current(api)
            grant = grants[api]
            if local:
                _local_points(row, symbol, days, grant, roster, scope, cutoff, as_of, points, sources)
                continue
            first = quotes._binding(query, grant, scope["owner_hash"], roster)
            original = read(DEFAULT_DIRECTORY / quotes.SECTION / (digest(first) + ".json"))
            ref = dict(binding=scope, version=row["evidence_index_ref"]["fact_version_id"], grant=grant["version"],
                       original_receipt=original["receipt"])
            pointer = read(DEFAULT_DIRECTORY / quotes.ChipQuotes.rechecks / (digest(ref) + ".json"))["check"]
            _check(isinstance(pointer, str) and len(pointer) == 64 and set(pointer) <= set("0123456789abcdef"))
            path = DEFAULT_DIRECTORY / quotes.ChipQuotes.checks / (pointer + ".json")
            check = read(path)
            _check(check["raw_sha256"] == row["evidence_sha256"] and all(check[k] == v for k, v in ref.items()))
            _check(path.stem == digest(check) and check["status"] == "UNCHANGED" and check["purpose"] == "PREDICTION"
                   and _time(check["binding"]["cutoff"]) == cutoff and row["required_date"] == days[-1]
                   and check["version"] == row["evidence_index_ref"]["fact_version_id"]
                   and check["source_version_id"] == row["evidence_index_ref"]["source_version_id"]
                   and check["published_version"] == check["raw_sha256"] and _time(check["available_at"]) <= cutoff
                   and cutoff <= _time(check["observed_at"]) <= _time(check["checked_at"])
                   <= _time(row["attempted_at"]))
            for day in reversed(days[-5:]):
                # 沿用本批披露版本查各日首收。若换季前只有旧版本绑定，仍保留缺口，不给新区间补签。
                query = quotes._query(symbol, day, roster["symbols"])
                binding = quotes._binding(query, {"version": check["grant"]}, scope["owner_hash"], roster)
                proof = read(DEFAULT_DIRECTORY / quotes.SECTION / (digest(binding) + ".json"))
                item = receipt(proof["receipt"])
                received = _time(item["received_at"])
                day_end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(0, 30), ZONE)
                _check(_time(grant["valid_from"]) <= _time(proof["started_at"]) and
                       now() < min(_time(item["expires_at"]), received + timedelta(days=grant["retention"])))
                _check(proof["binding"] == binding and datetime.combine(date.fromisoformat(day), time(17), ZONE)
                       <= _time(proof["started_at"]) <= received <= _time(proof["checked_at"]) < min(day_end, cutoff))
                price, raw = _original(item, query, as_of)
                if day == days[-1]:
                    fresh = receipt(check["observation"])
                    _check(proof["receipt"] == check["original_receipt"] and item["sha256"] == check["raw_sha256"]
                           and _time(item["received_at"]) == _time(check["received_at"]) == _time(check["available_at"])
                           and fresh["sha256"] == check["observed_sha256"]
                           and _time(fresh["received_at"]) == _time(check["observed_at"]))
                    quotes._unchanged(raw, _original(fresh, query, as_of)[1])
                points[day, symbol] = price
                sources[day + ":" + symbol] = dict(sha256=item["sha256"], received_at=item["received_at"],
                                                   receipt=proof["receipt"], binding_sha256=digest(binding),
                                                   recheck_sha256=path.stem if day == days[-1] else None)
        except INVALID:
            continue
    result = {}
    for day in days[-5:]:
        observed = {s: points[day, s] for s in stocks if (day, s) in points}
        if not observed and (day, TARGET) not in points:
            continue
        changes = {(day, s): _number(v["pct_chg"]) for s, v in observed.items()}
        breadth = _breadth(changes, stocks, [day])[0]
        turnover = {s: _number(v["amount"]) for s, v in observed.items()}
        total = sum(turnover.values())
        detail = dict(breadth=breadth, turnover_thousand_cny=float(total) if observed else None,
                      largest_turnover_pct=round(float(max(turnover.values()) * 100 / total), 5) if total else None,
                      current_recheck=not local and day == days[-1], etf=points.get((day, TARGET)))
        if local:
            detail["current_local_check"] = day == days[-1]
        if len(observed) == len(stocks):
            for key in ("direct_pct", "via_etf_pct", "combined_pct"):
                contribution = sum(changes[day, s] * _number(stocks[s][key]) / 100 for s in stocks)
                detail[key.removesuffix("_pct") + "_pp"] = round(float(contribution), 6)
        result[day] = detail
    sources["reports"] = roster["reports"]
    return dict(as_of=roster["as_of"], coverage_pct=holdings["covered_pct"], daily=result,
                etf_periods=_registered_etf(result, days))


def analyze(directory: Path, cutoff: datetime, as_of: datetime) -> dict:
    from app.services.fund_008888_valuation import local_review

    directory, cutoff, as_of = Path(directory).resolve(), _time(cutoff), _time(as_of)
    _check(directory.is_relative_to(PROJECT.resolve()) and cutoff <= as_of and cutoff.time() == time(0, 30))
    local = local_review(directory, cutoff, as_of) if (directory / "run.json").is_file() else None
    identity = local["identity"] if local else read(directory / "commander.json")["identity"]
    last = required_session(cutoff)
    sessions, version = calendar()
    _check(identity["scope"] == [CODE] and identity["day"] == cutoff.date().isoformat()
           and trading_day(identity["window"], cutoff) == last and identity["window"]["calendar_version"] == version)
    days = [d.isoformat() for d in sessions if d.isoformat() <= last]
    folder = directory / "worker-evidence" / CODE
    sources, details, verified = {}, {}, []
    units = ("各日基准登记与份额首次公开时刻。区间收件另见 rolling" if cutoff >= FIRST
             else "同指数身份、连续份额及公开时间")
    missing = ["行业分类资金原文和公开时间", "逐日实际成分和全板块涨平跌", units]
    try:
        market = _series(directory, identity, days, cutoff, as_of, sources, local=local)
        details["registered"] = market
        current = market["daily"].get(last, {})
        if current.get("etf"):
            verified.append("159995当日收盘与成交")
        if current.get("combined_pp") is not None:
            verified.append("披露前十当日涨平跌、成交和分层贡献")
    except INVALID:
        market = {"daily": {}}
    if len(verified) < 2:
        missing.append("当日收盘、持仓或本地复核凭据不全" if local else "当日收盘、持仓或查变凭据不全")
    if "5" not in market.get("etf_periods", {}):
        missing.append("159995连续五日同授权原件或相邻收盘不齐，五日收益、回撤及成交待核")
    if not all("combined_pp" in market["daily"].get(d, {}) for d in days[-5:]):
        missing.append("前十连续五日同授权原件")
    if cutoff >= FIRST:
        missing = ["单日首收待核（区间复算见 rolling）：" + s if "五日" in s else s for s in missing]
    try:
        details["exchange_observation"] = _shares(folder, days, cutoff, as_of, sources)
        verified.append("深交所逐只份额差额复算（公开时间待核）")
    except INVALID:
        missing.append("交易所份额原表或单位未核")
    try:
        details["index_observation"] = _index(folder, days, cutoff, as_of, sources)
    except INVALID:
        missing.append("国证指数日线原件未核")
    try:
        samples = _observations(folder, identity, days, cutoff, as_of, sources)
    except INVALID:
        samples = {}
    details["observation_only"] = samples
    current = market["daily"].get(last, {})
    reference = samples.get("etf_close", {}).get("1", {}).get("turnover_cny")
    if current.get("etf") and reference is not None and _number(reference) != _number(current["etf"]["amount"]) * 1000:
        missing.append("159995成交额两来源不同，分别保留，待核统计口径")
    brief = dict(trade_day=last, holdings_as_of=market.get("as_of"), coverage_pct=market.get("coverage_pct"),
                 top10={k: v for k, v in current.items() if k != "etf"},
                 etf=current.get("etf"), etf_periods=market.get("etf_periods", {}),
                 limits="前十按披露权重。末日需本批查变，历史只取同授权首收原件。"
                        "目录和事后观察不作正式证据，成交额和份额均非行业净流入。")
    if local:
        brief["limits"] = ("按披露前十固定权重和逐日首收计算。末日仅复核本地登记，未据此确认远端查变或正式工作交接。"
                           "目录和事后观察不作正式证据，成交额和份额均非行业净流入。")
    return dict(brief=brief, details=details, sources=sources, verified=verified, missing=missing,
                cutoff=cutoff.isoformat(), as_of=as_of.isoformat())
