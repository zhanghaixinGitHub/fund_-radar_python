"""002112 月评中 001728 的真实披露节奏和同日可比性。只读，不签发分数。"""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.integrations.tushare import TushareIntegrationError
from app.services import fund_002112_peer_trial as peer
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav_source import TS, SourceIssue
from app.services.fund_rating_period import last_completed_month

NAME = "银华战略新兴灵活配置定期开放混合型发起式证券投资基金"
SINCE = datetime(2026, 12, 19, 9, 40, tzinfo=ZONE)
# 已核对的 fund_basic 单份原件，成立于 2015-08-27。目录身份变化须重核运作条款。
PROFILE = "27618500d7a7a37c42f8157bd26281ac4ff9dfdd5db4ac9d901e55d732a0b087"
RULE = {
    "version": "001728-2026-11-26-v1",
    "purpose": "RULE_REFERENCE_ONLY",
    "prospectus": "https://fund.eastmoney.com/gonggao/001728,AN202611261832051181.html",
    "prior": "https://static.cninfo.com.cn/finalpage/2024-09-27/1221309024.PDF#page=91",
    "terms": "封闭期每周至少一次。开放日、附加管理费评价日及半年末、年末均核次日披露。",
}
TRIGGERS = ("NEW_RATING_MONTH_OR_COHORT", "NEW_AUTHORIZED_NAV_OR_CORRECTION",
            "OPENING_NOTICE_OR_TERMS_CHANGED", "PUBLICATION_PROOF_CHANGED", "GRANT_OR_BINDING_CHANGED")


def _subject(at, days, snapshot=None):
    """重新核验登记后实际收件。旧库只能暴露冲突，不能提供可比点。"""
    from app.services.fund_002112_authorized_nav import _load

    calendar_days, _, selected, conflicts, evidence = _load(at, snapshot=snapshot)
    peer._check(calendar_days == days, "CALENDAR_CHANGED")
    return set(selected), conflicts, evidence["receipt"]


def _originals(at, scope=None, snapshot=None):
    # 沿用原有整套凭据、授权和本人正份额复验。禁止缺件时联网。
    grant, binding, days = peer._context(at)
    if scope is not None:
        peer._check(scope.fund_code == peer.CODE and binding["owner_hash"] == scope.owner_hash
                    and datetime.fromisoformat(scope.cutoff) == at, "BINDING_CHANGED")
    if snapshot is not None:
        peer._check(snapshot.grants.get(TS) == grant, "GRANT_CHANGED")
    verified, table = peer._review(grant, binding, days, at, with_table=True)
    proofs = verified["receipts"]
    peer._check(proofs[0]["api"] == "fund_basic"
                and proofs[0]["sha256"] == PROFILE and proofs[1]["api"] == "fund_nav", "PROOF_CHANGED")
    evidence = {k: verified[k] for k in ("dossier", "proof", "anchor", "checked_at", "receipts")}
    return days, table, dict(evidence, calendar=binding["calendar"])


def _coverage(expected, available):
    missing = sorted(set(expected) - available)
    return dict(expected=len(expected), observed=len(expected) - len(missing), missing=len(missing),
                missing_hash=digest(missing))


def _pairs(dates, step, common):
    # 在完整日历上先建窗口，再检查两个端点。绝不将缺月左右两个实点拼成“一个月”。
    pairs = list(zip(dates, dates[step:], strict=False))
    return _coverage(pairs, {(a, b) for a, b in pairs if a in common and b in common})


def _cadence(days, visible, table):
    weeks, months = defaultdict(list), defaultdict(list)
    for d in days:
        day = date.fromisoformat(d)
        weeks[day.isocalendar()[:2]].append(d)
        months[d[:7]].append(d)
    # 成立月为八月，每三个月末五个沪深工作日为标准开放期。仅核常规日历，不推定实际申赎状态。
    groups = [v for month, v in months.items() if int(month[-2:]) in (2, 5, 8, 11)]
    opened = {d for v in groups for d in v[-5:]}
    fee = {v[-6] for v in groups if len(v) >= 6}
    halves = {f"{year}-{end}" for year in range(int(days[0][:4]), int(days[-1][:4]) + 1)
              for end in ("06-30", "12-31") if days[0] <= f"{year}-{end}" <= days[-1]}
    special = opened | fee | halves
    later = sorted(d for d in special & visible if table[d].ann_date > date.fromisoformat(d) + timedelta(days=1))
    full = [v for v in weeks.values() if days[0] not in v and days[-1] not in v]
    closed = [v for v in full if not opened.intersection(v)]
    counts = Counter(len(set(v) & visible) for v in weeks.values())
    return dict(
        raw_rows=len(table), off_calendar=sorted(visible - set(days)), trading_dates=_coverage(days, visible),
        week_segments=_coverage([v[-1] for v in weeks.values()], visible),
        interior_weeks=_coverage([v[-1] for v in full], visible),
        weeks_without_scheduled_open_days=_coverage([v[-1] for v in closed], visible),
        points_per_week={str(k): counts[k] for k in sorted(counts)},
        scheduled_open_days=_coverage(opened, visible), fee_evaluation_days=_coverage(fee, visible),
        half_year_and_year_ends=_coverage(halves, visible), announcement_date_review=later,
        missing_scheduled_dates=sorted(special - visible), notice_exceptions_checked=False,
        # 周末点只统计区间各周最后一个交易日有无实值，未判断每个自然周的实际公告时刻。
        basis="LAST_SESSION_IN_EACH_ISO_WEEK_SEGMENT", compliance_confirmed=False,
    )


def _compare(days, table, subject, at):
    visible = {d for d, r in table.items() if r.ann_date and r.nav_date <= r.ann_date < at.date()
               and r.accumulated_nav and r.accumulated_nav.is_finite() and r.accumulated_nav > 0}
    common = visible.intersection(subject, days)
    ends = list({d[:7]: d for d in days}.values())
    peer._check(len(ends) == 37 and days == sorted(set(days)), "MONTH_END_CALENDAR")
    endpoints = [ends[0], ends[-13], ends[-1]]
    comparison = dict(trading_dates=_coverage(days, common), daily=_pairs(days, 1, common),
                      month_ends=_coverage(ends, common), monthly=_pairs(ends, 1, common),
                      annual=_pairs(ends, 12, common), return_endpoints=_coverage(endpoints, common),
                      return_dates=endpoints, common_dates_hash=digest(sorted(common)))
    frequency = _cadence(days, visible, table)
    gaps = dict(missing_month_ends=sorted(set(ends) - common), missing_return_endpoints=sorted(set(endpoints) - common),
                peer_missing_days=len(set(days) - visible), subject_missing_days=len(set(days) - subject),
                unverified_dates=sorted(set(table) - visible), publication_review=frequency["announcement_date_review"],
                outstanding=["PEER_GROUP_AND_DIVIDENDS", "EXACT_DAILY_RISK", "COMPLETE_STABILITY_WINDOWS"])
    if not comparison["daily"]["missing"]:
        gaps["outstanding"].remove("EXACT_DAILY_RISK")
    if not comparison["monthly"]["missing"] and not comparison["annual"]["missing"]:
        gaps["outstanding"].remove("COMPLETE_STABILITY_WINDOWS")
    if gaps["missing_return_endpoints"]:
        gaps["outstanding"].append("EXACT_RETURN_ENDPOINTS")
    return frequency, comparison, gaps


def review(at, *, scope=None, snapshot=None):
    """按当前轮北京时间重放。只判断证据能支持哪些区间，不缩小原比较组或放宽正式评分。"""
    base = dict(fund_code=peer.CODE, peer=peer.PEER, name=NAME, as_of=None, ready=False,
                purpose="RATING_COVERAGE_ONLY", network_requests=0, production_writes=0,
                cohort_changed=False, interpolated=0, daily_waived=False, published=False,
                usage={}, frequency={}, comparison={}, gaps={}, evidence={}, triggers=list(TRIGGERS))
    try:
        peer._check(isinstance(at, datetime) and at.tzinfo and at <= now(), "INVALID_CUTOFF")
        at = at.astimezone(ZONE)
        base["as_of"] = str(last_completed_month(at.date()))
        peer._check(base["as_of"] == peer.END, "NEW_MONTH_EVIDENCE_REQUIRED")
        days, table, evidence = _originals(at, scope, snapshot)
        subject, conflicts, version = _subject(at, days, snapshot)
        frequency, comparison, gaps = _compare(days, table, subject, at)
        gaps["subject_conflicts"] = conflicts
        usage = {"frequency": "OBSERVATION_ONLY", "risk": "EXACT_DAILY_REQUIRED",
                 "stability": "EXACT_MONTH_END_PAIRS_ONLY",
                 "return": "MISSING_ENDPOINTS" if gaps["missing_return_endpoints"] else "ENDPOINTS_ONLY"}
        base.update(status="FREQUENCY_REVIEWED", frequency=frequency, comparison=comparison, usage=usage,
                    gaps=gaps, evidence=dict(evidence, subject=version, rule=dict(RULE)))
        base["review_hash"] = digest(base)
        return base
    except SourceIssue as exc:
        return dict(base, status=str(exc))
    except (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError, OSError,
            SQLAlchemyError, TushareIntegrationError):
        return dict(base, status="INPUT_REVIEW")


def worklist(snapshot, scope, at, dates):
    """落在 peer_group 复核项内。不能把单只同类塞进已齐的比较组或派成 514 个补抓任务。"""
    item = review(at, scope=scope, snapshot=snapshot)
    result = dict(status=item["status"], accepted=False, peer=peer.PEER, purpose=item["purpose"],
                  triggers=item["triggers"], network_requests=0, retry_daily=False)
    if item["status"] != "FREQUENCY_REVIEWED":
        return dict(result, action="CHECK_CURRENT_MONTH_BINDING_AND_ORIGINALS")
    if item["evidence"]["calendar"] != digest(dates):
        return dict(result, status="CALENDAR_CHANGED", action="CHECK_COMMON_CALENDAR")
    gaps, comp = item["gaps"], item["comparison"]
    windows = {k: [v["observed"], v["expected"]] for k, v in comp.items() if isinstance(v, dict)}
    actions = dict(
        return_endpoints="CHECK_EXACT_ENDPOINTS" if gaps["missing_return_endpoints"] else "CHECK_GROUP_AND_DIVIDENDS",
        risk="WAIT_FOR_VERIFIED_DAILY_SERIES" if comp["daily"]["missing"] else "CHECK_GROUP_AND_DIVIDENDS",
        stability="WAIT_FOR_EXACT_MONTH_ENDS" if gaps["missing_month_ends"] else "CHECK_GROUP_AND_DIVIDENDS",
    )
    return dict(result, action="REVIEW_ON_EVIDENCE_CHANGE", review_hash=item["review_hash"],
                usage=item["usage"], observed_and_expected=windows, actions=actions, gaps=gaps,
                disclosure={k: [v["observed"], v["expected"]] for k, v in item["frequency"].items()
                            if isinstance(v, dict) and "expected" in v}, daily_waived=False)
