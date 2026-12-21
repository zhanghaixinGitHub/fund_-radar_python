"""三只独立任务的专项调查清单和取件顺序。规则按原批次生效。"""

from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, scheduled_information_cutoff
from app.services.prediction_window_v2 import is_midnight

TOPICS = {
    "002112": {
        "allocation": ("股债仓位和披露时效", "本份额最近定报的资产组合、基金净资产及财务附注",
                       "用同一分母列股票、债券和流动资产。记披露日、报告期、距截点天数和覆盖局限，"
                       "按原仓位、降低和提高股仓分别分析四周期，标明假设、换仓约束与方向翻转条件。"),
        "bonds": ("债券、利率、信用和现金缓冲", "定报债券明细、久期与信用附注、债券指数和利率原件",
                  "核期限、利率变化、信用利差和变现能力。区分存款、备付金、可用现金和未披露资产。"
                  "明确未持债需有定报依据，不能把未披露当零。"),
        "events": ("重大公告及持仓变动", "管理人更正、上市公司公告及交易所换股和终止上市记录",
                   "列受影响的实际持仓、权重、订单和回款。对照上次已核事件，仅追踪后续变化，"
                   "写出是否影响本期方向、本人建议及改判条件。"),
        "peers": ("本基金数据和比较组缺口", "本份额实际净值、分红、月评原件和可比基金同期记录",
                  "分开列自身缺口和比较组缺口，说明分别影响哪些分项、权重及中长期判断。"),
    },
    "008888": {
        "risk": ("本份额实际回撤与合同基准风险", "008888 复权净值、分红和同期合同业绩比较基准序列",
                 "对齐日期和区间，比较各自峰谷、最大回撤、额外损失及基准下跌日偏离。"
                 "不能用 980017 裸指数替代合同基准，不改原风险评分。"),
        "breadth": ("芯片板块涨跌广度与前十大贡献", "008888、159995 同期持仓报告、国证芯片指数和成分股行情",
                    "联接直持与目标基金穿透分开。给样本和缺价数，分列涨平跌、披露覆盖、头部贡献和背离。"
                    "最新前十与较早完整名单分开，不跨季混算。"),
        "operations": ("产业政策、经营兑现和现金流", "政策发布机关、交易所公告和公司财务报告",
                       "按持仓公司核政策适用、订单、交付、利润和回款。签约或政策表态不能当成已确认利润，"
                       "指出设备、材料、制造、存储等环节的差异。"),
        "flows": ("资金与经营是否同向", "159995 份额与净值披露、交易所成交数据及公司原文",
                  "区分净申赎、价格变动、成交和分类资金流，核对资金变化能否获得订单或利润印证。"),
    },
    "017437": {
        "contribution": ("美股逐只收盘与价格贡献", "本份额定报、交易所日历、前后两次已完成且已公开的常规收盘",
                         "逐股核实代码、权重、日期、前收与收盘价、贡献、分红和拆股。说明报告年龄、"
                         "覆盖权重、未披露和缺价部分。纳指100独立核实，QQQ 只作对照。"),
        "earnings": ("真实持仓经营和估值", "美国证券交易委员会披露、公司投资者关系原文及当期可比价格",
                     "分公司核实收入、盈利、自由现金流和资本开支，区分实际结果与指引，判断盈利能否支撑估值。"),
        "macro": ("利率、宏观和外汇", "美联储、美国财政部、官方经济发布和中国外汇交易中心",
                  "分列利率、实际收益率、经济数据和预期。区分中间价、市场汇率和未来合同估值汇率，"
                  "说明汇率方向、时间错位及对冲缺口。"),
        "concentration": ("集中度和跨市场风险", "实际持仓报告、基金合同及跨市场交易公告",
                          "核前三大和科技行业集中、未披露部分、错市、申赎和净值披露延迟。"
                          "本人产品重叠及交易条件在建议环节另查，不回填进预测。"),
    },
}
OPTIONAL = "aux_us_intraday"


def active(code, window):
    return (code in TOPICS and is_midnight(window) and bool(window.get("window_open_at"))
            and scheduled_information_cutoff(window, code).date() >= FUND_SCHEDULE_START)


def requirements(code, window):
    if not active(code, window):
        return []
    items = {"analysis_" + name: entry for name, entry in TOPICS[code].items()}
    if code == "017437":
        items[OPTIONAL] = ("有条件核实美股盘中波动", "可追溯的交易所常规时段历史快照及原始时间戳",
                           "仅作风险补充。07:00 常规盘已结束，不把盘后行情当盘中。缺少合格快照可跳过，"
                           "不得代替收盘、进入评分或单独决定方向。")
    return [
        {"id": field, "check_key": field, "item": label, "use": "四周期预测", "source": source,
         "timing": "known_at_cutoff", "data_window": "按本轮截点核实最新可见资料和相应比较期",
         "collection": "专项资料核查与计算", "verification": rule,
         "horizons": ["T1", "T5_V1", "T20_V1", "M6_V1"] if field != OPTIONAL else []}
        for field, (label, source, rule) in items.items()
    ]


def prioritize(tasks, code, window, portfolio=None):
    """只改变首次派工顺序，清单项和日期均保留。未取得同轮观察名单时先核对组合。"""
    if not active(code, window):
        return tasks
    watch = {"CLOSE:" + row["security"] for row in (portfolio or {}).get("watch", []) if row.get("security")}
    core = {"NAV", "MATERIALS", "NOTICES", "VALUATION_CALENDAR", "prediction_exposure",
            "TARGET:159995", "CLOSE:159995.SZ", "CLOSE:980017.SZ", "CLOSE:NDX.US", "FX"}

    def rank(row):
        field = row["field"]
        if field in core:
            return 0
        if field in watch or field.startswith("analysis_") or field == "discovery_companies":
            return 1
        if field in {OPTIONAL, "discovery_discussion", "discovery_research", "discovery_articles"}:
            return 4
        if field.startswith("CLOSE:") and not row.get("material_change"):
            return 3
        return 2

    return sorted(tasks, key=rank)
