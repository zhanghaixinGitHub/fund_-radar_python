"""对首次 30 分钟试算的 29 个未通过项逐项对账。不得据此回填原清单或发布。"""

from copy import deepcopy
from decimal import Decimal

from app.services import fund_008888_local as local
from app.services import fund_008888_local_checks as checks
from app.services import fund_008888_local_rating as rating
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import ROOT, historical_input, require, stamp
from app.services.fund_daily_commander import identity
from app.services.fund_exposure_common import read

# 第一列是本机能核到的部分，第二列给出仍需什么才能关闭原待办。仅用于该历史样本。
TASKS = {
    "analysis_risk": ("nav", "逐日复权净值、峰谷和最大回撤", "完整同期合同基准及使用许可、基准下跌日偏离"),
    "analysis_breadth": ("market", "同季前十涨平跌、成交及直接与间接贡献", "全板块同期可核成分及连续行情，核成交口径"),
    "analysis_operations": ("companies", "十家公司现金流、应收、存货和订单阶段",
                            "政策适用、逐单交付、验收、收入及收款"),
    "analysis_flows": ("market", "分开核份额、成交、资金观察和经营现金",
                       "连续同指数份额和可用的行业资金原文，核经营持续性"),
    "discovery_companies": ("companies", "逐家季报和已收经营公告", "完整调研原文及事项更新"),
    "rating_execution": ("nav", "复核原评分的沿用月份和本份额净值", "同期合同组合、分红及日偏离，不拿裸指数替代"),
    "rating_return": ("nav", "三条同指数 C 类曲线、两段排名及分项得分", "分红与拆分另核，原批次无新发布许可"),
    "rating_risk": ("nav", "三年实际最大回撤及发生日期", "同类合同基准去重及三年同期风险"),
    "rating_holdings": ("valuation", "最大持股、合并前十与披露覆盖", "同季可比组、其余持仓和正式用途许可"),
    "rating_cost": ("fees", "C 类标准申购及持有一年赎回费、运作费用", "合同全文、生效变更和评分复用许可"),
    "rating_product_detail": ("valuation", "联接与目标基金同季权重分解", "当日指数权重、实际仓位与跟踪差"),
    "prediction_t1": ("requests", "一日原始请求、已核收盘、头部贡献", "短期真实买盘和同批方向发布读回"),
    "prediction_t5_v1": ("requests", "五日原始请求、连续行情覆盖", "连续广度、同指数净申赎和方向发布读回"),
    "prediction_t20_v1": ("requests", "二十日原始请求、存货和经营证据", "交付回款及同批方向发布读回"),
    "prediction_m6_v1": ("requests", "半年原始请求、盈利及估值情景", "景气持续性、资本开支、估值变化与同批方向读回"),
    "prediction_target_159995": ("market", "同日收盘、净值和折溢价事后对照", "净值及份额公开时刻、成交额口径"),
    "advice_rating": ("rating", "原评分各维度与原读回值一致", "当轮有效性诊断与全部变更公告读回"),
    "advice_predictions": ("requests", "四期分析请求同一批次", "同批正式方向及建议引用读回"),
    "advice_conditions": ("account", "账户、渠道快照和申赎费率分档", "实际执行时渠道、限额、份额批次、到账及个人约束"),
    "outcome_nav": ("outcomes", "复算到期观察样本方向和去重", "完整到期清单、分红规则和正式结果读回"),
    "prediction_company_news": ("events", "按时点区分原始公告与待核条目", "未核时点、公司影响与四期实际引用"),
    "advice_overlap": ("account", "按当轮账户区分已知重叠与缺权重持仓", "剩余权重、逐股金额及全行业穿透"),
    "advice_announcement_tradeoff": ("events", "可用公告、经营阶段及反向证据", "建议发布编号、实际取舍和页面读回"),
    "discovery_basics": ("fees", "月评费用、持仓覆盖和同类收益", "最新规模、持有人、经理变更和份额核对"),
    "discovery_policy": ("events", "原文及生效日、区分管制与订单", "公司产品适用清单、审批和已发生影响"),
    "discovery_flows": ("valuation", "成交集中度和有边界的前十估值区间", "当日股本、全板块估值、分类资金口径和许可"),
    "discovery_articles": ("directories", "目录链接去重和公开时点筛查", "资讯原文与持仓关系及复用许可"),
    "discovery_research": ("directories", "按股票、机构、预测年份筛出可比研报线索", "两期研报原文、假设和盈利预测变动"),
    "discovery_discussion": ("directories", "识别访问中止、格式变化和时点未核",
                             "仅等待合规可访问样本，不用社区线索决定方向"),
}
READBACK = {"prediction_t1", "prediction_t5_v1", "prediction_t20_v1", "prediction_m6_v1",
            "advice_rating", "advice_predictions", "advice_announcement_tradeoff", "outcome_nav"}


def ledger(pending, proofs):
    require(len(pending) == len(set(pending)) and set(pending) == TASKS.keys(), "GAP_SCOPE")
    rows = []
    for field in pending:
        key, checked, missing = TASKS[field]
        group = ("ACCESS" if field == "discovery_discussion" else "READBACK" if field in READBACK
                 else "DIRECTORY" if key == "directories" else "PARTIAL")
        require(proofs.get(key), "PROOF_" + key)
        rows.append(dict(field=field, group=group, checked=checked, remains=missing,
                         evidence=key, version=digest(proofs[key]), accepted=False))
    return rows


def _verify(parts, packet):
    market = packet["market"]
    date = market["trade_day"]
    registered = parts["market"]["details"]["registered"]
    current = registered["daily"][date]
    require(len(registered["daily"]) >= 2 and current["current_recheck"] and current["breadth"]["matched"] == 10
            and abs(Decimal(str(current["combined_pp"])) - Decimal(market["contribution_pp"])) <= Decimal("0.00005"),
            "PRICE_COVERAGE")
    holdings = {r[0]: Decimal(r[1]) for r in market["top10"]}
    companies = parts["companies"]["companies"]
    valuation = parts["valuation"]["details"]
    require(len(holdings) == len(companies) == len(valuation["stocks"]) == 10
            and {r["name"]: Decimal(r["weight_pct"]) for r in companies.values()} == holdings
            and {r["code"] for r in valuation["stocks"]} == set(companies)
            and Decimal(str(current["etf"]["close"])) == Decimal(valuation["etf"]["close"])
            and parts["companies"]["events"] and parts["nav"].get("details") and parts["fees"].get("details"),
            "LOCAL_PROOFS")
    exchange = parts["market"]["details"]["exchange_observation"]
    require(exchange["daily_delta_shares"]["159995"][date] == market["etf_share_delta"], "ETF_UNITS")


def trial():
    packet = historical_input()
    cutoff, end = stamp(packet["cutoff"]), stamp(packet["end"])
    directory = ROOT / "daily-prediction-20261219-fund-008888"
    worker = directory / "worker-evidence/008888"
    binding = identity(read(directory / "run.json"))
    parts = local.analyze(directory, cutoff, end)
    _verify(parts, packet)
    formal = rating.reconcile(directory, cutoff, end, packet, parts)
    proof = dict(parts, requests=packet["requests"], events=deepcopy(packet["events"]), rating=formal,
                 account=checks.accounts(worker, binding, cutoff, end),
                 outcomes=checks.outcomes(worker, cutoff, end), directories=checks.directories(directory, cutoff, end))
    rows = ledger(packet["collection"]["unresolved"], proof)
    # 上轮摘要里曾保留了仅限事后核对的净值和份额。这次直接移出模型可见数据。
    for k in ("nav_pct_reference", "etf_share_delta"):
        packet["market"].pop(k)
    packet["market"]["limits"] = "仅披露前十。份额和最新净值公开时间未核，目录资金仅供排查，均不参与判断。"
    # 划款日序由程序按对应版本单独附原句，模型只评估是否需要复核渠道。
    replaced = 0
    for row in packet["events"]["events"]:
        if row[0] == "2026-12-18" and "招募说明书" in row[1] and "T＋7日" in row[2]:
            row[2] = row[2].split("正常情况下")[0]
            replaced += 1
    require(replaced == 1, "SETTLEMENT_SOURCE")
    packet["account"]["settlement"] = "划款条款由程序单独引用原文。不要生成划款、结算或到账天数，不承诺到账。"
    packet["local"] = local.compact(parts)
    packet["local"]["valuation"]["limits"] = (
        "公告已提示中芯国际港股增发等变动。区间只反映季末比例舍入，不覆盖季后增减股，"
        "也不代表当日实际估值区间，不能单凭倍数认定高估或低估。")
    packet["local"]["companies"]["period_basis"] = "年初至三季末。旧单只作背景，不累计、不推断回款。"
    packet["rating"]["benchmark_missing"] = formal["benchmark_missing"]
    packet["rating"]["tracking_basis"] = "沿用 9 月末，基金回撤不代表相对合同基准的额外损失。"
    require(all(digest(proof[row["evidence"]]) == row["version"] for row in rows), "EVIDENCE_VERSION")
    packet["batch_key"] = digest([packet, rows])
    return packet, rows, proof
