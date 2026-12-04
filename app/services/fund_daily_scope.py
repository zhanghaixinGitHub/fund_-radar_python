"""定时任务按“我的持仓”的市值排名；批次开始后沿用当时的名单。"""

from decimal import Decimal, InvalidOperation

from sqlalchemy import text

TOP_HOLDINGS = "TOP_10_HOLDINGS_BY_MARKET_VALUE"
LIMIT = 10


def rank_holdings(positions, held_codes):
    if set(positions) != set(held_codes):
        raise ValueError("DAILY_HOLDINGS_CHANGED_WHILE_RANKING")
    amounts = {}
    for code, position in positions.items():
        try:
            amount = Decimal(str(position.get("marketValue")))
        except InvalidOperation:
            raise ValueError(f"DAILY_HOLDING_MARKET_VALUE_UNAVAILABLE:{code}") from None
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"DAILY_HOLDING_MARKET_VALUE_UNAVAILABLE:{code}")
        amounts[code] = amount
    ranked = sorted(amounts, key=lambda code: (-amounts[code], code))[:LIMIT]
    return {"policy": TOP_HOLDINGS, "eligible_count": len(held_codes),
            "ranked": [{"fund_code": code, "market_value": str(amounts[code])} for code in ranked]}


def select_top_holdings(owner, held_codes):
    from app.commands.holding_advice_inventory import core_engine

    engine = core_engine()
    try:
        with engine.connect() as connection:
            # 与“我的持仓”的持有金额读同一份正式估值；只读连接不触发净值或账本更新。
            rows = connection.execute(text("""
                SELECT fund_code, snapshot FROM sim_position
                WHERE user_id=:owner AND (snapshot->>'shares')::numeric>0
            """), {"owner": owner}).mappings()
            positions = {row["fund_code"]: row["snapshot"] for row in rows}
    finally:
        engine.dispose()
    return rank_holdings(positions, held_codes)


def selected_codes(selection):
    return [row["fund_code"] for row in selection["ranked"]]


def existing_scope(state, owner, held_codes):
    selection = state["scope_selection"]
    codes = selected_codes(selection)
    if (state["owner_user_id"] != owner or selection.get("policy") != TOP_HOLDINGS
            or codes != state["scope"] or len(codes) != len(set(codes)) or len(codes) > LIMIT):
        raise ValueError("DAILY_TOP_HOLDINGS_RECEIPT_MISMATCH")
    # 名次随净值变动不改派；如入选基金已经清仓，则按原身份检查暂停，不补进第十一名。
    if not set(codes) <= set(held_codes):
        raise ValueError("DAILY_TOP_HOLDINGS_POSITION_CLOSED")
    return codes
