"""四周期事前依据的到期对照。只读正式档案，独立观察，不参与原准确率和评分。"""

import re
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.services.direction_1d_protocol import ZONE, digest, label
from app.services.fund_prediction_outcome_calendar import is_estimated_target
from app.services.prediction_natural_month import RULE, natural_month_target
from app.services.prediction_window_v2 import publication_deadline

HORIZONS = ("T1", "T5_V1", "T20_V1", "M6_V1")
DRIVERS = {"EVENT", "RATES_POLICY", "PRICE_CONTINUATION", "OPERATING", "ASSET_INCOME"}
WINDOW_DAYS = 400
MAX_PER_HORIZON = 30
READ_BUDGET = 16 * 1024 * 1024
SMALL_SAMPLE = 10


def _read_cases(connection, code, owner, cutoff, excluded):
    # 先看较小的展示字段。每周期分别选最近到期记录，避免半年样本被短周期挤掉。
    rows = connection.execute(text("""
        SELECT r.release_id, r.adopted_at, pg_column_size(r.archive) AS bytes,
               p->>'horizonId' AS horizon, p->>'kind' AS kind, p->>'endDate' AS target,
               p->>'decision' AS decision, p->>'startDate' AS start_date
        FROM prediction_review_v2_release r
        CROSS JOIN LATERAL jsonb_array_elements(r.views->:code->'periods') p
        WHERE r.views ? :code AND r.adopted_at BETWEEN :since AND :cutoff
        ORDER BY r.adopted_at DESC, r.release_id DESC
    """), {"code": code, "since": cutoff - timedelta(days=WINDOW_DAYS), "cutoff": cutoff}).mappings()
    groups = defaultdict(list)
    for row in rows:
        if (row["horizon"] not in HORIZONS or row["kind"] != "DATED_ANALYSIS"
                or not row["target"] or row["decision"] not in {"UP", "DOWN"}):
            excluded["NO_DATED_DIRECTION"] += 1
        elif row["target"] >= cutoff.date().isoformat():
            excluded["NOT_DUE"] += 1
        else:
            groups[row["horizon"]].append(row)
    picks, sizes = {}, {}
    budget = READ_BUDGET
    for index in range(max(map(len, groups.values()), default=0)):
        for horizon in HORIZONS:
            if index >= len(groups[horizon]):
                continue
            row = groups[horizon][index]
            rid = row["release_id"]
            size = 0 if rid in sizes else row["bytes"]
            if index >= MAX_PER_HORIZON or size > budget:
                excluded["READ_LIMIT"] += 1
                continue
            budget -= size
            sizes[rid] = row["bytes"]
            picks[rid, horizon] = row
    if not picks:
        return []
    # 只读该基金的审阅。按发布编号一次展开，避免反复解压跨基金的完整档案。
    items = connection.execute(text("""
        SELECT r.release_id, a.publication_type, a.owner_audit->>'owner_hash' AS owner_hash,
               i->'workflow_identity' AS identity, i->'case' AS original, i->'analysis' AS analysis,
               i->'carried_forward' AS carried
        FROM prediction_review_v2_release r
        CROSS JOIN LATERAL jsonb_to_record(r.archive) AS a(publication_type text,owner_audit jsonb,cases jsonb)
        CROSS JOIN LATERAL jsonb_array_elements(a.cases) i
        WHERE r.release_id=ANY(:ids) AND i->'case'->>'fund_code'=:code
          AND a.owner_audit->>'owner_hash'=:owner AND i->'workflow_identity'->>'owner_hash'=:owner
    """), {"ids": list(sizes), "code": code, "owner": owner}).mappings()
    found = defaultdict(list)
    for item in items:
        key = item["release_id"], item["original"]["horizon"]
        if key in picks:
            found[key].append(item)
    result = []
    for key, row in picks.items():
        if len(found[key]) == 1:
            result.append({**row, **found[key][0]})
        else:
            excluded["AMBIGUOUS_ARCHIVE"] += 1
    return result


def _signals(review):
    """只认事前填的明确方向。同一观点被多次引用时，每个周期窗口每组只算一次。"""
    signals = set()
    topics = (review.get("fund_analysis") or {}).get("topics", {})
    for factor in review["factors"]:
        direction = {"SUPPORT_UP": "UP", "SUPPORT_DOWN": "DOWN"}.get(factor["role"])
        if not direction or factor["importance"] == "BACKGROUND":
            continue
        role = ("PRIMARY" if factor["id"] in review["dominant_factors"] else
                "COUNTER" if factor["id"] in review["strongest_counter"] else "OTHER")
        kind = factor.get("driver_kind")
        if kind in DRIVERS:
            signals.add(("DRIVER", kind, role, direction))
        # 同一原件有时同时支持两种观点。这里只统计“引用此专项的观点”，不推断专项本身方向。
        refs = {quote["ref"] for quote in factor["quotes"]}
        for name, topic in topics.items():
            if topic["status"] == "VERIFIED" and refs.intersection(topic["refs"]):
                signals.add(("TOPIC_REF", name, role, direction))
    return [list(signal) for signal in sorted(signals)]


def _candidate(row, code, owner, cutoff):
    identity, original, record = row["identity"], row["original"], row["analysis"]
    review, period = record["review"], original["period"]
    horizon, direction = row["horizon"], row["decision"]
    if (row["publication_type"] != "STRICT_V2_TRIAL" or row["owner_hash"] != owner
            or row["carried"] or identity["owner_hash"] != owner or not identity["materials_input_hash"]
            or identity["snapshot_verified"] is not True or identity["ex_ante_eligible"] is not True
            or identity["analysis_version"] != "COMPREHENSIVE_REVIEW_V2"
            or original["source"]["kind"] != "ORIGINAL_RESULT"
            or any(r["fund_code"] != code or r["horizon"] != horizon or r["decision"] != direction
                   for r in (original, record, review))
            or horizon not in HORIZONS or direction not in {"UP", "DOWN"} or row["kind"] != "DATED_ANALYSIS"
            or record["output_kind"] != "DATED_ANALYSIS" or review["output_kind"] != "DATED_ANALYSIS"
            or any(is_estimated_target(item) for item in (original, record, review, period))
            or record["period"] != period or period["status"] != "RESOLVED"
            or record["review_hash"] != digest(review) or record["packet_hash"] != review["packet_hash"]
            or record["policy_hash"] != review["policy_hash"]
            or record["identity"] != digest({"packet": record["packet_hash"], "review": review,
                                              "policy": record["policy_hash"]})
            or not (period["base_date"] == identity["base_date"]
                    and period["start_date"] == identity["target_date"] == row["start_date"]
                    and period["end_date"] == identity["end_date"] == row["target"])):
        return None
    base, start, end = (date.fromisoformat(period[k]) for k in ("base_date", "start_date", "end_date"))
    evaluated = datetime.fromisoformat(record["evaluated_at"])
    source = datetime.fromisoformat(record["source_cutoff"])
    info = datetime.fromisoformat(record.get("information_cutoff") or record["source_cutoff"])
    adopted = row["adopted_at"]
    if not (base < start <= end < cutoff.date() and max(info, source) <= evaluated <= adopted <= cutoff
            and adopted < min(publication_deadline(identity), datetime.combine(start, time(15), ZONE))):
        return None
    if horizon == "T1" and end != start:
        return None
    if horizon == "M6_V1" and period.get("end_date_basis") == "CALENDAR_MONTH":
        if (period.get("outcome_rule") != RULE or
                natural_month_target(str(base), str(start))["endDate"] != str(end)):
            return None
    elif horizon != "T1" and (not period.get("calendar_hash") or not period.get("calendar_id") or end <= start):
        return None
    return {"release_id": str(row["release_id"]), "horizon": horizon, "base": base, "target": end,
            "start": start, "adopted_at": adopted, "decision": direction, "signals": _signals(review),
            "natural_month": period.get("end_date_basis") == "CALENDAR_MONTH"}


def _endpoint(case, code, month_endpoints):
    if not case["natural_month"]:
        return case["target"]
    # 当目标日并非估值日时，必须使用同一发布批次的正式日历核对结果。不能挑有净值的早一天。
    matches = [item for item in (month_endpoints or {}).get("items", [])
               if item.get("release_id") == case["release_id"] and item.get("fund_code") == code
               and item.get("targetDate") == str(case["target"])]
    if len(matches) != 1 or matches[0].get("status") != "RESOLVED":
        return None
    item = matches[0]
    actual = date.fromisoformat(item["actualNavDate"])
    if (item.get("calendar_id") and item.get("calendar_hash") and case["start"] <= actual <= case["target"]
            and (case["target"] - actual).days == item.get("calendarDayGap")):
        return actual
    return None


def _read_navs(connection, code, days, cutoff):
    if not days:
        return {}
    # 重复同步会刷新 updated_at。仅在同一来源、日期、内容摘要与净值均吻合时认更早的接收回执。
    rows = connection.execute(text("""
        SELECT n.nav_date, n.unit_nav, n.content_hash, s.source_code,
               COALESCE(v.received_at,n.updated_at) AS observed_at
        FROM nav_daily n JOIN source_registry s USING(source_id)
        LEFT JOIN LATERAL (
            SELECT received_at FROM direction_1d_source_version
            WHERE n.updated_at > :cutoff AND fund_code=n.fund_code AND source_id=n.source_id
              AND kind='NAV' AND business_date=n.nav_date AND received_at <= :cutoff
              AND stored_at <= :cutoff AND expires_at > :cutoff AND payload->>'upstream_hash'=n.content_hash
              AND (payload->>'unit_nav')::numeric=n.unit_nav ORDER BY received_at DESC LIMIT 1
        ) v ON true
        WHERE n.fund_code=:code AND n.nav_date=ANY(:days) AND s.enabled
          AND s.authorized_api_names ? 'fund_nav' AND s.retention_days > 0
          AND (s.source_code='TUSHARE_PRO_FUND' OR (s.source_code='DBFUND_OFFICIAL_NAV' AND n.fund_code='002112'))
          AND (n.ann_date IS NULL OR n.ann_date <= :today)
          AND (n.source_published_at IS NULL OR n.source_published_at <= :cutoff)
          AND COALESCE(v.received_at,n.updated_at) <= :cutoff
        ORDER BY s.source_code
    """), {"code": code, "days": sorted(days), "today": cutoff.date(), "cutoff": cutoff}).mappings()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["nav_date"]].append(row)
    return grouped


def _observation(rows, cutoff):
    if not rows:
        return "WAITING_NAV"
    values = {Decimal(str(row["unit_nav"])) for row in rows}
    if (any(not v.is_finite() or v <= 0 for v in values)
            or any(not r["content_hash"] or r["observed_at"] > cutoff for r in rows)):
        return "INVALID_NAV"
    if len(values) != 1:
        return "NAV_CONFLICT"
    return {"value": str(values.pop()), "source": rows[0]["source_code"], "hash": rows[0]["content_hash"],
            "observed_at": rows[0]["observed_at"].isoformat()}


def _stats(rows, direction=None):
    total, nonoverlap, last = len(rows), 0, ""
    for row in sorted(rows, key=lambda r: r["actual_date"]):
        if row["base"] >= last:
            last = row["actual_date"]
            nonoverlap += 1
    hits = sum(row["actual"] == (direction or row["decision"]) for row in rows)
    flat = sum(row["actual"] == "FLAT" for row in rows)
    return {"sample_count": total, "matches": hits, "opposite": total - hits - flat, "flat": flat,
            "match_pct": round(100 * hits / total, 2) if total else None, "nonoverlapping": nonoverlap,
            "small_sample": nonoverlap < SMALL_SAMPLE}


def _summarize(observations):
    result = {}
    for horizon in HORIZONS:
        rows = [row for row in observations if row["horizon"] == horizon]
        signals = defaultdict(list)
        for row in rows:
            for signal in row["signals"]:
                signals[tuple(signal)].append(row)
        result[horizon] = {**_stats(rows), "factors": [
            {"type": kind, "name": name, "role": role, "direction": direction, **_stats(group, direction),
             "same_direction_baseline_pct": _stats(rows, direction)["match_pct"]}
            for (kind, name, role, direction), group in sorted(signals.items())
        ]}
    return result


def _history(connection, code, owner, cutoff, month_endpoints):
    excluded = Counter()
    cases = {}
    for row in _read_cases(connection, code, owner, cutoff, excluded):
        try:
            case = _candidate(row, code, owner, cutoff)
        except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError):
            case = None
        if not case:
            excluded["UNVERIFIED_FORECAST"] += 1
            continue
        # 同一窗口按最后一次有效事前采用去重。不能根据到期涨跌挑选最接近的版本。
        key = case["horizon"], case["base"], case["target"]
        if key in cases:
            excluded["DUPLICATE_WINDOW"] += 1
            if (case["adopted_at"], case["release_id"]) <= (cases[key]["adopted_at"], cases[key]["release_id"]):
                continue
        cases[key] = case
    days = set()
    for case in cases.values():
        try:
            actual = _endpoint(case, code, month_endpoints)
        except (KeyError, TypeError, AttributeError, ValueError):
            actual = None
        if actual:
            days.update([case["base"], actual])
            case["actual_date"] = actual
        else:
            excluded["WAITING_CALENDAR"] += 1
    navs = _read_navs(connection, code, days, cutoff)
    observations = []
    for case in cases.values():
        if "actual_date" not in case:
            continue
        base, end = (_observation(navs.get(case[k]), cutoff) for k in ("base", "actual_date"))
        if isinstance(base, str) or isinstance(end, str):
            excluded[base if isinstance(base, str) else end] += 1
            continue
        observed = label(base["value"], end["value"])
        observations.append({
            **{k: case[k] for k in ("horizon", "release_id", "decision", "signals")},
            **{k: case[k].isoformat() for k in ("base", "target", "actual_date", "adopted_at")},
            "base_nav": base, "end_nav": end, "actual": observed["actual_direction"],
        })
    status = "OBSERVED" if observations else "NO_VERIFIED_SAMPLES"
    return {"status": status, "sample_count": len(observations), "horizons": _summarize(observations),
            "observations": observations, "excluded": dict(excluded)}


def factor_history(fund_code: str, *, owner_hash: str, cutoff: datetime, connection=None, month_endpoints=None):
    """仅在生成质量报告时调用。数据库不可用时明确待核，不影响当期预测，也不输出连接信息。"""
    if (fund_code not in {"002112", "008888", "017437"} or not re.fullmatch(r"[a-f0-9]{64}", owner_hash)
            or cutoff.tzinfo is None):
        raise ValueError("FACTOR_HISTORY_SCOPE_OR_CUTOFF_INVALID")
    cutoff = cutoff.astimezone(ZONE)
    try:
        if connection is None:
            from app.db.session import get_nav_preview_engine

            with get_nav_preview_engine().connect() as conn:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                result = _history(conn, fund_code, owner_hash, cutoff, month_endpoints)
        else:
            result = _history(connection, fund_code, owner_hash, cutoff, month_endpoints)
    except (SQLAlchemyError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        result = {"status": "WAITING_HISTORY", "sample_count": 0, "horizons": _summarize([]),
                  "observations": [], "excluded": {"READ_FAILED": 1}}
    return {
        **result, "fund_code": fund_code, "cutoff": cutoff.isoformat(), "excluded_from_accuracy": True,
        "lookback_days": WINDOW_DAYS, "per_horizon_limit": MAX_PER_HORIZON, "small_sample_below": SMALL_SAMPLE,
        "note": "仅对照正式事前审阅与到期单位净值方向，非分红再投资收益。按主因、反证及引用专项的观点分组。"
                "持平单列。对照基线为该周期所有可用窗口中相同方向的占比。少于10个不重叠窗口标注样本少。"
                "只作历史观察，不能推断因果或未来胜率，不纳入原准确率，不自动改权重。",
    }
