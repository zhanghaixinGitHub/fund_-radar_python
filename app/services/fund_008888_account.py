"""008888 账户核验和境内 C 类当轮交易条件工单。只读账本，不保留金额和其他持仓明细。"""

import re
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import text

from app.commands.holding_advice_inventory import core_engine
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_f03_domestic import overlap

CODE = "008888"
TRADE_FROM = {CODE: date(2026, 12, 18), "002112": date(2026, 12, 19)}
SETTLED_FROM = date(2026, 12, 20)
CONFIRMED_PLATFORM = "支付宝"
PLATFORM_FROM = date(2026, 12, 22)


def position_issue(row):
    """只向研究侧提供白名单原因。不回传交易、金额或原始报错，不解除结算限制。"""
    issue = row.get("issue") or row["snapshot"].get("issue")
    if not issue:
        return None
    if issue in ("分红核验日期早于最新净值，等待后台更新后结算。", "分红资料尚未核验，暂不确认交易和收益。"):
        return "POSITION_DIVIDEND_PENDING"
    return "POSITION_REVIEW"


def trade_review_active(code, cutoff):
    return code in TRADE_FROM and cutoff.astimezone(ZONE).date() >= TRADE_FROM[code]

# 与 Java 建议取同一账户、当前订单、已生效规则和最新资金版本。金额只参与内存内核对。
_QUERY = text("""
SELECT p.snapshot,p.updated_at,p.issue,
   (SELECT preference FROM user_strategy_preference WHERE user_id=:u) AS preference,
   (SELECT to_jsonb(f) FROM account_funding_preference f WHERE f.user_id=:u
      ORDER BY confirmed_at DESC,revision DESC,scope DESC,preference_id DESC LIMIT 1) AS funding,
   (SELECT jsonb_agg(to_jsonb(o) ORDER BY o.order_id) FROM sim_order o
      WHERE o.user_id=:u AND o.fund_code=:c AND o.status='PENDING') AS orders,
   (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.plan_id) FROM sim_plan a
      WHERE a.user_id=:u AND a.fund_code=:c AND a.status='ACTIVE') AS plans,
   (SELECT to_jsonb(r) FROM holding_rule_profile r
      WHERE r.user_id=:u AND r.fund_code=:c AND r.status='ACTIVE') AS rule,
   (SELECT jsonb_agg(to_jsonb(f) ORDER BY f.fee_type,f.min_days,f.rule_id) FROM sim_fee_rule f
      WHERE f.fund_code=:c AND f.effective_from<=:day
        AND (f.effective_to IS NULL OR f.effective_to>=:day)) AS fees
FROM sim_position p WHERE p.user_id=:u AND p.fund_code=:c
""")


def _check(ok, reason):
    if not ok:
        raise ValueError("CHIP_ACCOUNT_" + reason)


def _day(value):
    return date(*value) if isinstance(value, list) else date.fromisoformat(value)


def _number(value):
    number = Decimal(str(value))
    _check(number.is_finite() and number >= 0, "NUMBER")
    return number


def settled_availability(item, row, units, frozen):
    """结算快照已剔除未到可用日的批次。与 Java 共用口径，只扣实时待卖，不扣旧冻结。"""
    snapshot = row["snapshot"]
    try:
        settled = _number(snapshot.get("availableShares"))
    except (ValueError, ArithmeticError):
        settled = None
    valid = settled is not None and settled <= units and frozen <= settled
    if not valid:
        item["pending"].append("AVAILABILITY_REVIEW")
    item["available"] = bool(valid and not row["issue"] and not snapshot.get("issue") and settled > frozen)
    item["unavailable_lots"] = settled < units if valid else None
    item["availability_basis"] = "SETTLED_LESS_PENDING_SELL_V1"
    item["version"] = digest([item["version"], item["availability_basis"]])
    return item


def _inspect(row, expected, at, *, settled=False):
    snapshot = row["snapshot"]
    _check(snapshot["fundCode"] == CODE and digest([CODE, snapshot, row["updated_at"]]) == expected,
           "POSITION_CHANGED")
    units = _number(snapshot["shares"])
    orders = row["orders"] or []
    _check(units > 0 and all(o["side"] in {"BUY", "SELL"} and o["fund_code"] == CODE for o in orders), "ORDER")
    frozen = sum(_number(o["shares"]) for o in orders if o["side"] == "SELL")
    _check(frozen <= units, "FROZEN")
    nav = _day(snapshot["navDate"]) if snapshot.get("navDate") else None
    day = at.astimezone(ZONE).date()
    # 只比较已登记的标准分档。实际到账、渠道限制和批次持有期仍须本轮核实。
    rates = [(r["fee_type"], r["min_days"], r["max_days"], _number(r["rate"])) for r in row["fees"] or []]
    matches = rates == [("PURCHASE", 0, None, 0), ("REDEEM", 0, 6, Decimal("0.015")), ("REDEEM", 7, None, 0)]
    pending = []
    updated = row["updated_at"]
    if (not nav or nav > day or row["issue"] or snapshot.get("issue") or
            not isinstance(updated, datetime) or updated.tzinfo is None or updated > at):
        pending.append("POSITION_REVIEW")
    if not matches:
        pending.append("FEE_SCHEDULE_REVIEW")
    item = dict(version=digest(dict(row)), nav_date=str(nav) if nav else None, positive=True, available=units > frozen,
                pending_buy=sum(o["side"] == "BUY" for o in orders),
                pending_sell=sum(o["side"] == "SELL" for o in orders),
                active_plans=len(row["plans"] or []), fee_schedule_matches=matches, pending=pending)
    return settled_availability(item, row, units, frozen) if settled else item


def _funding_matches(data, proof):
    from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

    funding, details = data["funding"], proof.get("observations") or {}
    return bool(proof["status"] in VERIFIED_SOURCE_RESULTS and funding and funding["status"] == "ACTIVE"
                and data["preference"] in {"SHORT", "BALANCED", "LONG"}
                and digest(funding["payload"]) == details.get("funding_version")
                and datetime.fromisoformat(funding["confirmed_at"]) == datetime.fromisoformat(details["confirmed_at"]))


def bind(owner, held, at, *, settled=False):
    """把资金、订单、计划、规则及费率变化纳入交易条件验收。无持仓直接返回，不查询其他账户。"""
    if CODE not in held:
        return held, dict(positive=False)
    engine = core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            data = conn.execute(_QUERY, dict(u=owner, c=CODE, day=at.astimezone(ZONE).date())).mappings().one_or_none()
            _check(data is not None, "POSITION_CHANGED")
            item = _inspect(data, held[CODE]["version"], at, settled=settled)
    finally:
        engine.dispose()
    from app.services.fund_daily_supplements import funding_evidence

    item["funding_verified"] = _funding_matches(data, funding_evidence(owner, at))
    if not item["funding_verified"]:
        item["pending"].append("FUNDING_REVIEW")
    return {**held, CODE: dict(held[CODE], version=item["version"], pending=item["pending"])}, item


CONDITIONS = ("subscription", "redemption", "limits", "settlement", "fees")


def trade_gaps(conditions, originals, cutoff, source_matches, *, code=CODE):
    """当期建议要能逐项定位原件。办理渠道与五项结论不得只填一个总的已核标志。"""
    _check(code in TRADE_FROM and conditions.get("fund_code", code) == code, "TERMS_SCOPE")
    through = datetime.fromisoformat(conditions["checked_at"])
    channel = conditions.get("channel")
    if conditions.get("share_class") != "C" or not isinstance(channel, str) or not channel.strip():
        return ["advice_conditions.channel"]
    fields = conditions.get("checks") or {}
    _check(isinstance(fields, dict), "TERMS")
    gaps = []
    for key in CONDITIONS:
        row = fields.get(key) or {}
        if (not isinstance(row, dict) or row.get("status") != "VERIFIED" or not isinstance(row.get("result"), str)
                or not row["result"].strip() or row.get("source_ref") not in originals):
            gaps.append("advice_conditions." + key)
            continue
        source = originals[row["source_ref"]]
        if code == CODE and key == "settlement" and cutoff.astimezone(ZONE).date() >= SETTLED_FROM:
            from app.services.fund_008888_local_checks import PROSPECTUS

            # 仅限这个已核版本，换版或独立渠道的说明必须按自己的原件核对。
            if (row["source_ref"] == PROSPECTUS and
                    (not re.search(r"T[+＋]7日", row["result"]) or
                     re.search(r"(?:7|七)个?(?:自然日|工作日|交易日)|保证到账", row["result"]))):
                gaps.append("advice_conditions.settlement")
        checked = datetime.fromisoformat(row["checked_at"])
        _check(row.get("fund_code") == code and row.get("share_class") == "C"
               and row.get("channel") == channel and cutoff <= checked <= through
               and source.get("fund_code") == code and source.get("share_class") == "C"
               and source_matches(row, originals, code), "TERMS_SCOPE")
        _check(source.get("channel") == channel, "TERMS_CHANNEL")
        _check(bool(source.get("received_at")), "TERMS_RECEIPT")
        received = datetime.fromisoformat(source["received_at"])
        _check(received.tzinfo is not None and received <= checked, "TERMS_TIME")
        for key_time in ("published_at", "available_at"):
            if source.get(key_time):
                seen = datetime.fromisoformat(source[key_time])
                _check(seen.tzinfo is not None and seen <= received, "TERMS_TIME")
        if source.get("published_date"):
            _check(date.fromisoformat(source["published_date"]) <= received.astimezone(ZONE).date(), "TERMS_TIME")
    _check(gaps or conditions["source_ref"] in {fields[k]["source_ref"] for k in CONDITIONS}, "TERMS_SOURCE")
    return gaps


def template(state, code):
    """按各基金生效批次给原工单增加核对位置。空模板不签发凭证。"""
    if code not in TRADE_FROM or state.get("scope") != [code] or not state.get("research_runtime"):
        return {}
    from app.services.fund_f03_preparation import scope_of

    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    if not trade_review_active(code, cutoff):
        return {}
    # 21 日用户确认办理平台。只给此后 008888 新工单提示，五项结论仍须逐项核实。
    channel = CONFIRMED_PLATFORM if code == CODE and cutoff.astimezone(ZONE).date() >= PLATFORM_FROM else ""
    return {"trade_review": dict(channel=channel, summary="", public_sources=[], submit=False,
                                 checks={k: dict(source_ref="", result="", checked_at="") for k in CONDITIONS})}


def prepare(directory, state, receipt):
    """复用原派工、合并和结束核对。资料未齐时保持原待办，已有回执不能借新订单自动通过。"""
    from app.services.fund_f03_preparation import scope_of
    from app.services.fund_ready_account import AccountReaders

    review = receipt.get("trade_review")
    if not review or review.get("submit") is not True:
        return receipt
    _check(template(state, receipt.get("fund_code")) and receipt.get("reviewed_by", "").strip(), "REVIEW")
    scope = scope_of(state)
    code = scope.fund_code
    checks, channel = review["checks"], review["channel"]
    _check(set(checks) == set(CONDITIONS) and channel.strip() and review["summary"].strip(), "CHECKS")
    # 同一次审阅的来源可以复用，不能跨渠道、跨份额引用，不能以未解析的目录作原件。
    rows = {}
    for key in CONDITIONS:
        item = checks[key]
        _check(item["source_ref"] and item["result"].strip() and item["checked_at"]
               and item.get("status", "VERIFIED") == "VERIFIED"
               and item.get("channel", channel) == channel and item.get("fund_code", code) == code
               and item.get("share_class", "C") == "C", "INCOMPLETE")
        rows[key] = dict(item, status="VERIFIED", fund_code=code, share_class="C", channel=channel)
    checked = max(datetime.fromisoformat(r["checked_at"]) for r in rows.values())
    conditions = dict(fund_code=code, share_class="C", verified=True, channel=channel, checks=rows,
                      checked_at=checked.isoformat(), source_ref=rows["subscription"]["source_ref"])
    return AccountReaders(directory).stage_conditions(
        scope, receipt={k: v for k, v in receipt.items() if k != "trade_review"},
        terms={"trade_conditions": conditions}, public_sources=review["public_sources"], summary=review["summary"])


def weight_version(weights):
    return digest({k: format(_number(v).normalize(), "f") for k, v in weights.items()})


def review(owner, scope, at):
    from app.services.fund_ready_account import _holdings
    from app.services.fund_ready_account_execution import _positions

    _check(scope.fund_code == CODE and scope.owner_hash == digest(owner) and
           datetime.fromisoformat(scope.cutoff) <= at, "BINDING")
    held, item = bind(owner, _holdings(owner, None), at, settled=True)
    if not item["positive"]:
        return dict(positive=False, status="SKIPPED_NO_POSITIVE_POSITION")
    # 仅保留组合覆盖计数，缺披露不能记作没有重叠。
    entries = _positions(held, scope, at)
    if entries is None:
        item["pending"].append("OVERLAP_REVIEW")
    else:
        rows = overlap(entries, owner_hash=scope.owner_hash, as_of=at)
        own = next(entry for entry in entries if entry["fund_code"] == CODE)
        item["weight_version"] = weight_version(own["weights"])
        item["overlap"] = dict(others=len(rows), no_weights=sum(not e["weights"] for e in entries),
                               known_matches=sum(Decimal(r["known_overlap_pct"]) > 0 for r in rows.values()),
                               version=digest(rows))
    again, _ = bind(owner, _holdings(owner, None), at, settled=True)
    _check(held == again, "LEDGER_CHANGED")
    return dict(item, account_version=digest(held), execution_approved=False, status="PREVIEW",
                at_execution=["CURRENT_CHANNEL", "SUBSCRIPTION", "REDEMPTION", "LIMITS", "SETTLEMENT", "LOT_FEES"])
