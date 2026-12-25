"""008888 截点内的独立核对。只读已登记原件，不用区间回执补签单日首收。"""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.services import fund_008888_etf_roster as membership
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_source as series
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import _unique
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_sources_receipts import Proofs, check, path_for, receipt
from app.services.material_file_access import original_bytes


def _request(field, days):
    # 正式补件器按这三种精确请求查日净值、两日复权净值及两日份额。不能拿六日查询换签。
    if field == "fd_share":
        return series.query("fund_share", chip.TARGET, days)
    check(field in {"unit_nav", "adj_nav"}, "WRONG_BASIS")
    query = series.query("fund_nav", chip.TARGET, days)
    return dict(query, fields=["ts_code", "ann_date", "nav_date", field])


def _daily_original(field, days, grant, cutoff):
    req = _request(field, days)
    if series.disabled(req["api"], days):
        from app.services.fund_f03_sources import Unavailable

        raise Unavailable("PAID_API_DISABLED")
    check(req["api"] in grant["apis"], "DENIED")
    latest = chip._latest(req)
    if not latest.is_file():
        raise FileNotFoundError
    item = read(latest)
    check(all(item[k] == v for k, v in req.items()) and receipt(digest(item)) == item
          and item["file"] == f"raw/{item['sha256']}.json", "VERSION_CHANGED")
    seen = datetime.fromisoformat(item["received_at"])
    check(stamp(grant["valid_from"]) <= stamp(seen) < stamp(cutoff), "LATE")
    check(max(cutoff, chip.now()) < min(datetime.fromisoformat(item["expires_at"]),
                                        seen + timedelta(days=grant["retention"])), "EXPIRED")
    path = path_for(item["sha256"])
    check(0 < path.stat().st_size <= series.LIMIT, "TRUNCATED")
    doc = json.loads(original_bytes(path, expected_hash=item["sha256"]), object_pairs_hook=_unique)
    data, fields = doc["data"], req["fields"]
    check(type(doc["code"]) is int and doc["code"] == 0 and data["fields"] == fields
          and data["has_more"] is False and type(data["items"]) is list
          and 0 < len(data["items"]) <= len(days), "TRUNCATED")
    values = {}
    for raw in data["items"]:
        check(isinstance(raw, list) and len(raw) == len(fields) and raw[0] == chip.TARGET, "WRONG_SHARE")
        day = date.fromisoformat(raw[-2])
        key = day.isoformat()
        check(key in days and key not in values and raw[-2] == day.strftime("%Y%m%d"), "WRONG_BASIS")
        check(datetime.combine(day, time(15), ZONE) <= seen, "LATE")
        if field != "fd_share":
            ann = date.fromisoformat(raw[1])
            check(raw[1] == ann.strftime("%Y%m%d") and day <= ann <= seen.astimezone(ZONE).date()
                  and ann < cutoff.astimezone(ZONE).date(), "NOT_PUBLISHED")
        value = raw[-1]
        check(type(value) in (float, int) and Decimal(str(value)).is_finite() and value > 0, "UNVERIFIED")
        values[key] = str(value)
    return values, item


def daily_components(ctx, cutoff):
    """每个分项独立列出已见日期。两日回执只有一行时，只保留那一日的水平值。"""
    days, grant = ctx["days"][-2:], ctx["grant"]
    checks, originals, gaps = {}, [], {}
    for field in ("unit_nav", "fd_share", "adj_nav"):
        required = days[-1:] if field == "unit_nav" else days
        try:
            actual = grant if field == "fd_share" else series.grant_at(cutoff, series.NavProvider)
            check(actual["version"] == grant["version"], "DENIED")
            values, item = _daily_original(field, required, actual, cutoff)
            checks[field] = values
            originals.append(item)
            if set(values) != set(required):
                gaps[field] = dict(reason="MISSING_DATES", dates=sorted(set(required) - values.keys()))
        except chip.INVALID as exc:
            reason = "MISSING" if isinstance(exc, FileNotFoundError) else chip._reason(exc)
            gaps[field] = dict(reason=reason, dates=required)
    return dict(checked=checks, gaps=gaps, grant=grant["version"]), originals


def compare_daily(components, series_values):
    """只比较同日期、同单位的数据。独立回执缺行不算反证，确有冲突必须停止采用。"""
    for field, rows in components["checked"].items():
        source = series_values.get("fund_share" if field == "fd_share" else "fund_nav")
        if source is not None:
            for day, value in rows.items():
                matched = source[day] if field == "fd_share" else source[day][field]
                check(Decimal(value) == Decimal(str(matched)), "CONFLICT")


def identity(ctx, cutoff, basic, ref):
    """本次登记、已披露报告和逐日身份分别表达。当前同基准不证明过去每天相同。"""
    days = ctx["days"][-2:]
    row = dict(basic, receipt=ref["receipt"], sha256=ref["raw_sha256"],
               checked_at=ref["checked_at"], received_at=ref["received_at"])
    group = membership.roster(*(date.fromisoformat(day) for day in days), cutoff, {chip.TARGET: row})
    check(chip.TARGET in group["current_matches"], "WRONG_BASIS")
    proof = group["sources"]
    dated = rolling._coverage(ctx, group, cutoff, series.HOME)[chip.TARGET]
    return dict(index=membership.INDEX, current_match=True,
                report_end=group["details"][chip.TARGET]["latest_report_end"],
                report_covers_pair=chip.TARGET in group["eligible"],
                dated=[day for day in days if day in dated],
                proof=digest([proof["index"], proof["review"], proof[chip.TARGET]]))


def _detail(result):
    days, detail = result["days"], result["details"]
    check(len(days) == len(set(days)) == 6 and days == sorted(days)
          and result["status"] == "CAPTURED" and result["formal"] is False, "WRONG_BASIS")
    codes = series.ETFS
    shares = detail["shares"]["by_code"]
    estimates = detail["estimated"]
    rows = []
    for d, basket in zip(days[1:], detail["top10"]["daily"], strict=True):
        breadth = basket["breadth"]
        check(breadth["date"] == d, "WRONG_BASIS")
        etf = detail["etf"]["daily"][d] or {}
        deltas = [shares.get(code, {}).get("daily", {}).get(d, {}).get("delta_10k") for code in codes]
        estimated = estimates["daily"][d]["total_10k_cny"] if estimates and None not in deltas else None
        rows.append([d, *deltas, f"{Decimal(estimated):.2f}" if estimated is not None else None,
                     etf.get("turnover_cny"), basket["turnover_cny"] if breadth["matched"] == 10 else None])
    return dict(base=days[0], columns=["交易日", *(code + " 增减万份" for code in codes),
                                     "样本估算万元", "159995 成交元", "披露前十成交元"],
                by_day=rows, benchmark=membership.INDEX, current_matches=result["current_matches"],
                dated_membership=detail["dated_membership"],
                first_close_overlap=result["overlap_checks"].get(chip.TARGET, []),
                formal=False, actual_cash_flow=False, industry_flow=None,
                limits="逐日身份含基数日。区间收件不补签首收。份额按各自净值估算，成交及份额不代表行业净流入。")


def review(directory, state, *, guard):
    """复用原窗口的逐份验证，再核封存版本。缺窗口时不拼用其他批次的明细。"""
    guard()
    try:
        scope = scope_of(state)
        cutoff = datetime.fromisoformat(scope.cutoff)
        check(scope == scope_of(read(directory / "run.json")) and scope.fund_code == chip.CODE, "DENIED")
        part = rolling.daily_view(directory, cutoff, cutoff)
        brief, sources = part["brief"], part["sources"]
        keys = ("through", "daily", "basis", "verified_each_day", "sample_10k", "by_fund_10k", "industry_status")
        compact = dict(version=digest([brief, sources]), **{k: brief[k] for k in keys})
        if brief["status"] != "CAPTURED":
            return dict(compact, status="REVIEW", formal=False, gaps=brief["gaps"])
    except chip.INVALID:
        return {}
    guard()
    try:
        ctx = series.context(cutoff)
        sealed = read(Proofs(series.HOME).path("windows", digest(ctx)))
        check(digest(sealed) == sources["window"] and sealed["scope"] == digest(ctx)
              and sealed["days"] == ctx["days"] and ctx["owner_hash"] == scope.owner_hash, "VERSION_CHANGED")
        result = dict(compact, **_detail(sealed))
    except chip.INVALID:
        return {}
    guard()
    return result
