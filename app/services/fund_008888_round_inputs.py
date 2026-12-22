"""原任务与隔离演练共用的只读取数。净值截止时点与当前账户条件分开。"""

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from app.services import fund_008888_account as account
from app.services import fund_008888_rolling_source as source
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require
from app.services.fund_008888_daily_scope import CODE, FIRST, trading_day
from app.services.fund_008888_round_view import targets
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_nav import _snapshot, _usable
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import AccountReaders, _session
from app.services.fund_ready_account_rating import _visible


def visible_prices(snapshot, days, cutoff):
    """公告日、留存日、核准日、净值版本都需满足原截点。只比较单位净值，不推断分红。"""
    grants = {name: grant for name, grant in snapshot.grants.items() if grant.verified <= cutoff}
    visible = [(row, name) for row, name in snapshot.navs if row.nav_date in days and _visible(row, cutoff)]
    usable, conflicts = _usable(replace(snapshot, grants=grants, navs=visible))
    values = {}
    for day in days:
        rows = [r for r, name in visible if r.nav_date == day and usable.get(day) == name]
        if len(rows) == 1 and day not in conflicts:
            values[day] = Decimal(str(rows[0].unit_nav))

    def move(start):
        if not all(d in values for d in days[start:]):
            return None
        return str(((values[days[-1]] / values[days[start]] - 1) * 100).quantize(Decimal("0.0001")))

    return dict(fund_code=CODE, as_of=cutoff.isoformat(), through=str(days[-1]), verified=len(values),
                missing=[str(d) for d in days if d not in values], conflicts=sorted(str(d) for d in conflicts),
                unit_nav=str(values[days[-1]]) if days[-1] in values else None,
                one_day_price_pct=move(-2), five_day_price_pct=move(0), dividend_verified=False,
                limits="仅核截点前已入库的单位净值变化。未核同批分红，不作总收益或正式同步回执。")


def current_account(state, scope):
    """使用账户服务按当前账本检查，不给预测模块传交易流水、金额、版本、持仓名单等。"""
    at = now()
    item = account.review(state["owner_user_id"], scope, at)
    require(item["positive"] is True and item["execution_approved"] is False, "ROUND_POSITION")
    result = {k: item.get(k) for k in ("positive", "available", "active_plans", "pending_buy", "pending_sell",
                                      "unavailable_lots", "fee_schedule_matches", "pending", "at_execution",
                                      "funding_verified", "execution_approved")}
    overlap = item.get("overlap", {})
    result["overlap"] = {k: overlap.get(k) for k in ("others", "no_weights", "known_matches")}
    return dict(result, checked_at=at.isoformat(), advice_only=True,
                limits="核对时的账本，只核当前建议条件。不得倒填凌晨、参与方向或视作允许交易。")


def _market(cutoff, window):
    days = [date.fromisoformat(d) for d in source.context(cutoff)["days"]]
    require(len(days) == 6 and sorted(set(days)) == days
            and str(days[-1]) == trading_day(window, cutoff), "ROUND_NAV_DATE")
    with _session() as session:
        snapshot = _snapshot(session, CODE, days[0], days[-1])
        require(snapshot.symbol == CODE + ".OF", "ROUND_NAV_CODE")
        values = visible_prices(snapshot, days, cutoff)
    return {key: values[key] for key in ("through", "verified", "unit_nav", "one_day_price_pct", "five_day_price_pct",
                                          "dividend_verified", "conflicts")}


def _rating(directory, scope, cutoff):
    from app.services.fund_008888_applicable import brief
    from app.services.fund_008888_round_rating import _calculate
    from app.services.fund_f03_rating import plan_rating

    options = AccountReaders(directory).rating_options(scope)
    if directory.name == "batch" and directory.parent.parent.name == "008888-fresh":
        from app.services.fund_008888_sandbox_prepare import fresh_rating

        numeric = fresh_rating(directory, scope, cutoff, options, verify=True)[0]
    else:
        numeric = _calculate(scope, cutoff, options)
    rows = [[d["name"], d["score"], d["weight"], d["state"]] for d in numeric["dimensions"]]
    details = {}
    if options.get("available", {}).get("_chip_formula"):
        details = brief(plan_rating(CODE, cutoff.date(), **{k: v for k, v in options.items() if k != "dossier_ref"}))
    return dict(month=numeric["as_of"], score=numeric["score"], kind=numeric["kind"],
                **({"applicability": details} if details else {}),
                weights=numeric["weights"], dimensions=rows, pending=len(numeric["pending"]),
                version=digest(numeric["sources"]), previous_checked=numeric["prior_read_back"])


def daily_view(directory, cutoff, end, *, part=None):
    """已绑定的原任务统一读回研究参考。无外部取件、业务入库或历史演练参数。"""
    state = read(directory / "run.json")
    scope = scope_of(state)
    require(FIRST <= cutoff <= end and scope.fund_code == CODE and datetime.fromisoformat(scope.cutoff) == cutoff
            and state["scope_selection"]["ranked"] == [{"fund_code": CODE}], "DAILY_ROUND")
    require(part in (None, "rating", "account"), "DAILY_PART")
    values = {}
    for key, compute in (
        ("account", lambda: current_account(state, scope)),
        ("nav", lambda: _market(cutoff, state["window"])),
        ("rating", lambda: _rating(directory, scope, cutoff)),
        ("periods", lambda: targets(cutoff, state["window"])),
    ):
        if part and key != part:
            continue
        try:
            values[key] = compute()
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError,
                FileNotFoundError, SQLAlchemyError):
            values[key] = {"pending": "本轮版本、原件或时点待核"}
    if not part and (marker := state.get("chip_rating_receipt")):
        values["monthly"] = dict(verified=marker["verified"], pending=sorted(
            set(marker["fields"]) - set(marker["verified"])), version=marker["digest"],
            limits="本轮初始化核过的月评补件，原回执保留。合并和结束时还会独立复算。")
    if not part and state.get("chip_auto_receipts"):
        from app.services.fund_008888_auto_receipts import summary
        from app.services.fund_008888_supplement_review import bound_summary

        rows = read(directory / "supplement-funds" / f"{CODE}.json")["items"]
        values["receipts"] = summary(rows)
        if facts := bound_summary(state, rows):
            values["local_checks"] = facts
    values["limits"] = "净值变化未计分红。账本只核建议条件。评分为本机复算，须另核本批正式回执。"
    # 将易变的查询时间留在回执里，不能令同版重复读取失效。
    stable = dict(values)
    if "account" in stable:
        stable["account"] = {k: v for k, v in stable["account"].items() if k != "checked_at"}
    return dict(summary=values, version=digest([scope.keys(), stable]),
                part=f"round.{part}" if part else "round", formal=False)
