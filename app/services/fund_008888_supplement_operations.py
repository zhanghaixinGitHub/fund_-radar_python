"""008888 合并报表的追加核验。保留本期、同期、原表页号，拒绝用总收现认定订单。"""

from decimal import Decimal

from app.services import fund_008888_company_evidence as company
from app.services.direction_1d_protocol import digest

ITEMS = {"sales": ("利润表", "营业收入"), "cost": ("利润表", "营业成本"),
         "rd": ("利润表", "研发费用"), "purchases": ("现金流量表", "购建固定资产、无形资产和其他长期资产支付的现金")}
COLUMNS = ("current_cny", "previous_cny")


def extract(tables, unit, flows):
    from app.services.fund_008888_operations_watch import _line

    result = {}
    for key, (table, label) in ITEMS.items():
        try:
            pair = company._pair(*_line(tables[table], label, unit))
        except (ValueError, KeyError, ArithmeticError):
            continue
        if any(Decimal(pair[c]) < 0 for c in COLUMNS):
            continue
        if key == "sales" and any(Decimal(pair[c]) != Decimal(flows["revenue"][c]) for c in COLUMNS):
            # 本清单只算营业收入与营业总收入一致的实体经营公司。
            continue
        result[key] = pair
    return result


def _diff(current, prior):
    rows = {}
    for k in sorted(current.keys() & prior.keys()):
        values = [Decimal(current[k][c]) - Decimal(prior[k][c]) for c in COLUMNS]
        if min(values) >= 0:
            rows[k] = company._pair(*values, [current[k]["page"], prior[k]["page"]])
    return rows


def _period(part, extra):
    measures = {}
    for key, label in (("cost", "margin_pct"), ("rd", "rd_pct")):
        if key not in extra or "sales" not in extra:
            continue
        rates = []
        for c in COLUMNS:
            sales, spend = Decimal(extra["sales"][c]), Decimal(extra[key][c])
            if sales <= 0:
                break
            rates.append((sales - spend if key == "cost" else spend) * 100 / sales)
        if len(rates) == 2:
            measures[label] = [str(round(v, 4)) for v in [*rates, rates[0] - rates[1]]]
    if "purchases" in extra:
        cash = part["flows"]["operatingCashflow"]
        measures["cash_less_purchases_cny"] = [
            str(Decimal(cash[c]) - Decimal(extra["purchases"][c])) for c in COLUMNS]
    return dict(rows=extra, **measures)


def _counts(rows, period):
    observed = [r[period] for r in rows.values() if r[period]]
    result = dict(companies=len(observed))
    for key, values in (
        ("margin", [r["margin_pct"][2] for r in observed if "margin_pct" in r]),
        ("rd_intensity", [r["rd_pct"][2] for r in observed if "rd_pct" in r]),
        ("purchases", [r["rows"]["purchases"]["change_cny"] for r in observed if "purchases" in r["rows"]]),
        ("cash_less_purchases", [r["cash_less_purchases_cny"][0] for r in observed if "cash_less_purchases_cny" in r])
    ):
        result[key] = dict(known=len(values), positive=sum(Decimal(v) > 0 for v in values),
                           negative=sum(Decimal(v) < 0 for v in values))
    return result


def _stress(pe):
    if not pe or len(pe) != 2 or not 0 < Decimal(pe[0]) <= Decimal(pe[1]):
        return None
    return {str(change): [str(round(Decimal(v) * 100 / (100 + change), 2)) for v in pe]
            for change in (-10, 0, 10)}


def evaluate(facts, extra, brief):
    rows = {}
    for code, stock in facts["details"].get("stocks", {}).items():
        parts = extra.get(code, {})
        ytd, q = stock["ytd"], stock.get("quarter")
        current = parts.get(ytd["end"], {})
        if not current or ytd["end"] != brief["period"]:
            continue
        item = dict(name=stock["name"], weight_pct=stock["weight_pct"], ytd=_period(ytd, current), quarter=None,
                    reports={k: v["sha256"] for k, v in facts["sources"]["reports"][code].items()})
        if q:
            prior = stock.get("previous_ytd")
            single = _diff(current, parts.get(prior["end"], {})) if prior else current if q == ytd else {}
            item["quarter"] = _period(q, single)
            item["quarter_profit_change_cny"] = q["flows"]["netProfit"]["change_cny"]
            item["quarter_sales_cash_change_cny"] = q["flows"]["salesCash"]["change_cny"]
        for key in ("inventory", "receivables", "contractLiabilities"):
            balance = stock["balance"].get(key) or {}
            if "quarter_change" in balance:
                item[key] = balance["quarter_change"]
        rows[code] = item
    totals = dict(period=brief["period"], reports=sum(len(r["reports"]) for r in rows.values()),
                  ytd=_counts(rows, "ytd"), quarter=_counts(rows, "quarter"),
                  pe_if_profit_changes_pct=_stress(brief.get("pe_ttm")), events_through=brief.get("events_through"),
                  order_stages=brief.get("events", []), incomplete=brief.get("incomplete"))
    for key in ("inventory", "receivables", "contractLiabilities"):
        values = [Decimal(r[key]["change_cny"]) for r in rows.values() if key in r]
        totals[key] = dict(qoq_known=len(values), increased=sum(v > 0 for v in values))
    divergence = [r for r in rows.values() if r["quarter"] and Decimal(r["quarter_profit_change_cny"]) > 0
                  and Decimal(r["quarter_sales_cash_change_cny"]) < 0]
    totals["profit_up_sales_cash_down"] = dict(names=[r["name"] for r in divergence],
                                              weight_pct=str(sum(Decimal(r["weight_pct"]) for r in divergence)))
    return dict(summary=totals, companies=rows, version=digest([rows, totals]), formal=False,
                limits="毛利率、研发费用率为本期、同期、差额百分点。购建支出只含长期资产现金支出。"
                       "经营净现金减购建支出不等于单笔回款。滚动市盈率仅作价格不变的利润压力测试。")
