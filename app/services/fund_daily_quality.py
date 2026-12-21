"""单基金资料与审阅的交叉核对。发布前检查冻结输入，验收时重新读正式归档。"""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_market_clock import latest_us_close, us_close
from app.services.fund_exposure_common import read

CODES = {"002112", "008888", "017437"}
HORIZONS = {"T1", "T5_V1", "T20_V1", "M6_V1"}
CROSS_MARKET_FIELDS = ("subscription", "redemption", "confirmation", "settlement", "fees", "overlap")


def quality_code(state):
    """不改变旧批次和无持仓跳过逻辑；使用窗口日期，不能按本机当前时间切换。"""
    selection = state.get("scope_selection") or {}
    code = selection.get("fund_code")
    if selection.get("policy") == "SINGLE_HOLDING" and code in CODES and state.get("scope") == [code]:
        from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

        opened = state.get("window", {}).get("window_open_at") or state.get("checked_at")
        if opened and _instant(opened).astimezone(ZONE).date() >= FUND_SCHEDULE_START:
            return code
    return None


def _positive(value):
    try:
        x = Decimal(str(value))
        return x.is_finite() and x > 0
    except InvalidOperation:
        return False


def _instant(value):
    stamp = datetime.fromisoformat(value or "")
    if stamp.tzinfo is None:
        raise ValueError("DAILY_TIMEZONE_REQUIRED")
    return stamp


def _symbol(value):
    key = str(value).upper().removeprefix("US.").removesuffix(".US").removesuffix(".OQ")
    return key[2:] if key.startswith("US") and str(value).lower().endswith(".oq") else key


def _row(doc):
    try:
        row = json.loads(doc["body"])
        if isinstance(row, dict):
            return row
    except (KeyError, ValueError, TypeError):
        pass
    raise ValueError("DAILY_MARKET_ROW_UNREADABLE")


def _us_price(doc, cutoff, *, expected_close=None, security=None, quote=None):
    if doc.get("kind") != "MARKET_DATA":
        raise ValueError("DAILY_US_MARKET_DOCUMENT_REQUIRED")
    row = _row(doc)
    if row.get("session", "REGULAR_CLOSE") != "REGULAR_CLOSE":
        raise ValueError("DAILY_US_INTRADAY_AUXILIARY_ONLY")
    day = date.fromisoformat(row["trade_date"])
    close = us_close(day)
    stamp = _instant(doc.get("published_at") or doc.get("available_at"))
    if (not close or close > cutoff or not close <= stamp <= cutoff
            or not public_by_cutoff(doc, cutoff, overseas=True)
            or ("closed_at" in row and _instant(row["closed_at"]) != close)):
        raise ValueError("DAILY_US_CLOSE_NOT_PUBLIC_AT_CUTOFF")
    if (expected_close and close != expected_close) or (security and _symbol(row.get("symbol")) != security):
        raise ValueError("DAILY_US_WRONG_SECURITY_OR_SESSION")
    if row.get("currency") != "USD" or not _positive(row.get("close")):
        raise ValueError("DAILY_US_QUOTE_INVALID")
    if quote is not None and (
        quote.get("date") != str(day) or quote.get("session") != "REGULAR_CLOSE"
        or quote.get("currency") != "USD" or _instant(quote.get("closed_at")) != close
        or not _positive(quote.get("close")) or Decimal(str(row["close"])) != Decimal(str(quote["close"]))
    ):
        raise ValueError("DAILY_US_QUOTE_MISMATCH")
    return _symbol(row.get("symbol")), close


def _fx(doc, cutoff):
    # 七点还没有当天中间价。实际净值核算另按估值日合同汇率办理。
    row = _row(doc)
    day = date.fromisoformat(row["date"])
    host = urlparse(doc.get("url", "")).hostname or ""
    if not any(host == name or host.endswith("." + name)
               for name in ("chinamoney.com.cn", "chinamoney.org.cn", "safe.gov.cn", "pbc.gov.cn")):
        raise ValueError("DAILY_FX_SOURCE_NOT_OFFICIAL")
    if (day >= cutoff.astimezone(ZONE).date() or not _positive(row.get("USD_CNY"))
            or not public_by_cutoff(doc, cutoff)
            or (doc.get("published_date") and date.fromisoformat(doc["published_date"]) < day)
            or any(doc.get(key) and _instant(doc[key]).astimezone(ZONE).date() < day
                   for key in ("published_at", "available_at"))):
        raise ValueError("DAILY_FX_DATE_OR_VALUE_INVALID")
    return day, Decimal(str(row["USD_CNY"]))


def check_disclosed_portfolio(directory, data, cutoff):
    """核对原轮公开报告和逐只权重，避免只保留有利的部分公司。"""
    code = data["fund_code"]
    profile = read(directory / "fund-profiles.json")[code]
    if profile.get("market_cutoff") != cutoff.isoformat():
        raise ValueError("DAILY_HOLDING_CUTOFF_CHANGED")
    portfolio = profile.get("market_portfolio") or {}
    if not portfolio.get("watch"):
        # 开工时原件暂缺，允许本轮补齐后按同一公开截点重新核实。
        from app.services.fund_pilot_analysis import exposure

        portfolio = exposure(code, cutoff)
    report = portfolio.get("reports", {}).get(code) or {}
    expected = {row["security"]: Decimal(str(row["direct_pct"])) for row in portfolio["watch"]}
    actual = {row["code"]: Decimal(str(row["weight_pct"])) for row in data["companies"]}
    if (not expected or any(data["report"].get(k) != report.get(k) for k in ("endDate", "publishedDate"))
            or any(actual.get(symbol) != weight for symbol, weight in expected.items())):
        raise ValueError("DAILY_DISCLOSED_HOLDINGS_MISMATCH")


def check_forecast_inputs(data, review, cutoff):
    """四个周期均核实截点。境外预测用最新已收盘时段，不能套用尚未发生的估值日收盘。"""
    from app.services.fund_daily_evidence import validate_reading_evidence
    from app.services.prediction_daily_guidance import scheduled_information_cutoff

    code = data["fund_code"]
    window = data.get("planning_window") or data["window"]
    if (cutoff != scheduled_information_cutoff(window, code)
            or _instant(data.get("information_cutoff")) != cutoff):
        raise ValueError("DAILY_WRONG_INFORMATION_CUTOFF")
    if "f03_research" in data:
        from app.services.fund_f03_impact import review_period

        review_period(data, review)
    if code != "017437" or review.decision not in {"UP", "DOWN"}:
        return {}
    docs = {d["id"]: d for d in data["documents"]}
    calendar = data.get("calendar_evidence") or {}
    if (not data.get("forecast_calendar_verified") or calendar.get("policy") != "QDII_CNY_VERIFIED_SESSION_V1"
            or not calendar.get("calendar_refs", {}).get("US")
            or calendar.get("base_date") != data["window"]["base_nav_date"]
            or calendar.get("target_date") != data["window"]["target_nav_date"]):
        raise ValueError("DAILY_QDII_VALUATION_WINDOW_UNVERIFIED")
    close = latest_us_close(cutoff)
    clock, fx = (review.checks.get(k) for k in ("market_clock", "fx_hedge"))
    if any(not c or c.status not in {"SUPPORTED", "LIMITED"} or not c.refs for c in (clock, fx)):
        raise ValueError("DAILY_OVERSEAS_REVIEW_REQUIRED")
    refs = {r.ref for r in review.reading if r.kind == "DOCUMENT"}
    index_ok, rates, evidence = False, {}, set()
    for ref in refs:
        doc = docs[ref]
        if doc["kind"] == "MARKET_DATA" and "close" in _row(doc):
            name, when = _us_price(doc, cutoff)
            if name == "NDX" and when == close and ref in clock.refs:
                index_ok = True
        elif doc["kind"] == "FX_REFERENCE_DATA" and ref in fx.refs:
            day, rate = _fx(doc, cutoff)
            if rates.setdefault(day, rate) != rate:
                raise ValueError("DAILY_FX_CONFLICT")
    if not index_ok or not rates:
        raise ValueError("DAILY_NDX_AND_OFFICIAL_FX_REQUIRED")
    # 没有最新中间价时不能拿旧日历样例当作当期汇率。境内休市可回溯。
    from app.services.direction_1d_protocol import calendar as domestic_calendar

    days, _ = domestic_calendar()
    today = cutoff.astimezone(ZONE).date()
    previous = max((d for d in days if d < today), default=None)
    if not previous or today > days[-1] + timedelta(days=1) or max(rates) < previous:
        raise ValueError("DAILY_FX_PREVIOUS_PUBLICATION_REQUIRED")
    report = data.get("report") or {}
    if (date.fromisoformat(report["endDate"]) > date.fromisoformat(report["publishedDate"])
            or date.fromisoformat(report["publishedDate"]) > today):
        raise ValueError("DAILY_HOLDING_DATE_INVALID")
    for field in ("report_ref", "prospectus_ref"):
        ref = calendar.get(field)
        if (not ref or code not in docs.get(ref, {}).get("codes", [])
                or docs[ref].get("kind") != ("REPORT" if field == "report_ref" else "PROSPECTUS")):
            raise ValueError("DAILY_QDII_HOLDING_OR_CONTRACT_REQUIRED")
        evidence.add(ref)
    exchange = calendar["calendar_refs"]["US"]
    if docs.get(exchange, {}).get("kind") != "EXCHANGE_CALENDAR":
        raise ValueError("DAILY_US_CALENDAR_SOURCE_REQUIRED")
    evidence.add(exchange)
    clauses = calendar.get("valuation_quotes") or {}
    contract = docs[calendar["prospectus_ref"]]["body"]
    if any(not clauses.get(key) or clauses[key] not in contract for key in ("day", "close", "fx")):
        raise ValueError("DAILY_VALUATION_CONTRACT_CLAUSES_REQUIRED")
    coverage, quoted, missing, names = Decimal(0), Decimal(0), [], set()
    for item in data.get("companies", []):
        name = _symbol(item["code"])
        if not name or name in names or not _positive(item.get("weight_pct")):
            raise ValueError("DAILY_HOLDING_WEIGHT_INVALID")
        names.add(name)
        weight = Decimal(str(item["weight_pct"]))
        coverage += weight
        quote = item.get("quote")
        if not quote:
            missing.append(name)
            continue
        ref = quote["source_ref"]
        _us_price(docs[ref], cutoff, expected_close=close, security=name, quote=quote)
        quoted += weight
        evidence.add(ref)
    if not quoted or coverage > 100 or (missing and (clock.status != "LIMITED" or not clock.follow_up)):
        raise ValueError("DAILY_OVERSEAS_HOLDINGS_UNVERIFIED")
    # 对照产品只能辅助。若输入带其行情，也应符合最近收盘日及原件要求。
    qqq = data.get("market", {}).get("QQQ.US")
    if qqq:
        ref = qqq["source_ref"]
        _us_price(docs[ref], cutoff, expected_close=close, security="QQQ", quote=qqq)
        evidence.add(ref)
    if evidence - refs:
        validate_reading_evidence(data, [{"kind": "DOCUMENT", "ref": ref} for ref in evidence - refs], cutoff)
    return {"session_close": close.isoformat(), "fx_date": str(max(rates)), "usd_cny": str(rates[max(rates)]),
            "holding_as_of": report["endDate"], "disclosed_pct": str(coverage), "priced_pct": str(quoted),
            "unpriced": missing, "symbols": sorted(names), "valuation_target": calendar["target_date"]}


def rating_breakdown(code, rating, *, day=None):
    """八项月评保留区间/缺口。芯片基金仍按原五项公式，单列历史沿用和默认项。"""
    if day:
        # checklist_month_covered 已由月评管线按本份额适用的月末估值日核实。
        month_end = day.replace(day=1) - timedelta(days=1)
        observed = date.fromisoformat(rating["asOfDate"])
        if observed.replace(day=1) != month_end.replace(day=1):
            raise ValueError("RATING_WRONG_MONTH")
    coverage = rating.get("scoreCoverage") or {}
    dims = rating.get("dimensions") or []
    actual = Decimal(str(coverage.get("pointWeight") or 0))
    interval = Decimal(str(coverage.get("intervalWeight") or 0))
    carried = default = Decimal(0)
    if code == "008888":
        from app.services.fund_rating_chip_composite import WEIGHTS
        from app.services.fund_rating_reviewed_snapshot import KEYS

        weights = {KEYS[key]: weight for key, weight in WEIGHTS.items()}
        if len(dims) != len(weights) or {row.get("key") for row in dims} != weights.keys():
            raise ValueError("CHIP_RATING_DIMENSIONS_MISSING")
        fresh = Decimal(0)
        for row in dims:
            source = row.get("explanation") or ""
            weight = weights[row["key"]]
            if row.get("score") is None:
                raise ValueError("CHIP_RATING_DIMENSION_UNSCORED")
            if "取值状态：默认分" in source:
                if Decimal(str(row["score"])) != 50:
                    raise ValueError("CHIP_RATING_DEFAULT_INVALID")
                default += weight
            elif "取值状态：沿用 " in source:
                month = date.fromisoformat(rating["asOfDate"])
                prior = date.fromisoformat(source.split("取值状态：沿用 ", 1)[1][:10])
                if not 1 <= (month.year - prior.year) * 12 + month.month - prior.month <= 3:
                    raise ValueError("CHIP_RATING_TOO_OLD")
                carried += weight
            elif "取值状态：当期" in source:
                fresh += weight
            else:
                raise ValueError("CHIP_RATING_SOURCE_UNSPECIFIED")
        if fresh != actual:
            raise ValueError("CHIP_RATING_COVERAGE_MISMATCH")
    missing = 100 - actual - carried - default - interval
    if not all(v.is_finite() and 0 <= v <= 100 for v in (actual, interval, missing)):
        raise ValueError("RATING_COVERAGE_INVALID")
    if not actual or not any(row.get("score") is not None for row in dims):
        raise ValueError("RATING_NO_CURRENT_MEASUREMENT")
    if ("missingWeight" in coverage and Decimal(str(coverage["missingWeight"])) != missing + carried + default):
        raise ValueError("RATING_COVERAGE_INVALID")
    kind = "估算分" if carried or default else "部分分" if actual < 100 else "完整分"
    return {"kind": kind, "as_of": rating.get("asOfDate"), "measured_pct": str(actual),
            "carried_pct": str(carried), "default_pct": str(default), "interval_pct": str(interval),
            "missing_pct": str(missing)}


def _cross_market(item, advice):
    """账户与交易状态按实际核对时点保存，不能倒填入预测。未核实的限制只能给带条件意见。"""
    observations = item.get("observations")
    checks = observations.get("cross_market") if isinstance(observations, dict) else None
    if not isinstance(checks, dict):
        raise ValueError("DAILY_CROSS_MARKET_DETAILS_REQUIRED")
    for key in CROSS_MARKET_FIELDS:
        row = checks.get(key) or {}
        if (not isinstance(row, dict) or row.get("status") not in {"VERIFIED", "PENDING"}
                or not all(isinstance(row.get(k), str) and row[k].strip() for k in ("source", "result"))):
            raise ValueError("DAILY_CROSS_MARKET_CHECK_REQUIRED:" + key)
        if row["status"] == "PENDING" and (
            not isinstance(row.get("next_check"), str) or not row["next_check"].strip()
            or not any(isinstance(v, str) and v.strip() for v in (advice.get("execution_constraints") or []))
            or advice.get("decision") not in {"HOLD", "REDUCE", "AVOID"}
        ):
            raise ValueError("DAILY_CROSS_MARKET_UNRESOLVED:" + key)
    return {key: checks[key]["status"] for key in CROSS_MARKET_FIELDS}


def critical_fields(code, fields, focus=()):
    """验收和执行报告使用同一份重点资料范围。"""
    core = {"MATERIALS", "NOTICES", "VALUATION_CALENDAR", "advice_ledger", "advice_funding",
            "advice_conditions", "prediction_exposure", "discovery_companies", "CLOSE:000300.SH", "CLOSE:000905.SH"}
    if code == "017437":
        core.update({"FX", "CLOSE:NDX.US", "prediction_overseas_alignment"})
    elif code == "008888":
        core.update({"TARGET:159995", "CLOSE:159995.SZ", "CLOSE:980017.SZ"})
    else:
        core.update({"CLOSE:000171.SH", "CLOSE:CBA00203"})
    return {name for name in fields if name in core or name.startswith(("prediction_", "rating_", "analysis_"))
            or name.startswith("CLOSE:") and (code == "017437" or name[6:].split(".")[0] in focus)}


def check_ledger(directory, state, code, cutoff, business, *, company_symbols=()):
    """重要项目必须实际尝试。非核心未执行项保留计数，未公布不伪装成已核实。"""
    from functools import lru_cache
    from hashlib import sha256

    from app.services.fund_daily_evidence import validate_supplement_sources
    from app.services.fund_daily_prediction import supplement_run_id
    from app.services.fund_daily_profiles import SOURCE_RESULTS, VERIFIED_SOURCE_RESULTS
    from app.services.fund_daily_refresh import validate_reuse
    from app.services.fund_daily_supplements import task_key
    from app.services.fund_exposure_common import PROJECT
    from app.services.material_file_access import original_bytes

    catalog = read(directory / "supplement-catalog.json")
    ledger = read(directory / "supplement-funds" / f"{code}.json")
    if any(obj.get("job_id") != supplement_run_id(state) or obj.get("window") != state["window"]
           for obj in (catalog, ledger)):
        raise ValueError("DAILY_EVIDENCE_BATCH_CHANGED")
    expected = {task_key(row): row for row in catalog["tasks"]}
    keyed = {task_key(row): row for row in ledger["items"]}
    if (len(expected) != len(catalog["tasks"]) or len(keyed) != len(ledger["items"])
            or expected.keys() != keyed.keys() or any(k[0] != code for k in expected)):
        raise ValueError("DAILY_EVIDENCE_CATALOG_CHANGED")
    # 境内扩展观察名单可达数十家公司。重点核前十、基准及真正采用的引用，其他线索保留待办。
    focus = {str(symbol).split(".")[0] for symbol in company_symbols if symbol}
    # 某些资料在生成清单时已从同版原件核实，允许不重复派工，正式预测仍独立核验。
    fields = {key[1] for key in expected}
    core = critical_fields(code, fields, focus)
    required = {"advice_ledger", "advice_conditions", "prediction_exposure"}
    if code == "017437":
        required.update({"prediction_overseas_alignment", "FX", "CLOSE:NDX.US"})
    if not required <= fields:
        raise ValueError("DAILY_CORE_FIELDS_ABSENT:" + ",".join(sorted(required - fields)))

    @lru_cache(maxsize=4)
    def original(path):
        content = original_bytes(path)
        return content, sha256(content).hexdigest()

    blocked, skipped, pending, cross, topics = [], [], [], None, {}
    for key, row in keyed.items():
        name, status = key[1], row.get("status")
        if status not in SOURCE_RESULTS and status not in VERIFIED_SOURCE_RESULTS:
            raise ValueError("DAILY_UNKNOWN_RECEIPT_STATUS:" + name)
        critical = name in core
        if status == "NOT_ATTEMPTED":
            (blocked if critical else skipped).append(name)
            continue
        if status not in VERIFIED_SOURCE_RESULTS:
            pending.append(name)
        if name.startswith("analysis_"):
            if not expected[key].get("information_cutoff") or _instant(expected[key]["information_cutoff"]) != cutoff:
                raise ValueError("DAILY_WRONG_LEDGER_CUTOFF:" + name)
            topics[name.removeprefix("analysis_")] = status
        if not critical and status not in VERIFIED_SOURCE_RESULTS:
            continue
        if (not all(row.get(k) for k in ("attempted_source", "attempted_at", "summary", "next_source",
                                         "evidence_ref", "evidence_sha256", "observations"))
                or status == "MISMATCH" or not isinstance(row.get("observations"), dict)
                or row["observations"].get("gap_effect") == "BLOCK"):
            blocked.append(name)
            continue
        attempt = _instant(row["attempted_at"])
        if attempt.astimezone(ZONE).date() != cutoff.date() or attempt > _instant(state["checked_at"]):
            raise ValueError("DAILY_EVIDENCE_ATTEMPT_DATE:" + name)
        proof = (PROJECT / row["evidence_ref"]).resolve()
        if not proof.is_relative_to(PROJECT.parent) or proof.is_relative_to(directory / "supplement-funds"):
            raise ValueError("DAILY_PROOF_OUTSIDE_SCOPE:" + name)
        content, file_hash = original(proof)
        if file_hash != row["evidence_sha256"]:
            raise ValueError("DAILY_PROOF_CHANGED:" + name)
        if status in VERIFIED_SOURCE_RESULTS:
            at = expected[key].get("information_cutoff")
            if at and _instant(at) != cutoff:
                raise ValueError("DAILY_WRONG_LEDGER_CUTOFF:" + name)
            validate_supplement_sources(row, code, cutoff if at else None, proof, content)
            validate_reuse(directory, expected[key], row, cutoff)
        if name == "advice_conditions" and code == "017437":
            cross = _cross_market(row, (business["advice"]["items"] or [{}])[0])
    if blocked:
        raise ValueError("DAILY_CORE_EVIDENCE_REQUIRED:" + ",".join(sorted(blocked)))
    monthly = None
    local_receipts = None
    if code == "008888":
        from app.services.fund_008888_auto_receipts import audit as audit_auto
        from app.services.fund_008888_formal_rating import audit

        local_receipts = audit_auto(directory, state, list(keyed.values()))
        rating = business["ratings"]["readback"][0] if state.get("chip_rating_receipt") else None
        monthly = audit(directory, state, list(keyed.values()), rating=rating)
        if monthly and monthly["remaining"] and rating_breakdown(code, rating, day=cutoff.date())["kind"] == "完整分":
            raise ValueError("DAILY_CHIP_RATING_DEPENDENCIES_PENDING")
    prices = {k[1][6:].split(".")[0] for k, r in keyed.items()
              if k[1].startswith("CLOSE:") and r["status"] in VERIFIED_SOURCE_RESULTS}
    return {"items": len(keyed), "not_attempted": skipped, "pending": pending, "cross_market": cross,
            **({"local_receipts": local_receipts} if local_receipts else {}),
            **({"local_rating": monthly} if monthly else {}),
            "critical_pending": sorted(core.intersection(pending)), "topics": topics,
            "company_price_checks": {"checked": len(prices & focus), "total": len(focus),
                                     "missing": sorted(focus - prices)} if focus else None}
