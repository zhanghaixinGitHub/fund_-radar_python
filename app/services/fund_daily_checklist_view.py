"""展示开工用的固定清单，以及文末供本轮续办查阅的记录。"""

from os.path import relpath
from pathlib import Path
from urllib.parse import quote

from app.services.fund_daily_checklist_dates import ANNOUNCED_PLAN, MARKET_AT_CUTOFF, SOURCE_MARKET_AT_CUTOFF

PENDING_LABELS = {
    "ADDRESS_CHANGED": "来源地址已变更",
    "NOT_PUBLISHED": "等待公布",
    "TEMPORARY_FAILURE": "本次未取到",
    "ACCESS_REQUIRED": "待取得原件或授权数据",
    "MISMATCH": "数据口径不符",
    "REVIEW_REQUIRED": "已有部分依据，待复核",
    "NOT_ATTEMPTED": "本轮尚未查到此项",
}
ATTEMPTED_PENDING = PENDING_LABELS.keys() - {"NOT_ATTEMPTED"}
RESULT_FIELDS = {
    "rating_return", "rating_risk", "rating_execution", "rating_stability",
    "rating_management", "rating_holdings", "rating_liquidity", "rating_cost",
    "prediction_t1", "prediction_t5_v1", "prediction_t20_v1", "prediction_m6_v1",
    "advice_rating", "advice_predictions",
}
VERIFIED_LABELS = {"NEW_VERIFIED": "本轮补齐", "REUSED_VERIFIED": "核实后复用"}


def _text(value):
    return " ".join(str(value or "").split()).rstrip("。")


def _link(folder, path, label):
    path = Path(path)
    if not path.is_absolute():
        return f"`{path}`"
    return f"[{label}]({quote(Path(relpath(path, folder)).as_posix(), safe='/:')})"


def operation_item(lines, number, label, source, requirement, *, folder, key, tasks, receipt, timing, frequency=None):
    anchor = f"material-{number}"
    lines.append(f'- **{label}** <a id="{anchor}"></a>')
    lines.append(f"  - **本轮状态**　{_operation_status(folder, key, tasks, receipt)}")
    if frequency:
        lines.append(f"  - **复查频率**　{frequency}。")
    if timing:
        lines.append(f"  - **本轮取数时间**　{_timing_text(timing)}")
    lines.append(f"  - **查询来源**　{_text(source) or '待核实'}。")
    if requirement and requirement.get("verification"):
        lines.append(f"  - **要查的时段**　{_text(requirement['data_window'])}。")
        lines.append(f"  - **怎样算查清**　{_text(requirement['verification'])}。")
    lines.append("")
    return anchor


def _timing_text(details):
    timing = details["timing"]
    required = details.get("required_date")
    cutoff = details["information_cutoff"]
    if timing == ANNOUNCED_PLAN:
        return f"公告须在 {cutoff} 前公开，另记计划发生日期"
    if timing == SOURCE_MARKET_AT_CUTOFF:
        return f"按对应市场查最后一个已收盘且已公开的交易日 · 信息截点 {cutoff}"
    if timing == MARKET_AT_CUTOFF:
        if required is None:
            return f"截点 {cutoff} · 待核最近适用市场日"
        if start := details.get("observation_start"):
            return f"观察区间 {start} 至 {required} · 信息截点 {cutoff}"
        return f"最近市场日 {required} · 信息截点 {cutoff}"
    return f"已发生并公开的信息截至 {cutoff}，实际观察日按原件记录"


def _operation_status(folder, key, tasks, receipt):
    if tasks:
        statuses = {(task.get("source_review") or task).get("status") for task in tasks}
        statuses &= ATTEMPTED_PENDING
        if not statuses:
            return "□ 待核对"
        reasons = "、".join(PENDING_LABELS[status] for status in sorted(statuses))
        return f"🟠 **待补齐** · {reasons}"

    receipt = receipt or {}
    source = receipt.get("evidence_ref")
    verification = VERIFIED_LABELS.get(receipt.get("status"))
    if not source or not verification:
        return "□ 待核对"
    evidence = _link(folder, source, "核对依据")
    if key in RESULT_FIELDS:
        return f"✅ **结果已核对** · {evidence}"
    if key == "outcome_nav":
        return f"✅ **已核实** · 净值适用日期见{evidence}"
    return f"✅ **已核实** · {verification} · {evidence}"


def round_appendix(folder, directory, code, day, window, index):
    if directory is None and not index:
        return []
    lines = [
        "", "## 本轮续办记录", "",
        f"记录日期 {day} · 基准净值日 {window['base_nav_date']} · 首个目标净值日 {window['target_nav_date']}", "",
    ]
    if index:
        count = sum(len(rows) for rows in index.values())
        review = len(index.get("预测结果核验", []))
        breakdown = f"其中 {review} 条是正式结果核验。" if review else ""
        lines.extend([f"**本轮还有 {count} 条待核。** {breakdown}点条目可回到上方查阅取数来源和验收条件。", ""])
    if directory:
        paths = (
            (directory / "supplement-funds" / f"{code}.json", "本轮逐项补件回执"),
            (directory / "fund-business" / code / "business-status.json", "正式评分、预测及建议回执"),
        )
        links = [_link(folder, path, label) for path, label in paths if path.is_file()]
        if links:
            lines.extend([" · ".join(links), ""])
    for section, rows in index.items():
        lines.extend([f"### {section}（{len(rows)} 条）", ""])
        for label, anchor, tasks, timing in rows:
            lines.append(f"- **□ 待核实**　[{label}](#{anchor})")
            for task in tasks:
                record = {**task, **(task.get("source_review") or {})}
                status = PENDING_LABELS.get(record.get("status"), "待取证")
                if timing:
                    status += " · " + _timing_text(timing)
                elif required := record.get("required_date"):
                    status += f" · 所需日期 {required}"
                lines.append(f"  - **状态**　{status}")
                if summary := _text(record.get("summary")):
                    lines.append(f"  - **已查到**　{summary}。")
                if next_source := _text(record.get("next_source")):
                    lines.append(f"  - **下一步**　{next_source}。")
                if retry := record.get("retry_at"):
                    lines.append(f"  - **预计复查**　{retry}")
                context = [_text(record[key]) for key in ("attempted_at", "attempted_source") if record.get(key)]
                if evidence := record.get("evidence_ref"):
                    context.append(_link(folder, evidence, "查看证据"))
                if context:
                    lines.append("  - " + " · ".join(context))
        lines.append("")
    return lines
