"""手动及登录巡检共用的资源采样，不启动基金任务，不调用模型或交易服务。"""

import argparse
import json
import os
from pathlib import Path

from app.commands.fund_daily_prediction import run_lock
from app.services import fund_daily_resource_database as database
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_daily_resource_periods import close_previous, execution, manual_roots, month_to_date, rerun_info
from app.services.fund_daily_resource_phases import phase_usage
from app.services.fund_daily_resource_view import disk_lines, dispatch, infrastructure, mib, token_details
from app.services.fund_daily_storage import difference, sample_window, snapshot
from app.services.fund_daily_usage import READ_LIMIT, ZONE, usage
from app.services.fund_exposure_common import PROJECT, _publish, now, read, save
from app.services.prediction_trial_v2 import storage_check


def _phase_lines(data):
    if not any(info["tokens"] or info["continuation"] for info in data.get("phases", {}).values()):
        return []
    rows = ["", "## 按本轮回执划分用量", "",
            "按同一批次的实际时间划分。只能说明用量发生在哪段时间，不能直接认定整个区间都在等待或补件。"
            "同一分钟跨过多个环节时单列。", "",
            "| 基金 | 发生区间 | Token |", "|---|---|---:|"]
    decisions = []
    for code, info in data["phases"].items():
        for name, n in info["tokens"].items():
            rows.append(f"| {code} | {name} | {n:,} |")
        segment = info["continuation"]
        if segment:
            decisions.append(f"{code}（{segment['mode']}）继续 {segment['CONTINUE']}，"
                             f"等待 {segment['WAIT']}，无进展 {segment['NO_PROGRESS']}。")
        else:
            decisions.append(f"{code} 未取得连续判断记录。")
    return rows + ["", "以下只统计同一批次内可核实的连续记录。观察模式的建议不计为实际阻止次数。", "", *decisions]


def _period_lines(data):
    lines = []
    prev = data.get("previous_day") or {}
    if prev:
        gap = data["overnight"]
        late = prev["late_tokens"]
        tail = f"{late:,} Token" if late is not None else "待核"
        lines.extend(["", "## 上次跨日区间", "",
                      f"{prev['day']} 末次采样后的定时用量补记为 {tail}，与今天的统计分开。",
                      f"从 {gap['from']} 到 {gap['to']}，整盘净变化 {mib(gap['drive_net'])}，"
                      f"今天三个目录和共用运行目录的净变化 {mib(gap['sample_net'])}。"
                      "目录口径不一致或未核实次日起点时不估算项目增量。"])
    month = data.get("month")
    if month:
        observed = f"{month['scheduled_observed']:,} Token" if month["days_with_usage"] else "缺测"
        lines.extend(["", "## 本月至今", "",
                      f"有采样记录 {month['days_recorded']} 天，其中有可核用量 {month['days_with_usage']} 天。"
                      f"累计观察到定时用量 {observed}，"
                      f"超过普通日观察值的日期共 {len(month['over_reference'])} 天。",
                      f"缺日报 {len(month['days_without_report'])} 天，"
                      f"尚未核清整日用量 {len(month['unconfirmed_days'])} 天。"
                      f"有 {len(month['paused_days'])} 天三条任务均暂停。暂停或未采样日不当作节省量。",
                      f"月内首末采样间整盘净变化 {mib(month['drive_net'])}，不代表基金项目的月度增长。"])
    return lines


def markdown(data):
    u = data["usage"]
    summary = u["scheduled"]
    lines = [f"# {u['day']} 基金资源记录", "", f"北京时间 {data['checked_at']}。"
             "当前为区间采样，不能据此判定全天达标。", "", *dispatch(data), "",
             f"本次新增读取用量日志 {u['bytes_read']:,} 字节，上日尾段 {data['prior_bytes_read']:,} 字节。", "",
             "## 定时主会话和已关联子会话", "",
             "| 基金 | 有效记录 | 非缓存输入 | 缓存输入 | 输出 | 总 Token |",
             "|---|---:|---:|---:|---:|---:|"]
    for label, item in [*u["funds"].items(), ("可核合计", summary)]:
        if not item["events"]:
            lines.append(f"| {label} | 无有效记录 | — | — | — | — |")
            continue
        numbers = " | ".join(f"{item[k]:,}" for k in (
            "events", "uncached_input", "cached_input_tokens", "output_tokens", "total_tokens"
        ))
        lines.append(f"| {label} | {numbers} |")
    lines.extend(["", *token_details(u)])
    lines.extend(_phase_lines(data))
    lines.extend(disk_lines(data))
    lines.extend(infrastructure(data))
    lines.extend(_period_lines(data))
    if data["issues"]:
        lines.extend(["", "## 缺测与复查", ""])
        for issue in data["issues"]:
            if issue.endswith("/NO_MEASURED_USAGE"):
                lines.append(f"- {issue.split('/')[0]} 有关联会话，当日未发现可核的用量记录。"
                             "保留缺测，不能据此认定任务漏跑或用量为零。")
            else:
                lines.append(f"- {issue}")
    return "\n".join(lines) + "\n"


def collect(project, gate, home, at, *, include_other=False, database_probe=None):
    # 不在 Stop 回调内做文件清点或读取其他会话。
    if at.tzinfo is None:
        raise ValueError("RESOURCE_TIMEZONE_REQUIRED")
    at = at.astimezone(ZONE)
    day = at.date()
    path = gate / "reports" / str(day) / "resource-usage.json"
    with run_lock(gate / "resource-usage.lock"):
        if path.is_file() and path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("RESOURCE_DAILY_REPORT_TOO_LARGE")
        prior = read(path) if path.is_file() else {}
        if prior and (prior.get("version") not in {1, 2, 3} or prior["usage"]["day"] != str(day)
                      or prior["checked_at"] >= at.isoformat()):
            raise ValueError("RESOURCE_REPORT_IDENTITY_OR_TIME")
        previous = prior.get("usage", {})
        # 扩大读取范围只对当次显式选择生效。下次默认只处理基金会话。
        manual = manual_roots(previous.get("threads", {}))
        current, starts, reruns, rerun_issues = rerun_info(gate, day)
        manual.update(current)
        traces = {}
        closed, carry, cost = close_previous(gate, home, day, prior)
        remaining = READ_LIMIT - cost
        cursors = previous.get("threads", {})
        # 旧版没有分钟计数。仅当本次读取上限足够且结果可对账时补建一次。
        upgrade = prior.get("version") == 1 and sum(t["offset"] for t in cursors.values()) < remaining
        u = usage(home, day, {} if upgrade else cursors, manual=manual, include_other=include_other,
                  carry=carry, budget=remaining, manual_since=starts, trace_paths=traces)
        if upgrade and (u["issues"] or u["scheduled"]["total_tokens"] < previous["scheduled"]["total_tokens"]):
            raise ValueError("RESOURCE_REINDEX_INCOMPLETE")
        required = {tid for tid, row in previous.get("threads", {}).items()
                    if include_other or row["role"] != "other"}
        if required - u["threads"].keys():
            raise ValueError("RESOURCE_PREVIOUS_TRACE_MISSING")
        sessions = {tid: path for tid, path in traces.items() if u["threads"][tid]["role"] not in ("unknown", "other")}
        status = execution(gate, home, at, u)
        disk = snapshot(project, at, prior=prior.get("latest"), sessions=sessions, reruns=reruns)
        if rerun_issues:
            disk["issues"].extend(rerun_issues)
            disk["allocated"] = None
            disk["core_allocated"] = None
            disk.pop("next_scope", None)
        u["observed"] = u["scheduled"] if u["scheduled"]["events"] else None
        paused = status and all(r["dispatch"] == "PAUSED" for r in status.values())
        if paused and u["observed"] is None and all(v.endswith("/NO_MEASURED_USAGE") for v in u["issues"]):
            u["status"] = "PAUSED"
        elif u["issues"]:
            u["status"] = "PARTIAL"
        else:
            u["status"] = "OBSERVED" if u["observed"] else "MISSING"
        first, delta, window = sample_window(prior, disk)
        issues = set(u["issues"] + disk["issues"] + ["PRIOR/" + v for v in closed.get("issues", [])])
        if window:
            issues.add("EARLY_DISK_SAMPLE_INCOMPARABLE")
        if prior.get("first") and (not window or window["comparable_first"]["at"] != disk["at"]):
            issues.update(delta["issues"])
        record = {"version": 3, "checked_at": at.isoformat(), "usage": u, "execution": status,
                  "first": first, "latest": disk, "delta": delta, **window,
                  "previous_day": closed, "prior_bytes_read": cost, "phases": phase_usage(gate, u),
                  "overnight": difference(closed.get("latest"), first),
                  "sample_count": prior.get("sample_count", 0) + 1}
        if database_probe:
            sample = database_probe()
            start = prior.get("infrastructure", {}).get("first")
            change = database.difference(start, sample)
            record["infrastructure"] = {"first": start or sample, "latest": sample, "delta": change}
            issues.update("DATABASE/" + reason for reason in (change if start else sample)["errors"])
        record["issues"] = sorted(issues)
        record["month"] = month_to_date(gate, record)
        # 同日只替换统计和游标，不按采样次数再存整份报告。
        body = markdown(record).encode("utf-8")
        if database_probe and project == PROJECT and now().date() != day:
            raise ValueError("RESOURCE_SAMPLE_CROSSED_MIDNIGHT")
        if len(json.dumps(record, ensure_ascii=False).encode("utf-8")) > 4 * 1024 * 1024 - 256:
            raise ValueError("RESOURCE_DAILY_REPORT_TOO_LARGE")
        save(path, record, replace=True, share_materials=False)
        _publish(path.with_suffix(".md"), body, replace=True)
        if read(path) != record or path.with_suffix(".md").read_bytes() != body:
            raise ValueError("RESOURCE_READBACK_MISMATCH")
        return path, record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-other", action="store_true", help="额外核算同日其他 Codex 会话，单独列示")
    args = parser.parse_args()
    at = now()
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path, report = collect(PROJECT, GATE_ROOT, home, at, include_other=args.include_other,
                           database_probe=database.sample)
    print(json.dumps({"report": str(path.with_suffix(".md")), "samples": report["sample_count"],
                      "read_bytes": report["usage"]["bytes_read"] + report["prior_bytes_read"],
                      "scheduled": report["usage"]["observed"], "status": report["usage"]["status"],
                      "delta": report["delta"], "issues": report["issues"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
