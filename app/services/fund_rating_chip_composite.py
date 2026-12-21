"""008888 的五项月评，从归档观测重放，与其他基金的评分方法互不影响。"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from statistics import stdev

REVISION = "chip-link-composite-v1"
CODE = "008888"
NAMES = {
    "execution": "跟踪质量", "return": "同类收益排名", "risk": "下跌风险",
    "holdings": "持仓集中度", "fee": "买卖费用",
}
WEIGHTS = dict(zip(NAMES, (25, 25, 25, 15, 10), strict=True))
EXPLANATIONS = {
    "execution": "近一年年化跟踪误差按合同披露的 4% 目标换算；日均绝对偏离超过 0.35% 时提示。",
    "return": "比较同指数联接 C 类的同期含分红净值收益；一年与三年排名分按 30% 和 70% 合成。",
    "risk": "比较近三年合同基准最大跌幅，相同基准只计一次；同时展示本基金实际跌幅。",
    "holdings": "按同报告期合并直接持股和目标 ETF 的间接持股；最大单只和前十大占比各自排名，取较低分。",
    "fee": "统一按持有一年计申购和赎回费用；基金运作费用已通过费后净值进入收益排名。",
}


def _number(value, *, nonnegative=True):
    result = Decimal(str(value))
    if not result.is_finite() or (nonnegative and result < 0):
        raise ValueError("CHIP_RATING_INVALID_NUMBER")
    return result


def _metric(name, value, period, unit="%"):
    return {"name": name, "value": str(value), "unit": unit, "period": period}


def _rank(rows, key, target, value, *, higher=False, minimum=2):
    if len(rows) < minimum or len({row[key] for row in rows}) != len(rows):
        raise ValueError("CHIP_RATING_COMPARISON_SCOPE")
    own = next((row for row in rows if row[key] == target), None)
    if own is None:
        raise ValueError("CHIP_RATING_COMPARISON_TARGET")
    values = [value(row) for row in rows]
    selected = value(own)
    ahead = sum((x > selected if higher else x < selected) for x in values)
    rank = Decimal(ahead + 1) + Decimal(values.count(selected) - 1) / 2
    return rank, Decimal(100) * (len(rows) - rank) / (len(rows) - 1)


def _tracked(values, period):
    rows = values["daily_changes"]
    days = [date.fromisoformat(row[0]) for row in rows]
    if len(days) < 2 or days != sorted(set(days)) or days[-1].isoformat() != period:
        raise ValueError("CHIP_RATING_TRACKING_DATES")
    differences = [_number(row[1], nonnegative=False) for row in rows]
    error = stdev(differences) * Decimal(250).sqrt() * 100
    daily = sum(map(abs, differences)) * 100 / len(days)
    score = 100 / (1 + Decimal(2) / 3 * error / 4)
    metrics = [_metric("年化跟踪误差", f"{error:.4f}", period), _metric("日均绝对偏离", f"{daily:.4f}", period)]
    if daily > Decimal("0.35"):
        metrics.append(_metric("跟踪目标提示", "日均绝对偏离超过 0.35%", period, ""))
    return score, metrics


def _performance(values, period):
    metrics, scores = [], []
    for key, years, label in (("one_year", 1, "近一年"), ("three_year", 3, "近三年年化")):
        group = values[key]
        if not date.fromisoformat(group["start_date"]) < date.fromisoformat(period):
            raise ValueError("CHIP_RATING_RETURN_DATES")
        rows = group["peers"]

        def annual(row, years=years):
            return 100 * ((_number(row["end"]) / _number(row["start"])) ** (Decimal(1) / years) - 1)

        rank, score = _rank(rows, "code", CODE, annual, higher=True, minimum=3)
        scores.append(score)
        window = f"{group['start_date']} 至 {period} · {group['scope']}"
        metrics.append(_metric(f"{label}排名", f"{rank}/{len(rows)}", window, ""))
        for row in sorted(rows, key=annual, reverse=True):
            metrics.append(_metric(f"{label} · {row['code']} {row['name']}", f"{annual(row):.2f}", window))
    return (scores[0] * 3 + scores[1] * 7) / 10, metrics


def _risk(values, period):
    rows = values["benchmarks"]
    rank, score = _rank(rows, "index", "980017", lambda row: _number(row["drawdown"]))
    own = next(row for row in rows if row["index"] == "980017")
    metrics = [
        _metric("三年合同基准最大跌幅", f"{_number(own['drawdown']):.2f}", period),
        _metric("合同基准跌幅排名（由浅到深）", f"{rank}/{len(rows)}", period, ""),
        _metric("三年本基金实际最大跌幅", f"{_number(values['fund_drawdown']):.2f}", values["fund_drawdown_period"]),
    ]
    return score, metrics


def _holdings(values, period):
    rows = values["peers"]
    report_date = values["report_date"]
    if date.fromisoformat(report_date) > date.fromisoformat(period):
        raise ValueError("CHIP_RATING_HOLDINGS_DATE")
    single, single_score = _rank(rows, "code", CODE, lambda row: _number(row["largest"]))
    top, top_score = _rank(rows, "code", CODE, lambda row: _number(row["top_ten"]))
    own = next(row for row in rows if row["code"] == CODE)
    if any(not 0 <= _number(row["largest"]) <= _number(row["top_ten"]) <= 100 for row in rows):
        raise ValueError("CHIP_RATING_HOLDINGS_WEIGHTS")
    return min(single_score, top_score), [
        _metric("最大单只股票占比", f"{_number(own['largest']):.2f}", report_date),
        _metric("最大单只占比排名（由低到高）", f"{single}/{len(rows)}", report_date, ""),
        _metric("前十大股票占比", f"{_number(own['top_ten']):.2f}", report_date),
        _metric("前十大占比排名（由低到高）", f"{top}/{len(rows)}", report_date, ""),
    ]


def _fee(values, period):
    purchase, redemption, operation = map(_number, (values["purchase"], values["redemption"], values["operation"]))
    return 100 / (1 + Decimal(2) / 3 * (purchase + redemption)), [
        _metric("标准申购费率", purchase, period), _metric("持有一年赎回费率", redemption, period),
        _metric("年化运作综合费率（随分披露）", operation, values["disclosure_date"]),
    ]


def calculate(bundle):
    doc = bundle["reviewed_document"]
    cutoff = date.fromisoformat(bundle["as_of_date"])
    if (bundle["fund_code"], doc.get("code"), doc.get("as_of"), doc.get("revision")) != (
        CODE, CODE, cutoff.isoformat(), REVISION,
    ):
        raise ValueError("CHIP_RATING_INPUT_IDENTITY")
    observations = doc["observations"]
    if not set(observations) <= set(NAMES):
        raise ValueError("CHIP_RATING_INPUT_DIMENSIONS")
    calculators = dict(zip(NAMES, (_tracked, _performance, _risk, _holdings, _fee), strict=True))
    dimensions = {}
    with localcontext() as context:
        context.prec = 40
        for key, weight in WEIGHTS.items():
            item = observations.get(key)
            metrics, sources = [], []
            score, state = Decimal(50), "默认分"
            if item:
                period = date.fromisoformat(item["as_of"])
                distance = (cutoff.year - period.year) * 12 + cutoff.month - period.month
                if period > cutoff or (distance == 0 and period != cutoff):
                    raise ValueError("CHIP_RATING_OBSERVATION_DATE")
                if distance <= 3:
                    sources = item["sources"]
                    if not sources:
                        raise ValueError("CHIP_RATING_OBSERVATION_SOURCE")
                    score, metrics = calculators[key](item["values"], item["as_of"])
                    state = "当期" if not distance else f"沿用 {period} 实测"
            dimensions[key] = {"candidate": str(score.quantize(Decimal("0.000000000001"))),
                               "metrics": metrics, "sources": sources, "state": state, "weight": weight}
        total = sum(Decimal(row["candidate"]) * row["weight"] for row in dimensions.values()) / 100
    weight = sum(row["weight"] for row in dimensions.values() if row["state"] == "当期")
    return {"dimensions": dimensions, "status": "SCORED",
            "score": str(total.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
            "point_weight": str(weight), "partial_score": None}


def _summary(bundle, calculated, *, with_coverage):
    estimated = [f"{NAMES[key]}{row['state']}" for key, row in calculated["dimensions"].items()
                 if row["state"] != "当期"]
    label = "估算分。" + "；".join(estimated) + "。" if estimated else "五项均采用当期数据。"
    if with_coverage:
        carried = sum(row["weight"] for row in calculated["dimensions"].values() if row["state"].startswith("沿用 "))
        default = sum(row["weight"] for row in calculated["dimensions"].values() if row["state"] == "默认分")
        label += f"当期实测占 {calculated['point_weight']}%，历史沿用占 {carried}%，默认估算占 {default}%。"
    return f"五项综合评分。{label}" + " ".join(bundle["reviewed_document"].get("alerts", []))


def historical_summary(bundle, calculated):
    """旧版与现版用同一评分方法。只按原观测逐字生成旧摘要，包括所有估算项和既有提醒。"""
    return _summary(bundle, calculated, with_coverage=False)


def public_evidence(bundle, calculated):
    from app.services.fund_rating_reviewed_snapshot import KEYS

    as_of = bundle["as_of_date"]
    dimensions = [
        {"key": KEYS[key], "name": name, "score": f"{Decimal(row['candidate']):.2f}",
         "explanation": f"权重 {row['weight']}%。{EXPLANATIONS[key]} 取值状态：{row['state']}。",
         "metrics": row["metrics"], "sources": row["sources"]}
        for (key, name), row in zip(NAMES.items(), calculated["dimensions"].values(), strict=True)
    ]
    doc = bundle["reviewed_document"]
    holdings = doc["observations"].get("holdings") or {}
    return {
        "score": calculated["score"], "summary": _summary(bundle, calculated, with_coverage=True),
        "comparison": {"category": "A 股半导体及芯片指数联接 C 类", "currency": "CNY",
                       "productCount": len(holdings.get("values", {}).get("peers", [])),
                       "scope": "收益按同指数联接 C 类比较；跌幅与持仓按主题同类比较", "period": f"截至{as_of}"},
        "dimensions": dimensions, "dataDates": {"nav": as_of, "holdings": bundle["holding_date"],
                                                 "fees": bundle["data_dates"]["fees"]},
        "limitations": ["同指数样本较少，名次变化可能明显影响分数。",
                        "基准跌幅按官方指数日线及合同权重复算，持仓采用同期季报。"],
        "scoreCoverage": {"pointWeight": calculated["point_weight"], "intervalWeight": "0",
                          "missingWeight": str(100 - int(calculated["point_weight"])),
                          "pointDimensions": sum(row["state"] == "当期" for row in calculated["dimensions"].values()),
                          "intervalDimensions": 0},
    }
