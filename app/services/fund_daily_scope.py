"""定时任务按“我的持仓”的市值排名；批次开始后沿用当时的名单。"""

import os
import re
from decimal import Decimal, InvalidOperation

from sqlalchemy import text

TOP_HOLDINGS = "TOP_10_HOLDINGS_BY_MARKET_VALUE"
SINGLE_HOLDING = "SINGLE_HOLDING"
SINGLE_RUN_NAME = re.compile(r"daily-prediction-[0-9]{8}-fund-([0-9]{6})")
LIMIT = 10


def check_scheduled_runner(fund_code):
    """旧 Kimi 会话以 session_ 编号绑定，不能再占用本日 Codex 的单基金目录。"""
    if fund_code == "002112" and (
        os.getenv("CODEX_THREAD_ID", "").startswith("session_")
        or any(os.getenv(name) for name in ("KIMI_CODE_SESSION_ID", "KIMI_SESSION_ID", "KIMI_CLI_SESSION_ID"))
    ):
        raise ValueError("002112 已迁至 Codex，停止 Kimi 任务，不开启、初始化或续办。")


def single_run_name(at, fund_code):
    if not re.fullmatch(r"[0-9]{6}", fund_code):
        raise ValueError("DAILY_FUND_CODE_INVALID")
    return f"daily-prediction-{at:%Y%m%d}-fund-{fund_code}"


def select_single_holding(fund_code, held_codes):
    return {"policy": SINGLE_HOLDING, "fund_code": fund_code,
            "ranked": [{"fund_code": fund_code}] if fund_code in held_codes else []}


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
    if selection.get("policy") == SINGLE_HOLDING:
        code = selection["fund_code"]
        if (state["owner_user_id"] != owner or codes != state["scope"]
                or codes != selected_codes(select_single_holding(code, held_codes))):
            raise ValueError("DAILY_SINGLE_HOLDING_SCOPE_CHANGED")
        return codes
    if (state["owner_user_id"] != owner or selection.get("policy") != TOP_HOLDINGS
            or codes != state["scope"] or len(codes) != len(set(codes)) or len(codes) > LIMIT):
        raise ValueError("DAILY_TOP_HOLDINGS_RECEIPT_MISMATCH")
    # 名次随净值变动不改派；如入选基金已经清仓，则按原身份检查暂停，不补进第十一名。
    if not set(codes) <= set(held_codes):
        raise ValueError("DAILY_TOP_HOLDINGS_POSITION_CLOSED")
    return codes
