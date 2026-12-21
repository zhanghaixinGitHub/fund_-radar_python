"""只输出本次核过的范围。季度和累计分开，订单进展按公告逐条列示。"""

import json
from decimal import Decimal

STAGES = {"order": "收到订单", "signing": "签订", "delivery": "交付", "acceptance": "验收",
          "revenue": "确认收入", "collection": "回款"}


def _amount(raw):
    return "待核" if raw is None else f"{Decimal(raw) / 100000000:,.2f}"


def _range(row):
    return "待核" if not row else "–".join(map(str, row))


def _stages(event):
    names = [text for key, text in STAGES.items() if key in event["verified"]]
    return "、".join((["送样"] if event["sample"] else []) + names) or "待核"


def _orders(facts):
    usage = {row["source"]["id"]: row["source"]["use"] for row in facts["details"].get("events", [])}
    for event in facts["brief"].get("events", []):
        key = event["id"]
        amount = event.get("amount_ex_tax_cny")
        label = ("约" if event.get("approximate") else "") + _amount(amount) + " 亿元" if amount else "未核金额"
        yield [event["date"], event["name"], event["customer"] or event["product"], label, _stages(event),
               "历史背景" if usage.get(key) != "CHECKED" else "已核原文"]


def _cash(row, period):
    return _amount((row.get(period) or {}).get("flows", {}).get("operatingCashflow", {}).get("current_cny"))


def compact(info, value, facts):
    v, o = value["brief"], facts["brief"]
    scenario = v.get("scenario", {})
    rows = facts["details"].get("stocks", {})
    events = list(_orders(facts))
    result = dict(status=info["status"], close=info["through"], period=info["period"], priced=info["price_count"],
                  reports=info["statements"], quarter_count=info["quarters"], coverage_pct=scenario.get("coverage_pct"),
                  pe_ttm=scenario.get("pe_ttm"), pb=scenario.get("pb"), premium_pct=v.get("etf_premium_pct"),
                  negative_ytd=o.get("negative_cash"), negative_q=o.get("quarter_negative_cash"),
                  sales_cash_down_q=o.get("quarter_sales_cash_down"),
                  cash_unit="公司、累计与单季度经营现金净额（亿元）",
                  cash=[[r["name"], _cash(r, "ytd"), _cash(r, "quarter")] for r in rows.values()],
                  weight_pct={r["name"]: r.get("weight_pct") for r in rows.values()},
                  events_through=o.get("events_checked_through"), incomplete=o.get("incomplete_catalogs"),
                  combined_catalog_count={k: rec["union_count"] for k, rec in o.get("catalog_unions", {}).items()},
                  events=events[-4:], event_count=len(events), corrections=len(o.get("corrections_pending", [])),
                  conflicts=len(o.get("conflicts", [])), leads=info.get("notice_count"),
                  gaps=["估值假设季后股本不变。只覆盖披露样本，后续更正和公告需查变。",
                        "订单只列已核阶段，不含税。送样不能当订单，企业收现不能证明单笔回款。"])
    if info["status"] != "CALCULATED":
        result["gaps"].append("本轮部分凭据待核，缺项不沿用。")
    if len(json.dumps(result, ensure_ascii=False).encode()) > 2400:
        result.pop("cash")
        result["cash_unit"] = "逐家公司明细见本机经营核对表"
    return result


def _rate(value):
    return "待核" if value is None else str(value) + "%"


def markdown(info, value, facts):
    v, o = value["brief"], facts["brief"]
    scenario = v.get("scenario", {})
    changes = info["changes"]
    stocks = facts["details"].get("stocks", {})
    prices = {r["code"]: r for r in value["details"].get("stocks", [])}
    history = value["sources"].get("history_check", {})
    lines = ["# 008888 估值、经营现金流和订单进展", "",
             f"收盘日为 {info['through']}，持仓披露期末为 {info['period']}。本版核验于 {info['checked_at']}。",
             f"估值覆盖 {len(prices)}/10 家，现金流累计和单季度分别核到 {len(stocks)}/10、{info['quarters']}/10 家。",
             "本表用于核对原件和查找缺口。正式评分、预测、建议按原批次另行验收。", "", "## 披露持仓估值", "",
             f"假设披露期后股本不变，合计覆盖基金净资产 {_rate(scenario.get('coverage_pct'))}。"
             f"静态市盈率 {_range(scenario.get('pe_static'))} 倍，滚动市盈率 {_range(scenario.get('pe_ttm'))} 倍，"
             f"市净率 {_range(scenario.get('pb'))} 倍。159995 同日折溢价为 {_rate(v.get('etf_premium_pct'))}。",
             f"本机财报索引核验时间为 {history.get('index_checked_at') or '待核'}。"
             "披露之后的增发、拆股和更正会改变估算。"]
    if changes.get("previous_pe_ttm"):
        lines.append(f"前一交易日 {changes['date']} 同一名单的滚动市盈率为 {_range(changes['previous_pe_ttm'])} 倍。")
    else:
        lines.append("前一交易日没有可比较的同版估值记录。")
    if changes["status"] == "COMPARED":
        lines.append(f"对比前一个交易日的本机记录，{len(changes['changed_statements'])} 家报表数值变化，"
                     f"{len(changes['incomparable'])} 家缺少可比数据。"
                     f"增加 {len(changes['new_announcements'])} 份已核经营公告，"
                     f"{len(changes['changed_announcements'])} 份核实内容有变，"
                     f"{len(changes['no_longer_verified'])} 份不再满足核验条件。")
    lines += ["", "## 逐家公司核对", "",
              "金额单位为亿元，净现比为单季度经营现金净额除以同期合并净利润。"
              "单季现金流由两期累计数相减，销售收现包含预收和以前期间货款。",
              "", "| 公司 | 权重 | 滚动市盈率（倍） | 累计经营现金净额 | 单季经营现金净额 | "
              "上年同季 | 单季净现比 | 单季销售收现同比 |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for code in sorted(set(stocks) | set(prices), key=lambda k: -Decimal((stocks.get(k) or prices[k])["weight_pct"])):
        stock, price = stocks.get(code, {}), prices.get(code, {})
        q = stock.get("quarter") or {}
        flows = q.get("flows", {})
        row = [(stock or price)["name"], _rate((stock or price)["weight_pct"]), _range(price.get("pe_ttm")),
               _cash(stock, "ytd"), _cash(stock, "quarter"),
               _amount(flows.get("operatingCashflow", {}).get("previous_cny")),
               q.get("cash_to_profit") or "待核", _rate(flows.get("salesCash", {}).get("yoy_pct"))]
        lines.append("| " + " | ".join(map(str, row)) + " |")
    if stocks:
        lines += ["", "## 应收、存货与合同负债", "",
                  "表中列出期末余额和相对上一季末的变化。没有可比原值时保留待核。", "",
                  "| 公司 | 应收账款（亿元） | 环比 | 存货（亿元） | 环比 | 合同负债（亿元） | 环比 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for item in stocks.values():
            row = [item["name"]]
            for key in ("receivables", "inventory", "contractLiabilities"):
                part = item["balance"].get(key) or {}
                row.extend([_amount(part.get("current_cny")), _rate(part.get("quarter_change", {}).get("qoq_pct"))])
            lines.append("| " + " | ".join(row) + " |")
    for name, evidence in o.get("contract_blanks", {}).items():
        lines += ["", f"{name} {evidence['period']} 合同负债期末栏空白，期初为 {evidence['opening_cny']} 元。"
                  f"流动负债合计减去其余项目后相差 {evidence['residual_cny']} 元。未将空白填成零，环比留空。"]
    lines += ["", "## 订单核验", "",
              f"最近目录截点为 {o.get('events_checked_through') or '待核'}，"
              f"覆盖完整的有 {o.get('complete_catalogs', 0)}/10 家。"
              f"最近一次核对经营公告原文的时间为 {o.get('latest_event_checked_at') or '待核'}。",
              "各项只按该公告明确披露的阶段记录。金额不含税，不能据此确认未来收入或回款。", ""]
    for name in o.get("incomplete_catalogs") or {}:
        union = o.get("catalog_unions", {}).get(name)
        if union:
            lines.append(f"- {name}当批收到 {union['received']}/{union['total']} 条，与 {union['prior_day']} "
                         f"同源目录逐项比对后可核到 {union['union_count']}/{union['total']} 条。"
                         "补出的公告只用于核对覆盖范围，保留当批原页缺口。")
            for row in union["added"]:
                lines.append(f"  - [{row['title']}]({row['url']})")
    events = o.get("events", [])
    refs = {e["source"]["id"]: e["source"]["url"] for e in facts["details"].get("events", [])}
    for event, row in zip(events, _orders(facts), strict=True):
        day, name, subject, amount, stages, use = row
        missing = "、".join(name for k, name in STAGES.items() if k in event["missing"])
        suffix = "。待核" + missing if missing else ""
        lines.append(f"- [{day} {name}]({refs[event['id']]})　{subject}，{amount}。"
                     f"已核阶段为{stages}（{use}）{suffix}。")
    if not events:
        lines.append("没有可核实阶段的订单原件，不能按零订单处理。")
    lines += ["", "## 仍待核实", ""]
    if info["notice_status"] == "UNAVAILABLE":
        lines.append("- 本机近期公告目录待核，暂不能判断新增情况。")
    else:
        lines.append(f"- 近期目录筛选出 {info['notice_count']} 条来源记录。"
                     "不同来源可能对应同一公告，不能据此统计订单笔数或认定新进展。")
    for note in dict.fromkeys(value["gaps"] + facts["gaps"]):
        lines.append("- " + note)
    lines += ["", f"[估值计算与来源](valuation/{info['valuation']}.json) · "
              f"[经营核对与来源](operations/{info['operations']}.json) · "
              f"[待查公告索引](notices/{info['notices']}.json)", ""]
    return "\n".join(lines)
