"""到期核对复用原综合预测已经核准的估值日历，不退回普通境内产品假设。"""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from sqlalchemy import text

from app.db.session import get_engine
from app.services.direction_1d_protocol import ZONE
from app.services.fund_f03_rating import history_eligibility
from app.services.prediction_contract import PredictionFailure, fingerprint, policy_for_record, target_dates


def is_estimated_target(record):
    flags = ("estimated_target", "estimated_end_date", "estimatedTarget", "estimatedEndDate")
    kinds = ("record_kind", "output_kind", "kind", "status", "endDateStatus", "endDateBasis")
    return any(record.get(key) for key in flags) or any(
        record.get(key) in {"ESTIMATED_OUTLOOK", "ESTIMATED_SAVED", "ESTIMATED"} for key in kinds)


def outcome_inputs(prediction, data, *, start_day, end_day, due_before, now):
    """按原预测实际日期核完整区间。日历缺首尾不能缩短区间，公告或接收晚于本次核查不能提前用。"""
    if is_estimated_target(prediction) or end_day >= due_before:
        raise PredictionFailure("OUTCOME_NOT_DUE", "OUTCOME", "预计日期或尚未到期，保留原预测待核")
    calendar = data.get("calendar")
    if (not calendar or not calendar.calendar_id or not calendar.source_hash
            or not calendar.coverage_start <= start_day <= end_day <= calendar.coverage_end
            or prediction.get("endDate") and (prediction["endDate"] != str(end_day)
                                               or prediction.get("endDateStatus", "RESOLVED") != "RESOLVED")):
        raise PredictionFailure("OUTCOME_CALENDAR_REQUIRED", "OUTCOME", "正式估值日历或原目标日期尚未核实")
    dates = [d for d in calendar.sessions if start_day <= d <= end_day]
    if not dates or dates[0] != start_day or dates[-1] != end_day:
        raise PredictionFailure("OUTCOME_ENDPOINT_MISSING", "OUTCOME", "正式日历缺少原起点或目标日，不能退到相邻日期")
    today = now.astimezone(ZONE).date()
    selected = set(dates)
    nav, known_by = {}, None
    for row in data["navs"]:
        day = row["nav_date"]
        if day not in selected or row["updated_at"] > now:
            continue
        published = row.get("source_published_at")
        announced = row.get("ann_date")
        if published and published > now or announced and announced > today:
            continue
        value = row["unit_nav"]
        if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
            raise PredictionFailure("OUTCOME_INVALID_NAV", "OUTCOME", "所需估值日缺少有效的实际净值")
        if day in nav and nav[day] != value:
            raise PredictionFailure("OUTCOME_NAV_CONFLICT", "OUTCOME", "同一估值日净值不一致，保留待核")
        nav[day] = value
        if day == end_day:
            # 没有公开时间的旧记录仅以实际收到净值的日期作最迟可知日，不回填披露时刻。
            received_day = row["updated_at"].astimezone(ZONE).date()
            known_by = published.astimezone(ZONE).date() if published else announced or received_day
    state = history_eligibility(dict(status="RESOLVED", end_date=end_day), day=today, official_end=dates[-1],
                                nav_date=end_day if end_day in nav else None, published_on=known_by)
    if state != "DUE_FOR_REVIEW" or start_day not in nav:
        raise PredictionFailure("OUTCOME_WAITING_NAV", "OUTCOME", "首尾实际净值尚未到齐或日期不符")
    return dates, nav


def restored_calendar(prediction):
    """从同一预测的不可变快照重建原日历，并严格复核全部目标日期与摘要。

    只用于历史结果核对；不采集、不生成、不修改原预测。普通旧方法返回None，
    缺失、错基金、原文摘要或日历发生变化时保留明确等待，不套用最新基金资料。
    """
    # 先于待公布正式日历的补解析，以免把估算日期写入原预测的正式目标回执。
    if is_estimated_target(prediction):
        raise PredictionFailure("OUTCOME_ESTIMATED_ONLY", "OUTCOME", "预计日期只能作参考，继续等正式估值日")
    if prediction.get("generationMethod") != "COMPREHENSIVE":
        return None
    try:
        ref = prediction["featureSnapshot"]
        if ref["fundCode"] != prediction["fundCode"]:
            raise ValueError("SNAPSHOT_FUND")
        with get_engine().connect() as c:
            c.execute(text("SET TRANSACTION READ ONLY"))
            row = c.execute(
                text("SELECT fund_code,knowledge_cutoff,content_hash,payload FROM prediction_feature_snapshot "
                     "WHERE snapshot_id=:id"), {"id": ref["inputSnapshotId"]}
            ).mappings().one()
        return verified_calendar(prediction, row)
    except PredictionFailure:
        raise
    except (KeyError, ValueError, TypeError) as error:
        raise PredictionFailure(
            "OUTCOME_ORIGINAL_CALENDAR_UNVERIFIED", "CALENDAR", "原综合预测的日历来源未通过核对，保留原预测等待",
            details={"fundCode": prediction.get("fundCode"), "reason": str(error)[:160]},
        ) from error


def _original_calendar(prediction, data, cutoff):
    """008888 早期快照只存年度日历组合摘要。仅剥离后来追加的整年，修订或缺年仍拒收。"""
    from app.repositories.direction_1d import profiles
    from app.services.comprehensive_multi_prediction import review_calendar
    from app.services.prediction_features import public_calendar
    from app.services.trading_calendar import load_live_calendars

    if (prediction["fundCode"] != "008888" or data.get("calendar_evidence")
            or prediction.get("calendarId") != "CN_FUND_SSE_ASSUMPTION_V1"):
        return review_calendar(data, prediction["fundCode"], cutoff)
    # 单独查基金及登记来源，避免旧版 read_fund_data 在日历核对时归档行情。
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        rows = profiles(conn, [prediction["fundCode"]])
        if (len(rows) != 1 or rows[0]["status"] != "ACTIVE" or not conn.execute(text(
                "SELECT enabled FROM source_registry WHERE source_code=:code"),
                {"code": rows[0]["source_code"]}).scalar_one_or_none()):
            raise ValueError("OUTCOME_ORIGINAL_FUND_UNAVAILABLE")
    current = public_calendar(rows[0])
    expected = prediction["calendarHash"]
    if current.source_hash == expected:
        return current
    if (data.get("window") or {}).get("calendar_version") != expected:
        raise ValueError("OUTCOME_ORIGINAL_CALENDAR_CHANGED")
    years = load_live_calendars()
    hashes = [year.content_hash for year in years]
    if fingerprint(hashes) == current.source_hash:
        for count in range(1, len(years)):
            if fingerprint(hashes[:count]) == expected:
                sessions = tuple(day for year in years[:count] for day in year.sessions)
                return replace(current, sessions=sessions, coverage_end=years[count - 1].definition.coverage_end,
                               source_hash=expected)
    raise ValueError("OUTCOME_ORIGINAL_CALENDAR_CHANGED")


def verified_calendar(prediction, row):
    """验证原快照与原周期一致；独立函数方便验证错基金、篡改、跨期和日历修订。"""
    from app.services.fund_prediction_snapshot_compat import checked_snapshot

    if row["fund_code"] != prediction["fundCode"] or row["content_hash"] != prediction["featureHash"]:
        raise ValueError("OUTCOME_SNAPSHOT_IDENTITY")
    source = checked_snapshot(row["payload"], row["content_hash"])
    data, review = source["data"], source["review"]
    cutoff = datetime.fromisoformat(data["as_of"])
    if (
        data["fund_code"] != prediction["fundCode"]
        or cutoff != row["knowledge_cutoff"]
        or cutoff > datetime.fromisoformat(prediction["generatedAt"])
        or fingerprint(review) != prediction["reviewHash"]
        or review.get("horizon_id") != prediction["horizonId"]
    ):
        raise ValueError("OUTCOME_ORIGINAL_PERIOD_OR_REVIEW")
    calendar = _original_calendar(prediction, data, cutoff)
    dates = target_dates(calendar, cutoff, prediction["horizonId"], policy=policy_for_record(prediction))
    fields = ("baseNavDate", "startDate", "endDate", "horizonId", "calendarId", "calendarHash", "targetDefinitionId")
    if any(dates.get(k) != prediction.get(k) for k in fields):
        raise ValueError("OUTCOME_ORIGINAL_CALENDAR_CHANGED")
    return calendar
