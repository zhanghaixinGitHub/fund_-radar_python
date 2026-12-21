"""017437 的已核行情事实。收盘时刻、该版首次可见时刻和估值日期分别处理。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.services.direction_1d_protocol import ZONE, calendar
from app.services.fund_daily_market_clock import NEW_YORK, us_close
from app.services.fund_daily_quality import _instant
from app.services.fund_daily_us_analysis import _fmt

ERRORS = (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, IndexError)
ZERO = Decimal(0)
NDX = "NDX.US"


def require(ok):
    if not ok:
        raise ValueError("US_UNVERIFIED")


def text(value):
    require(isinstance(value, str) and value.strip())
    return value


def number(value, *, positive=False):
    amount = Decimal(str(value))
    require(amount.is_finite() and (not positive or amount > 0))
    return amount


def published(row, cutoff):
    """外层负责按 F02 版本回读授权、原件与公开凭据。这里仅消费准确到时刻的回执。"""
    text(row["source_ref"])
    stamp = _instant(row["published_at"])
    require(stamp <= cutoff)
    # F02 在签发时已经查过收取链。携带原时刻的输入不能用早公开掩盖迟收、迟到或倒序。
    if "received_at" in row or "available_at" in row:
        received = _instant(row["received_at"])
        require(stamp <= received <= _instant(row.get("available_at", row["received_at"])) <= cutoff)
    return stamp


class Review:
    def __init__(self, cutoff):
        self.cutoff = cutoff
        self.today = cutoff.astimezone(ZONE).date()
        self.refs = set()
        self.gaps = set()

    def check(self, gap, operation, *args):
        before = self.refs.copy()
        try:
            return operation(*args)
        except ERRORS:
            self.refs = before
            self.gaps.add(gap)
            return None

    def use(self, row, *, through=None):
        stamp = published(row, through or self.cutoff)
        self.refs.add(row["source_ref"])
        return stamp


def sessions(review, data):
    """核交易所停市及临时提前收市。没有覆盖两次收盘的实际状态回执时不推断开市。"""
    exchange = data["exchange"]
    stamp = review.use(exchange)
    require(exchange["market"] == "US_CASH" and exchange["timezone"] == NEW_YORK.key)
    start = date.fromisoformat(exchange["from_date"])
    day = review.cutoff.astimezone(NEW_YORK).date()
    require(date.fromisoformat(exchange["through_date"]) == day == stamp.astimezone(NEW_YORK).date())
    observed = _instant(exchange.get("as_of", exchange["published_at"]))
    require(observed <= stamp and observed.astimezone(NEW_YORK).date() == day)
    updates = {}
    for row in exchange["exceptions"]:
        changed = date.fromisoformat(row["trade_date"])
        normal = us_close(changed)
        require(start <= changed <= day and changed not in updates and normal and review.use(row) <= stamp)
        if row["status"] == "CLOSED":
            updates[changed] = None
        else:
            early = _instant(row["closed_at"]).astimezone(NEW_YORK)
            require(row["status"] == "EARLY_CLOSE" and normal.replace(hour=9, minute=30) < early < normal)
            updates[changed] = early
    pair = []
    while day >= start and len(pair) < 2:
        close = updates[day] if day in updates else us_close(day)
        if close and close <= review.cutoff:
            require(close <= observed)
            pair.append(close)
        day -= timedelta(days=1)
    require(len(pair) == 2)
    return tuple(reversed(pair))


def _close(row, symbol, at, cutoff):
    stamp = published(row, cutoff)
    require(row["symbol"] == symbol and row["trade_date"] == str(at.date()) and row["currency"] == "USD")
    require(row["session"] == "REGULAR_CLOSE" and _instant(row["closed_at"]) == at <= stamp)
    require(row["basis"] == ("PRICE_INDEX" if symbol == NDX else "UNADJUSTED"))
    require(row["status"] == "TRADED")
    return number(row["close"], positive=True)


def prices(review, data, symbol, pair):
    """逐日单独验价，已知当天停牌也不拿前一次价格垫作正式收盘。"""
    verified = {}
    for at in pair:
        day = str(at.date())
        rows = [q for q in data["closes"] if q.get("symbol") == symbol and q.get("trade_date") == day]
        values, halted = {}, False
        for row in rows:
            try:
                if row.get("status") == "HALTED":
                    require(review.use(row) >= at)
                    halted = True
                    continue
                value = _close(row, symbol, at, review.cutoff)
                values.setdefault(value, row)
            except ERRORS:
                continue
        if halted:
            review.gaps.add(f"US_HALTED:{symbol}:{day}")
            continue
        if len(values) != 1:
            issue = "CONFLICT" if values else "UNVERIFIED"
            review.gaps.add(f"US_CLOSE_{issue}:{symbol}:{day}")
            continue
        price, row = next(iter(values.items()))
        review.use(row)
        verified[day] = dict(trade_date=day, closed_at=at.isoformat(), session="REGULAR_CLOSE",
                             source_ref=row["source_ref"], published_at=row["published_at"], close=str(price))
    return {"expected_date": str(pair[-1].date()), "latest_verified_date": max(verified, default=None),
            "current": verified.get(str(pair[-1].date())), "previous": verified.get(str(pair[0].date()))}


def _official(review, data, day):
    rates = {}
    for row in data["official_fx"]:
        if row.get("date") != str(day):
            continue
        stamp = published(row, review.cutoff)
        require(row["pair"] == "USD_CNY" and row["basis"] == "CENTRAL_PARITY"
                and row["issuer"] in {"CFETS", "PBOC", "SAFE"}
                and stamp >= datetime.combine(day, time(9, 15), ZONE))
        rate = number(row["rate"], positive=True)
        require(1 < rate < 100)
        rates.setdefault(rate, row)
    require(len(rates) == 1)
    rate, row = next(iter(rates.items()))
    review.use(row)
    return dict(date=str(day), rate=str(rate), source_ref=row["source_ref"], published_at=row["published_at"],
                pair="USD_CNY", basis="CENTRAL_PARITY")


def latest_fx(review, data):
    days, _ = calendar()
    require(days[0] < review.today <= days[-1] + timedelta(days=1))
    # 只支持原批次凌晨和新批次 07:00。两个截点均早于当日中间价。
    require(review.cutoff.astimezone(ZONE).time() < time(9))
    return _official(review, data, max(d for d in days if d < review.today))


# 阶段 3 对照两地日历得到的查证日期。计划日不能直接写成实际估值日或中间价采用日。
QUARTER_PLANS = {
    "2023-12-31": ("2023-12-29", "2023-12-29"),
    "2024-03-31": ("2024-03-28", "2024-03-29"),
    "2024-06-30": ("2024-06-28", "2024-06-28"),
}


def _quarter(review, record, day, us_plan, cn_plan):
    contract, disclosure, mapping = record["contract"], record["disclosure"], record["mapping"]
    version = text(contract["version"])
    for item in (contract, disclosure, mapping):
        review.use(item)
        require(item["fund_code"] == "017437" and item["share_class"] == "C")
    valued = date.fromisoformat(day)
    require(date.fromisoformat(contract["effective_from"]) <= valued
            and (not contract.get("effective_to") or valued <= date.fromisoformat(contract["effective_to"]))
            and contract["fx"] == "USD_CNY_CENTRAL_PARITY" and contract["index"] == NDX)
    require(disclosure["basis"] == "MANDATORY_DISCLOSURE" and disclosure["valuation_date"] == day
            and disclosure["contract_version"] == mapping["contract_version"] == version
            and mapping["status"] == "VERIFIED" and mapping["valuation_date"] == day
            and mapping["trade_date"] == us_plan and mapping["fixing_date"] == cn_plan
            and text(mapping["fixing_rule"]) and text(mapping["market_rule"]))
    # 这三次前一美股交易日均安排正常收盘。遇到实际时间不符，另作核实。
    close = record["ndx"]
    planned = datetime.combine(date.fromisoformat(us_plan), time(16), NEW_YORK)
    _close(close, NDX, planned, review.cutoff)
    review.use(close)
    _official(review, record, date.fromisoformat(cn_plan))
    return dict(valuation_mapping=day, trade_date=us_plan, fixing_date=cn_plan, contract_version=version,
                evidence_refs=sorted(review.refs))


def review_quarter_valuations(records, *, cutoff):
    """只消费逐份核过的历史合同、强制披露、实际映射、收盘和中间价，不写评分或回填净值。"""
    require(isinstance(cutoff, datetime) and cutoff.utcoffset() is not None)
    if not isinstance(records, dict):
        records = {}
    rows = []
    for day, (us, cn) in QUARTER_PLANS.items():
        review = Review(cutoff)
        result = review.check("US_QUARTER_MAPPING", _quarter, review, records.get(day, {}), day, us, cn)
        rows.append(dict(nav_record=day, previous_us_plan=us, previous_cn_plan=cn, automatic_fill=False,
                         status="VERIFIED" if result else "REVIEW_REQUIRED",
                         **(result or dict(valuation_mapping=None, trade_date=None, fixing_date=None))))
    return rows


def benchmark(review, data, pair, ndx):
    """权重以百分数记录，存款只支持合同明示的税后单利，不推断缺失日或计息规则。"""
    contract = data["contract"]
    review.use(contract)
    version = text(contract["version"])
    require(contract["fund_code"] == "017437" and contract["share_class"] == "C"
            and contract["index"] == NDX and contract["currency"] == "CNY"
            and contract["fx"] == "USD_CNY_CENTRAL_PARITY" and contract["interest"] == "SIMPLE"
            and contract["deposit"] == "CNY_DEMAND_AFTER_TAX")
    stock = number(contract["index_pct"])
    cash = number(contract["deposit_pct"])
    require((stock, cash) == (90, 10))
    basis = {"ACT/365F": 365, "ACT/360": 360}[contract["day_count"]]
    dates, rates = [], []
    domestic, _ = calendar()
    for at, mapping in zip(pair, data["valuations"], strict=True):
        review.use(mapping)
        day = date.fromisoformat(mapping["valuation_date"])
        require(mapping["contract_version"] == version and mapping["fund_code"] == "017437"
                and mapping["status"] == "VERIFIED" and mapping["trade_date"] == str(at.date())
                and day == at.date() and day in domestic)
        dates.append(day)
        rates.append(_official(review, data, day))
    start, end = dates
    require(date.fromisoformat(contract["effective_from"]) <= start < end
            and (not contract.get("effective_to") or end <= date.fromisoformat(contract["effective_to"])))
    before = number(ndx["previous"]["close"], positive=True)
    after = number(ndx["current"]["close"], positive=True)
    fx = number(rates[1]["rate"]) / number(rates[0]["rate"])
    index_pct = (after / before * fx - 1) * 100
    result = {"contract_version": version, "valuation_fx": rates, "ndx_usd_pct": _fmt((after / before - 1) * 100),
              "fx_change_pct": _fmt((fx - 1) * 100), "ndx_cny_pct": _fmt(index_pct),
              "index_contribution_pp": _fmt(index_pct * stock / 100), "deposit_contribution_pp": None,
              "benchmark_pct": None, "interest_days": (end - start).days, "day_count": contract["day_count"]}
    try:
        deposit = data["deposit"]
        review.use(deposit)
        require(deposit["basis"] == contract["deposit"] and deposit["contract_version"] == version
                and date.fromisoformat(deposit["from_date"]) <= start
                and end <= date.fromisoformat(deposit["through_date"]))
        annual = number(deposit["annual_pct"])
        require(annual >= 0)
        deposit_pct = annual * (end - start).days / basis
        result.update(deposit_contribution_pp=_fmt(deposit_pct * cash / 100),
                      benchmark_pct=_fmt((index_pct * stock + deposit_pct * cash) / 100))
    except ERRORS:
        review.gaps.add("US_DEPOSIT_UNVERIFIED")
    return result
