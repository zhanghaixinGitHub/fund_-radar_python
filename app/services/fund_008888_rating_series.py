"""008888 月评逐日资料。只读入口不联网，取件使用独立研究回执，不消费模拟账本证明。"""

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal
from time import monotonic

from sqlalchemy import select

from app.models.fund import FundDividend, SourceRegistry
from app.services import fund_008888_history as history
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_nav import _current_grant
from app.services.fund_f03_nav_source import TS, SourceIssue, Transport, _ts_rows
from app.services.fund_rating_thematic_performance import cumulative_crosscheck, curve
from app.services.fund_ready_account import _holdings
from app.services.material_file_access import file_write_lock
from app.services.prediction_trial_v2 import save_once
from app.services.simulation_dividend_days import _DayPages, _validate
from app.services.simulation_recovery import check_storage

CODE = history.CODE
FUNDS = (CODE, *history.PEERS)
START = "2026-07-01"
HOME = PROJECT / ".local-runs" / "rating-series" / CODE
VERSION = "RATING_EX_DATE_1"
PERIOD_REVIEW_FROM = datetime(2026, 12, 20, 0, 30, tzinfo=ZONE)


def _require(ok, message):
    if not ok:
        raise SourceIssue(message)


def _days():
    days = [d for d in history._calendar() if START <= d <= history.AS_OF]
    _require(len(days) == 103 and days[0] == START and days[-1] == history.AS_OF, "CALENDAR_CHANGED")
    return days


def _binding(owner_hash, grant):
    return dict(version=VERSION, purpose="RATING", owner_hash=owner_hash, code=CODE,
                symbols=[history.SYMBOLS[f] for f in FUNDS], source=TS, grant=grant.fingerprint,
                as_of=history.AS_OF, cohort=history.MONTHLY)


def _control(session, days, cutoff):
    """核查已知实施记录的原始代码、日期及每份金额。缺少正例时不可发放通过结论。"""
    row = session.execute(
        select(FundDividend.fund_code, FundDividend.ex_date, FundDividend.cash_dividend)
        .join(SourceRegistry)
        .where(SourceRegistry.source_code == TS, FundDividend.process_status == "实施",
               FundDividend.ex_date.between(date.fromisoformat(days[0]), date.fromisoformat(days[-1])),
               FundDividend.cash_dividend > 0, FundDividend.fund_code.not_in(FUNDS),
               FundDividend.updated_at <= cutoff)
        .order_by(FundDividend.ex_date.desc(), FundDividend.fund_code).limit(1)
    ).first()
    _require(row and str(row[1]) in days, "POSITIVE_CONTROL_MISSING")
    return dict(symbol=row[0] + ".OF", day=str(row[1]), cash=str(row[2]))


def _no_network(*args):
    raise SourceIssue("MISSING_PAGE")


def _one_day(binding, grant, day, cutoff, *, transport=None, budget=lambda: None):
    """只共用分页解析与内容寻址原件。每个研究查询另绑定账号、用途、月份、分页及接收时刻。"""
    request = dict(binding=binding, day=day)
    path = HOME / "dates" / (digest(request) + ".json")
    held = read(path) if path.is_file() else None
    _require(held is not None or transport is not None, "NOT_COLLECTED")
    started = datetime.fromisoformat(held["started_at"]) if held is not None else now()
    _require(grant.verified <= started <= now(), "RECEIPT_TIME")
    # 只允许显式取件在没有回执时访问来源。保存过的清单缺页时不能把新旧页面拼起来。
    pages = _DayPages(HOME / "pages", started, {TS: grant}, _no_network if held is not None else transport, budget)
    target = date.fromisoformat(day)
    rows = _ts_rows(pages, "fund_div", {"ex_date": target.strftime("%Y%m%d")}, limit=500)
    symbols = _validate(rows, target, started.astimezone(ZONE).date(), pages.lengths)
    received = [datetime.fromisoformat(r["received_at"]) for r in pages.receipts]
    checked = datetime.fromisoformat(held["checked_at"]) if held is not None else now()
    _require(started <= min(received) <= max(received) <= checked <= now()
             and checked.astimezone(ZONE).date() == started.astimezone(ZONE).date()
             and (cutoff is None or checked <= cutoff), "LATE_OR_MIXED_PAGES")
    result = dict(request=request, started_at=started.isoformat(), checked_at=checked.isoformat(),
                  count=len(rows), symbols=digest(symbols),
                  pages=[r["receipt_sha256"] for r in pages.receipts])
    if held is None:
        save_once(path, result)
    else:
        _require(result == held, "RECEIPT_CHANGED")
    return rows, digest(result)


def _scope(session, at):
    grant = history._grant_info(session)
    _require(grant and {"fund_nav", "fund_div"} <= grant.apis and grant.verified <= at, "NO_PERMISSION")
    return grant, _binding(digest(history.owner_id()), grant)


def _seal_path(binding):
    return HOME / "groups" / (digest(binding) + ".json")


def _seal(binding, control, outputs):
    group = dict(binding=binding, control=control, dates=digest(outputs), count=len(outputs))
    path = _seal_path(binding)
    if path.is_file():
        previous = read(path)
        _require(all(previous[k] == v for k, v in group.items()), "GROUP_CHANGED")
    else:
        save_once(path, dict(group, checked_at=now().isoformat()))


def acquire(*, limit=3):
    """仅显式收取同一评分期缺少的目录，优先正例与期间首尾，再依次补最近缺日。"""
    _require(type(limit) is int and 1 <= limit <= 103, "LIMIT")
    check_storage()
    at = now()
    _require(history.OBSERVATION <= at < history.NEXT_MONTH, "REVIEW_PERIOD")
    days = _days()
    owner = history.owner_id()
    holdings = _holdings(owner, CODE)
    _require(holdings, "NO_POSITIVE_POSITION")
    history._inputs(at)
    engine = history.get_engine()
    with history._session(engine) as session:
        grant, binding = _scope(session, at)
        control = _control(session, days, at)
    _require(binding["owner_hash"] == digest(owner), "OWNER_CHANGED")
    for code in FUNDS:
        (events, count), _ = history._read_back(grant, code, "fund_div", at)
        _require(not events and not count, "EVENT_REVIEW_REQUIRED")
    order = list(dict.fromkeys([control["day"], days[0], *reversed(days)]))
    outputs, requests = {}, 0
    end = monotonic() + 180

    def budget():
        _require(monotonic() < end and now() < history.NEXT_MONTH, "BUDGET")

    def verify(g, api):
        return (_current_grant(engine, g, api) and g == grant and api == "fund_div"
                and history.owner_id() == owner)

    client = Transport(budget, verify_grant=verify)

    def fetch(g, api, params):
        nonlocal requests
        _require(requests < limit + 8 and verify(g, api), "REQUEST_LIMIT_OR_GRANT_CHANGED")
        requests += 1
        return client(g, api, params)

    try:
        with file_write_lock(HOME / "collect.lock", timeout_error="RATING_008888_BUSY"):
            for n, day in enumerate(order):
                if requests >= limit:
                    break
                if n and n % 25 == 0 and requests:
                    check_storage()
                    _require(_holdings(owner, CODE) == holdings, "HOLDINGS_CHANGED")
                rows, version = _one_day(binding, grant, day, None, transport=fetch, budget=budget)
                if day == control["day"]:
                    _require(_positive(rows, control), "POSITIVE_CONTROL_FAILED")
                outputs[day] = dict(count=len(rows), version=version)
            _require(verify(grant, "fund_div") and _holdings(owner, CODE) == holdings, "CONTEXT_CHANGED")
            check_storage()
            if len(outputs) == len(days):
                _seal(binding, control, outputs)
        return dict(as_of=history.AS_OF, checked=len(outputs), requests=requests, control=control["day"],
                    empty=sorted(k for k, v in outputs.items() if not v["count"]), proof=digest(outputs))
    finally:
        client.close()


def _positive(rows, control):
    return any(row["ts_code"] == control["symbol"] and row.get("div_proc") == "实施"
               and row.get("ex_date") == control["day"].replace("-", "")
               and row.get("div_cash") is not None and Decimal(str(row["div_cash"])) == Decimal(control["cash"])
               for row in rows)


def _catalogue(binding, grant, cutoff, control, group):
    """按实际收取时刻重开整组凭证。缺页、收取过晚或正对照失效均不能消除缺项。"""
    checked = datetime.fromisoformat(group["checked_at"])
    _require(group["binding"] == binding and group["control"] == control
             and checked <= cutoff <= now(), "GROUP_SCOPE_OR_TIME")
    days = _days()
    _require(control["day"] in days, "POSITIVE_CONTROL_MISSING")
    manifests, hits, empty = {}, {c: [] for c in FUNDS}, []
    for day in days:
        rows, version = _one_day(binding, grant, day, checked)
        if day == control["day"]:
            _require(_positive(rows, control), "POSITIVE_CONTROL_FAILED")
        if not rows:
            empty.append(day)
        # 份额后缀不符也要留待复核，不能以市场代码不同来排除疑似事件。
        for code in {r["ts_code"][:6] for r in rows}.intersection(FUNDS):
            hits[code].append(day)
        manifests[day] = dict(count=len(rows), version=version)
    _require(group["count"] == len(days) and group["dates"] == digest(manifests), "GROUP_CHANGED")
    return dict(control_date=control["day"], proof=digest(group), checked_at=group["checked_at"],
                rows=sum(v["count"] for v in manifests.values()), days=days, empty=empty, hits=hits)


def _crosscheck(code, inputs, grant, cutoff, days):
    """原月评使用的公开曲线只用于对照。缺留存和回放权时不得把历史观察用于正式计算。"""
    (events, n), div = history._read_back(grant, code, "fund_div", cutoff)
    _require(not events and not n, "DISTRIBUTION_EVENT_REVIEW")
    table, nav = history._read_back(grant, code, "fund_nav", cutoff)
    ref = inputs["performance"]["funds"][code]["public_curve_ref"]
    archive = history._archive(inputs, [ref], cutoff)
    _require(archive.original(ref)["url"] == f"https://fund.eastmoney.com/pingzhongdata/{code}.js",
             "CURVE_SOURCE_CHANGED")
    units, accum, notes = curve(archive, ref, code)
    _require(set(days) <= table.keys() & units.keys() & accum.keys() & notes.keys(), "NAV_COVERAGE")
    # 原接口另有休市季末报告点。逐项验后单列，不能把估值日历从 726 日扩大到 729 日。
    extra = sorted({d for d in table if days[0] <= d <= days[-1]} - set(days))
    for day in extra:
        point, d = table[day], date.fromisoformat(day)
        _require(day < START and d.weekday() >= 5 and d.month % 3 == 0 and d.day == monthrange(d.year, d.month)[1]
                 and history._visible(point, cutoff) and point.ts_code == history.SYMBOLS[code]
                 and point.unit_nav == point.accumulated_nav == point.adjusted_nav
                 and point.accumulated_dividend in (None, Decimal(0)), "EXTRA_NAV_REVIEW")
    tails = []
    for day in days:
        point = table[day]
        _require(history._visible(point, cutoff) and point.ts_code == history.SYMBOLS[code], "NAV_SCOPE_OR_TIME")
        _require(not notes[day] and point.unit_nav == point.accumulated_nav == point.adjusted_nav
                 and point.accumulated_dividend in (None, Decimal(0)), "ACTION_REVIEW")
        # 沿用月评原有精度规则。记录序列化尾差，不对净值做业务舍入。
        for field, value, public in (("unit", point.unit_nav, units[day]),
                                     ("accumulated", point.accumulated_nav, accum[day])):
            if cumulative_crosscheck(value, public):
                tails.append([field, day])
    proof = dict(nav=nav["receipt"], dividend=div["receipt"], public_curve=ref,
                 curve_method="HISTORICAL_COMPARISON_ONLY", curve_days=len(days),
                 serialization_tails=tails, source_rows=n, excluded_quarter_ends=extra)
    if cutoff >= PERIOD_REVIEW_FROM:
        # 和独立的同类收益回放使用相同日期、原始精度和顺序，便于核对实际使用的序列。
        _require(all(str(getattr(table[d], "nav_date", None)) == d for d in [*days, *extra]), "NAV_SCOPE_OR_TIME")
        proof["adjusted_curve"] = digest([[d, str(table[d].adjusted_nav)] for d in days])
    return proof


def _period_review(key, grant, days, reports, recent, held, checks, summary):
    """报告明确说明的期间与除息目录无命中的期间分开记。两者均不签发现金事件证明。"""
    history_check = checks.get("fund_history", {})
    receipt = history_check.get("empty_dividends", {}).get(key, {})
    permitted = held.get("reason") == "REPORT_CORROBORATION_EVENT_REVIEW"
    # 只引用这次按份额重读过的定期报告和授权。不能把别的份额、旧版本或未经核实的日期拼进来。
    _require((permitted or held.get("reason") == "REPORT_CORROBORATION_RIGHTS_AND_EVENT_REVIEW")
             and receipt.get("report") and held.get("originals") == [receipt["report"]]
             and history_check.get("grant") == grant.fingerprint and receipt.get("source_version") == history.MONTHLY
             and receipt.get("receipt") == summary["dividend"] and summary["source_rows"] == 0
             and reports and recent and reports + recent == days
             and recent[0] == START and reports[-1] == "2026-06-30", "PERIOD_BINDING_REVIEW")
    evidence = dict(report_from=reports[0], report_through=reports[-1], report_version=receipt["report"],
                    report_replay_permitted=permitted, directory_from=recent[0], directory_through=recent[-1],
                    unconfirmed_days=len(recent), first_unconfirmed=recent[0], last_unconfirmed=recent[-1],
                    event_coverage=False)
    version = digest([key, history.MONTHLY, grant.fingerprint, evidence, summary["directory_proof"],
                      summary["nav"], summary["adjusted_curve"], summary["dividend"], summary["public_curve"]])
    summary["period_evidence"] = evidence
    remaining = "" if permitted else "前段报告缺评分复用许可。"
    summary["local_verification"] = dict(
        status="EVENT_PROOF_REQUIRED", version=version,
        basis=(f"{days[0]} 至 {days[-1]} 共 {len(days)} 个交易日，单位净值、累计净值和复权净值逐日相符。"
               f"定期报告记载，截至 {reports[-1]} 的 {len(reports)} 个交易日内未分红。"
               f"后 {len(recent)} 个交易日的除息目录未列出本份额。"),
        remaining=(remaining + f"{recent[0]} 至 {recent[-1]} 仍缺获准用于评分的分配及实施记录或未分配证明。"
                   "复权收益单独核算，不能据此认定零分红。"))


def _other_series(available, inputs, days):
    """分开报告已见记录、许可范围与实际可用日期。央行挂牌表不直接转成税后日序列。"""
    checks = available.setdefault("_rating_checks", {})
    for field in ("cash_rate", "official_benchmark"):
        prior = checks.setdefault(field, dict(status="NOT_CHECKED"))
        held = available.get("_observations", {}).get(field, {})
        accepted = set(available.get(field, ())).intersection(days)
        observed = set(held.get("dates", ())).intersection(days) - accepted
        gaps = [d for d in days if d not in accepted | observed]
        requirements = []
        if field == "cash_rate":
            refs = [inputs["performance"][k] for k in ("cash_rate_ref", "cash_rate_directory_ref")]
            if len(accepted) < len(days):
                requirements = ["CONTRACT_CASH_SOURCE_AND_CHANGES", "AFTER_TAX_BASIS",
                                "DAY_COUNT_AND_HOLIDAY_ACCRUAL"]
        else:
            refs = list(held.get("originals", ()))
            if gaps:
                requirements.append("ISSUER_C_SHARE_COMPOSITE_DAILY_LEVELS")
        if prior["status"] == "NO_PERMISSION" or observed:
            requirements.append("SOURCE_RATING_REPLAY_RIGHTS")
        if prior["status"] == "NO_PERMISSION":
            prior.setdefault("reason", "需核基金合同、历史利率、税后口径、计提日和研究使用许可。"
                             if field == "cash_rate" else "需补官网未见的日期并核组合基准的研究使用许可。")
        prior["series"] = dict(required_days=len(days), observed_unapproved_days=len(observed),
                               eligible_days=len(accepted), unobserved_days=len(gaps),
                               first_gap=gaps[0] if gaps else None, last_gap=gaps[-1] if gaps else None,
                               references=refs, needs=requirements)


def _check_share(session, inputs, grant, cutoff, days, catalog, available, code):
    key = "dividend" if code == CODE else "dividend:" + code
    nav_key = key.replace("dividend", "nav")
    checks = available["_rating_checks"]
    prior = checks.get(key, {})
    if (prior.get("status") == "CHECKED"
            or (prior.get("status") == "EX_DATE_CHECKED_NOTICE_AND_RIGHTS_REQUIRED"
                and prior.get("directory_proof") == catalog["proof"])):
        return
    held = available.get("_observations", {}).get(key, {})
    accepted = set(available.get(key, ())).intersection(days)
    recent = catalog["days"]
    reports = sorted(set(held.get("dates", ())).intersection(days) - accepted)
    summary = dict(required_days=len(days), eligible_days=len(accepted), observed_unapproved_days=len(reports),
                   report_days=len(reports), directory_days=len(recent), directory_empty=len(catalog["empty"]),
                   directory_rows=catalog["rows"], directory_proof=catalog["proof"],
                   control_date=catalog["control_date"], checked_at=catalog["checked_at"],
                   event_hits=catalog["hits"][code], zero_inferred=False, accepted=False,
                   needs=["PERIOD_DISTRIBUTION_AND_IMPLEMENTATION_NOTICES", "HISTORICAL_CURVE_REPLAY_RIGHTS"])
    if held.get("reason") == "REPORT_CORROBORATION_RIGHTS_AND_EVENT_REVIEW":
        summary["needs"].append("REPORT_REPLAY_RIGHTS")
    try:
        _require(not catalog["hits"][code], "DIVIDEND_EVENT_FOUND")
        _require(not catalog["empty"], "EX_DATE_UNVERIFIED")
        _require(set(days) <= set(available.get(nav_key, ())), "NAV_REVIEW")
        _require(not session.scalar(select(FundDividend.fund_code).where(
            FundDividend.fund_code == code, FundDividend.updated_at <= cutoff,
            FundDividend.ex_date.between(date.fromisoformat(days[0]), date.fromisoformat(days[-1]))
        ).limit(1)), "REGISTERED_EVENT_REVIEW")
        proof = _crosscheck(code, inputs, grant, cutoff, days)
        summary.update(proof)
        summary["status"] = "EX_DATE_CHECKED_NOTICE_AND_RIGHTS_REQUIRED"
        summary["reason"] = "已按估值日核除息目录和净值。仍需分配公告、实施或未分配证明和原件研究复用许可。"
        # 留存两段各自的依据。只有观察通过，仍在 missing 中，不写入 available[key]。
        if (held.get("kind") == "REPORT_CORROBORATION" and held.get("event_coverage") is False
                and reports == [d for d in days if d < START] and not accepted):
            if cutoff >= PERIOD_REVIEW_FROM:
                _require(not set(days).intersection(
                    available.get("_observations", {}).get(nav_key, {}).get("dates", ())), "NAV_REVIEW")
                _period_review(key, grant, days, reports, recent, held, checks, summary)
            held.update(dates=days, kind="REPORT_AND_EX_DATE_REVIEW", reason=summary["status"],
                        segments=[dict(first=reports[0], last=reports[-1], reason=held["reason"],
                                       originals=held["originals"]),
                                  dict(first=recent[0], last=recent[-1], reason=summary["status"],
                                       originals=[catalog["proof"], proof["dividend"], proof["nav"],
                                                  proof["public_curve"]])],
                        originals=[*held["originals"], catalog["proof"], proof["dividend"], proof["nav"],
                                   proof["public_curve"]])
            summary["observed_unapproved_days"] = len(days)
    except SourceIssue as exc:
        summary["status"] = str(exc)
    except (KeyError, TypeError, ValueError, ArithmeticError, RuntimeError, FileNotFoundError):
        summary["status"] = "CURVE_OR_RECEIPT_REVIEW"
    checks[key] = summary


def apply_existing(session, scope, cutoff, dates, available):
    """在既有月评的历史资料检查后执行。绑定、许可或时间不符时绝不重签，也不联网。"""
    if (scope.fund_code != CODE or not dates or dates[-1] != history.AS_OF
            or not history.OBSERVATION <= cutoff < history.NEXT_MONTH or cutoff > now()
            or stamp(scope.cutoff) != stamp(cutoff) or scope.owner_hash != digest(history.owner_id())):
        return
    days = history._calendar()
    if [day for day in dates if day >= history.START] != days:
        return
    try:
        grant, binding = _scope(session, cutoff)
        _require(binding["owner_hash"] == scope.owner_hash, "OWNER_CHANGED")
        path = _seal_path(binding)
        if not path.is_file():
            return
        group = read(path)
        if datetime.fromisoformat(group["checked_at"]) > cutoff:
            return
        inputs = history._inputs(cutoff)["r5_inputs"]
        _other_series(available, inputs, days)
        control = _control(session, _days(), cutoff)
        catalog = _catalogue(binding, grant, cutoff, control, group)
        _require(_scope(session, cutoff) == (grant, binding), "CONTEXT_CHANGED")
        for code in FUNDS:
            _check_share(session, inputs, grant, cutoff, days, catalog, available, code)
    except (SourceIssue, KeyError, ValueError, TypeError, ArithmeticError, RuntimeError, FileNotFoundError) as exc:
        status = str(exc) if isinstance(exc, SourceIssue) else "RECEIPT_REVIEW"
        available.setdefault("_rating_checks", {})["distribution_directories"] = dict(
            status=status, accepted=False, zero_inferred=False)
