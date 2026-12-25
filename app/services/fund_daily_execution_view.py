"""从同一份运行回执生成可阅读的每日摘要。没有观测值时不填零。"""

from collections import Counter
from datetime import datetime

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_topics import TOPICS

PERIODS = {"T1": "一日", "T5_V1": "五日", "T20_V1": "二十日", "M6_V1": "半年"}
DRIVERS = {"EVENT": "事件", "RATES_POLICY": "利率与政策", "PRICE_CONTINUATION": "行情延续",
           "OPERATING": "经营", "ASSET_INCOME": "资产收益"}
NOTES = {
    "SKIPPED_NON_TRADING_DAY": "当日休市，无需启动研究",
    "CALENDAR_UNAVAILABLE": "基金估值日历待核，不按普通工作日推断",
    "PREDICTION_WINDOW_UNAVAILABLE": "当日为交易日，正式预测日期待核",
    "CALENDAR_BLOCK_UNCONFIRMED": "交易日检查的拦截结果或模型用量待核",
    "OFFLINE_AT_SCHEDULE": "有开关机记录支持计划时刻处于关机期间，未见派发",
    "POWER_EVIDENCE_INVALID": "开关机记录不足或冲突，原因待核",
    "START_DELAY": "启动延迟至少15分钟", "MODEL_DIFFERENT": "本轮模型或推理强度与目标不同",
    "TURN_ABORTED": "本次派发的首轮执行已中止，结束情况待核",
    "MODEL_CHANGED": "本轮记录了多种模型或推理强度", "CONFIG_UNCONFIRMED_OR_CHANGED": "配置待核或有变更",
    "MODEL_UNKNOWN": "实际模型或推理强度待核", "SCHEDULER_UNAVAILABLE": "调度记录无法读取",
    "DISPATCH_THREAD_UNCONFIRMED": "当前会话未匹配本基金的派发记录", "START_UNKNOWN": "实际启动时刻待核",
    "HISTORY_UNAVAILABLE": "到期记录待读回", "NOT_BOUND": "等待绑定本轮清单", "STATE_MISSING": "未找到本轮运行状态",
    "BATCH_MISMATCH": "原批次身份不符", "SNAPSHOT_MISMATCH": "验收批次不符", "QUALITY_MISMATCH": "专项批次不符",
    "POSSIBLE_MISSED": "跨日仍无派发记录，疑似漏跑", "LATE_NO_DISPATCH": "计划时间已过15分钟，未见派发",
    "ARMED_WITHOUT_DISPATCH": "已开启但未见派发", "MULTIPLE_DISPATCHES": "同日多次派发", "UNKNOWN": "待核",
    "ARM_UNCONFIRMED": "已派发，仍未见当天开启回执", "DISPATCH_FAILED": "调度器记录了失败或取消",
    "TRACE_LIMIT": "执行轮次过多，仅核前三条",
}
STOPS = {
    "BLOCKED_RECEIPT": "本轮回执缺失、过期或版本不符，未通过",
    "WAITING_IN_FLIGHT": "原工作仍待交回或锁释放，未通过",
    "BLOCKED_SLOW_CHECK": "核对超过回写预留时间，未通过",
    "PAUSED_NO_PROGRESS": "同一缺口没有新进展，已暂停，未通过",
    "PAUSED_WAITING": "等待新的可用资料，已暂停，未通过",
    "PAUSED_TOKEN_LIMIT": "已达普通日用量线，停止新增工作，未通过",
    "PAUSED_TOKEN_RESERVE": "预留收尾用量，已提前停止新增工作，未通过",
    "PAUSED_METER": "用量或归属无法核实，已暂停，未通过",
    "PENDING_STOP": "等待真实结束回执", "ACCEPTED": "已通过", "SKIPPED_NO_POSITIVE_POSITION": "没有正份额，已跳过",
    "BLOCKED_INCOMPLETE": "未通过，原队列继续办理", "PAUSED_TIME_LIMIT": "达到时限，未通过",
    "PAUSED_WINDOW_EXPIRED": "原预测窗口已结束，未通过", "PAUSED_DATE_CHANGED": "已跨日，未通过",
    "BLOCKED_IDENTITY_CHANGED": "批次不符，未通过", "BLOCKED_NOT_STARTED": "尚未初始化，未通过",
    "UNCONFIRMED": "未能确认真实结束回执",
}


def _time(value):
    stamp = datetime.fromisoformat(value) if value else None
    return stamp.astimezone(ZONE).strftime("%m-%d %H:%M:%S") if stamp and stamp.tzinfo else "待核"


def _verdict(value):
    return {True: "通过", False: "未通过", None: "待核"}[value]


def _notice(value):
    prefix, _, key = value.rpartition("/")
    return (prefix + " " if prefix else "") + NOTES.get(key, key)


def _history(h, code):
    if h.get("status") not in {"OBSERVED", "NO_VERIFIED_SAMPLES"}:
        return ["历史记录尚未核实。"]
    lines = [h["note"], "", "| 周期 | 到期窗口 | 同向 | 反向 | 持平 | 不重叠窗口 | 样本判断 |",
             "|---|---:|---:|---:|---:|---:|---|"]
    factors = []
    for key, title in PERIODS.items():
        row = h["horizons"][key]
        tag = "无可核样本" if not row["sample_count"] else "样本少" if row["small_sample"] else "仅供观察"
        lines.append(f"| {title} | {row['sample_count']} | {row['matches']} | {row['opposite']} | "
                     f"{row['flat']} | {row['nonoverlapping']} | {tag} |")
        for factor in row["factors"]:
            name = factor["name"]
            label = DRIVERS.get(name) or "引用" + TOPICS[code].get(name, (name,))[0]
            role = {"PRIMARY": "主因", "COUNTER": "反证", "OTHER": "其他"}[factor["role"]]
            trend = "涨" if factor["direction"] == "UP" else "跌"
            tag = "样本少" if factor["small_sample"] else "仅供观察"
            factors.append(f"| {title} | {label} | {role} | {trend} | {factor['matches']}/{factor['sample_count']} | "
                           f"{factor['same_direction_baseline_pct']}% | {factor['nonoverlapping']} | {tag} |")
    if factors:
        lines.extend(["", "| 周期 | 依据 | 作用 | 支持 | 同向次数/样本 | 同方向基线 | 不重叠窗口 | 样本判断 |",
                      "|---|---|---|---|---:|---:|---:|---|", *factors])
    if h.get("excluded"):
        lines.extend(["", "未纳入的记录按原因单列在同目录的运行回执中。"])
    return lines


def guard_line(info):
    amount = info.get("total_tokens")
    count = f"{amount:,}" if type(amount) is int else "未知"
    if info.get("meter") == "PARTIAL":
        count += "（仅已确认部分）"
    estimate = ""
    if type(info.get("reserve_tokens")) is int and type(info.get("remaining_tokens")) is int:
        estimate = (f"剩余 {info['remaining_tokens']:,}，按近期用量估算再做一次并收尾需 "
                    f"{info['reserve_tokens']:,} Token。")
    return (f"**本轮用量**　{count} Token，含缓存和可归属子会话，普通日停止新增工作线 "
            f"{info['limit_tokens']:,}。{estimate}核至 {_time(info.get('checked_at'))}。")


def markdown(r):
    audit = r["dispatch_audit"]
    cur = audit["current"] or {}
    config = audit["config_now"].get(r["fund_code"]) or {}
    model = " → ".join(f"{m['model']} / {m['effort'] or '待核'}" for m in cur.get("models", []))
    seconds = r["elapsed_seconds"]
    status = STOPS.get(r["stop_status"], "未通过 " + r["stop_status"])
    lines = [f"# {r['day']}　{r['fund_code']} 执行质量报告" + ("（独立重跑）" if r["independent_rerun"] else ""),
             "", f"**结束钩子　{status}**　北京时间 {_time(r['checked_at'])}", ""]
    if r.get("guard"):
        lines.insert(3, guard_line(r["guard"]))
    if r.get("resource_report"):
        lines.extend([f"[三只基金用量与磁盘采样]({r['resource_report']})", ""])
    if r.get("progress_check"):
        progress = r["progress_check"]
        label = "仅观察" if progress.get("mode") == "observe" else "执行"
        lines.extend([f"续办核对（{label}）　{progress.get('reason', '待核')}", ""])
    if r["warnings"]:
        notes = ["本轮结束时清单尚未绑定，未通过验收" if x == "NOT_BOUND" and r["stop_status"].startswith("PAUSED_")
                 else _notice(x) for x in r["warnings"]]
        lines.extend(["需留意　" + "。".join(notes) + "。", ""])
    lines.extend(["| 运行检查 | 本轮记录 |", "|---|---|",
                  f"| 原计划及信息截点 | {_time(r['planned_at'])} |",
                  f"| 应用派发 | {_time(cur.get('dispatched_at'))} |",
                  f"| 实际开始执行 | {_time(cur.get('task_started_at'))} |",
                  f"| 首次开启计时 | {_time(r['armed_at'])} |",
                  f"| 开启至本次检查 | {seconds // 60} 分 {seconds % 60} 秒 |",
                  f"| 截止时刻 | {_time(r.get('deadline_at'))} |",
                  f"| 当前配置 | {config.get('model') or '待核'} / {config.get('effort') or '待核'} |",
                  f"| 本轮执行记录（核至 {_time(audit['checked_at'])}） | {model or '待核'} |",
                  f"| 初始化等公共锁用时（秒） | {r.get('lock_wait_seconds', '待核')} |",
                  f"| 共用目录缓存命中（含短期失败记录） | {r.get('shared_cache_hits', '待核')} |"])
    if r.get("no_position"):
        return "\n".join(lines + ["", "本轮没有本基金的正份额，无需评分、预测或生成建议。", ""])
    ledger, rating, prices = (r.get(k) or {} for k in ("ledger", "rating", "prices"))
    lines.extend(["", "## 资料和业务验收", ""])
    if "counts" in ledger:
        c = Counter(ledger["counts"])
        lines.extend([f"清单共 {ledger['total']} 项，其中先查变动的候选有 {ledger['check_changes']} 项。"
                      + ("清单已核验。" if ledger["status"] == "CHECKED" else "以下为暂存状态，尚未通过清单核验。"),
                      "", "| 新核实 | 核实复用 | 未公布 | 受限 | 暂时失败 | 地址变更 | 口径不符 | 待复核 | 未执行 |",
                      "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
                      f"| {c['NEW_VERIFIED']} | {c['REUSED_VERIFIED']} | {c['NOT_PUBLISHED']} | "
                      f"{c['ACCESS_REQUIRED']} | {c['TEMPORARY_FAILURE']} | {c['ADDRESS_CHANGED']} | "
                      f"{c['MISMATCH']} | {c['REVIEW_REQUIRED']} | {c['NOT_ATTEMPTED']} |", ""])
        gaps = ledger["critical_pending"]
        if ledger["status"] == "CHECKED":
            lines.append(f"重点资料尚待核实 {len(gaps)} 项。" + "、".join(gaps))
        else:
            lines.append(f"已知重点缺口至少 {len(gaps)} 项，重仓范围及原件仍待核实。" + "、".join(gaps))
        if ledger["unchanged"] is not None:
            lines.append(f"本轮查过变动且沿用同版原件 {ledger['unchanged']} 项，已含在上表内。")
    else:
        lines.append("未读到完整的同批清单，无法统计。")
    if rating:
        lines.extend(["", f"评分截至 {rating['as_of']}，{rating['kind']}。当期实测 {rating['measured_pct']}%，"
                      f"沿用 {rating['carried_pct']}%，默认 {rating['default_pct']}%，区间 {rating['interval_pct']}%，"
                      f"缺失 {rating['missing_pct']}%。"])
    else:
        lines.extend(["", "评分覆盖尚未核实。"])
    coverage = []
    if prices.get("total"):
        coverage.append(f"{prices['checked']}/{prices['total']} 家")
    for key, title in (("disclosed_pct", "已披露"), ("priced_pct", "有报价"), ("contribution_pct", "可算贡献")):
        if prices.get(key) is not None:
            coverage.append(f"{title} {prices[key]}%")
    lines.extend(["", "持仓行情覆盖　" + (prices["basis"] + "，" + "，".join(coverage) if coverage else "待核")])
    refresh = r.get("refresh") or {}
    dividend = {"CURRENT": "本轮核验", "EARLIER": "仅见较早记录"}.get(refresh.get("dividend_check"), "待核")
    sync = {"SUCCEEDED": "成功", "FAILED": "失败", "RUNNING": "进行中"}.get(refresh.get("status"), "待核")
    if refresh.get("report_status") == "NAV_AVAILABLE_DIVIDEND_PENDING":
        action = "沿用库内" if refresh["nav_reused"] else "已读回"
        sync = f"部分完成。{action} {refresh['nav_date_count']} 个净值日的记录，未发现缺日或冲突"
        dividend = "待核。分红接口返回空表，无法据此认定没有分红"
        if review := refresh.get("eid_review"):
            dividend = "待核。证监会平台已查主码和 C 类，未命中分红公告，无法据此认定全期没有分红"
            if review.get("reports_through"):
                dividend += "。定期报告明确未分配的期间截至 " + review["reports_through"]
    lines.extend(["", f"同步回执　{sync}。库内最新净值日期 {refresh.get('latest_nav_date') or '待核'}。"
                  "最新一期是否应当公布仍按估值日历核实。",
                  "", f"分红　{dividend}。最近核验时刻 {_time(refresh.get('dividends_verified_at'))}。"])
    saved = r.get("saved_period_count")
    verified = r.get("verified_periods")
    advice = "已读回" if r.get("advice_readback") else "已保存，待验收" if r.get("advice_saved") else "待核"
    separate = r.get("forecast_readback") or {}
    if separate.get("advice_body") and r.get("advice_saved") and not r.get("advice_readback"):
        advice = "正文已读回，账户待核，建议未通过验收" if separate.get("position_pending") else "正文已读回，待验收"
    lines.extend(["", f"预测已保存 {saved if saved is not None else '待核'}/4，"
                  f"同批正式读回 {len(verified) if verified is not None else '待核'}/4。买卖建议{advice}。",
                  "", f"专项验收{_verdict(r.get('special_checks'))}。整轮业务读回{_verdict(r.get('live_verified'))}。"])
    if r.get("issues") or r.get("analysis_gaps"):
        lines.append("待查项目　" + "、".join(r.get("issues", []) + r.get("analysis_gaps", [])))
    lines.extend(["", "## 历史到期对照", "", *_history(r.get("factor_history") or {}, r["fund_code"]), ""])
    return "\n".join(lines)
