"""每日执行的审阅指引：约束实际分析过程，不自动决定方向或改变严格规则。"""

from datetime import date, datetime, time

from app.services.direction_1d_protocol import ZONE

VERSION = "DAILY_V2_DIRECTION_AND_EVIDENCE_20261217"
CUTOFF_GUIDANCE_VERSIONS = frozenset({
    VERSION, "DAILY_V2_DIRECTION_AND_EVIDENCE_20261204", "DAILY_V2_DIRECTION_AND_EVIDENCE_20261201",
})
FUND_SCHEDULE_START = date(2026, 12, 17)
DOCUMENT = "docs_zhx/implementation/daily-prediction-review-guidance-2026-11-16.md"
CROSS_YEAR_DATE_RULE = (
    "一日、五日、二十日和半年只要跨年，先查本份额适用的官方估值日历。"
    "查不到可核实的跨年日期时，按最近已核日期、本份额通常的估值节奏和所需周期，直接选一个合理的预计目标日，"
    "日期可以是非交易日。一日估下一次估值的时间，五日、二十日只从已核部分往后估剩余长度，"
    "半年沿用基准加六个自然月的日期。标注「预计目标日」，记下推算依据和已查来源。"
    "有足够证据就按预计日期给出方向、把握和改判条件，并保存为带预计日期的参考结果。"
    "官方日期确认后复核目标和方向。实际估值、正式净值和到期核对继续使用已核实日期。"
)


def scheduled_information_time(day, fund_code=None):
    """按原批次的北京时间日期生效，旧批次续办和重跑不扩大信息范围。"""
    return time(7) if fund_code == "017437" and day >= FUND_SCHEDULE_START else time(0, 30)


def scheduled_information_cutoff(window, fund_code=None):
    opened = datetime.fromisoformat(window["window_open_at"])
    if opened.tzinfo is None:
        raise ValueError("DAILY_WINDOW_TIMEZONE_REQUIRED")
    day = opened.astimezone(ZONE).date()
    return datetime.combine(day, scheduled_information_time(day, fund_code), ZONE)


def daily_information_cutoff(window, captured_at, fund_code=None):
    """提前冻结的资料不纳入尚未发生的事实，延迟启动不放宽计划截点。"""
    if captured_at.tzinfo is None:
        raise ValueError("DAILY_CAPTURE_TIMEZONE_REQUIRED")
    return min(scheduled_information_cutoff(window, fund_code), captured_at.astimezone(ZONE))


def review_guidance():
    """每次返回独立快照，供请求和资料冻结回执留证；不含基金名单或旧方向。"""
    return {
        "version": VERSION,
        "document": DOCUMENT,
        "purpose": "动态读取本人持仓，以本期真实资料实际生成四周期分析并正式读回。",
        "requirements": {
            "current_window": "北京时间零点切换，四周期通常从本基金下一个已核实估值日开始，前一估值日为基准。"
            "五日、二十日到第5、第20个估值日，半年从基准日加六个自然月。"
            "比较基准日用于到期验收；以信息截点前最后一个已完成的适用交易时段及已公开消息判断。"
            "以本轮冻结的 information_cutoff 为准。北京时间默认 00:30，017437 自 2026-12-17 起为 07:00。"
            "后续查到的资料应能证明当时已可见。"
            "尚未发生的同日白天行情是未来风险；基准日净值留到验收，保留真实比较日期。",
            "evidence": "按用途补原文，保留公开时间、取得时间、版本和引文。"
            "已成交和已结算按事实，正式公告按实际披露阶段，初步数据按参考，未证实传闻不作主依据。"
            "计划、指引、在手订单可以影响预期，按历史兑现、客户披露、交付与经营现金交叉核对；同源转载只计一次。"
            "报告持仓、当前篮子、现金存量和当期现金流分别说明，不冒充实时全仓。",
            "baseline": "先独立写基准和最强反证，再判断净方向。部分覆盖、未知精确幅度或未来风险"
            "不自动阻断低把握方向；历史股息、低估值和正现金也不自动推出上涨。",
            "sensitivity": "已发生但证据未核实用EVIDENCE_GAP；未来收盘、交付、回款与政策结果用FUTURE_RISK。"
            "涨跌条件同时成立时，逐周期比较已见事实、对本基金的影响强弱和持续性，"
            "给出主方向、定性把握与具体改判条件。不能仅因有反证或有未来风险就留空。"
            "缺资料要按项补查并记录来源与可见时间。经补查仍缺可能翻转方向的已发生核心事实时，"
            "保留正式方向缺项并交付各关键条件下的方向。已知负现金和信用恶化作为反证。",
            "periods": "一日以最新已结束交易时段判断下一估值日；五日比较多日价格、成交与资金承接，"
            "初步份额可作较弱信号，区分份额变化与资产买盘。二十日看经营和政策的持续作用。"
            "半年估计订单到交付、利润和收款的路径，按持仓权重与当前定价比较，以未来披露验证。"
            "逐周期独立取舍，不把单日涨跌乘期限或复制方向。",
            "cross_year_dates": CROSS_YEAR_DATE_RULE,
            "fund_analysis": "002112、008888、017437 自 2026-12-17 按本轮四项专项清单执行。"
            "用 app.commands.fund_daily_analysis 读冻结输入。按 docs_zhx/implementation/daily-analysis-2026-12-16.md "
            "在各周期填写 fund_analysis，复用同一版计算，分别说明方向影响。"
            "已发生事实缺口逐项关联 EVIDENCE_GAP，未来风险另列。盘中快照仅用于风险提示。",
            "conditional": "半年列基准、有利、不利三情景及失效条件；官方终点未核可作条件展望。",
            "publication": "本轮完成sources、prepare、实际撰写、evaluate、reviewed-trial-ref和正式发布读回。"
            "禁止按基金代码套用旧结论，不用旧116项核对、草稿或资料冻结冒充新增预测。",
            "continuation": "同材料同窗口已完成的严格审阅不重复造数；新一期重新分析。"
            "个别基金外部等待不阻断其他基金，仍可解析阅读编译发布的工作必须在本轮推进。",
            "reporting": "分别报告新带已核日期方向、带预计目标日的参考方向、半年条件方向、已审阅暂不判断、资料等待、"
            "尚未审阅和草稿；先报本轮新增，再报沿用旧成果，新增为零明确写零。",
        },
        "automatic_decision": False,
        "changes_strict_validation": True,
    }
