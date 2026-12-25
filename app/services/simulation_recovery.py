"""本机模拟账户巡检。交易始终由原 Java 定投和结算服务执行。"""

import json
import os
import subprocess
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from app.integrations import tushare_access
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import PROJECT, now
from app.services.simulation_recovery_ledger import _owner, read_ledger

ROOT = PROJECT / ".local-runs/simulation-recovery"
# 北京时间，覆盖午夜披露、早间境外份额、境内晚间首发及晚到净值。
SLOTS = (0, 7, 19, 22)
RETRIES = (timedelta(minutes=30), timedelta(minutes=90))
LIMIT_SECONDS = 480


class StorageStop(Exception):
    pass


class BudgetReached(Exception):
    pass


class Busy(Exception):
    pass


class ScopeChanged(Exception):
    pass


def _write(path: Path, body: str):
    """同目录原子替换，固定大小的当前状态。磁盘错误向上抛，不在故障盘上继续记录。"""
    temp = path.with_suffix(path.suffix + ".new")
    with temp.open("wb") as f:
        f.write(body.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


def _save(path, value):
    _write(path, json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def _read(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


@contextmanager
def _lock(root):
    import msvcrt

    root.mkdir(exist_ok=True, parents=True)
    with (root / "cycle.lock").open("a+b") as f:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            raise Busy from None
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def check_storage(root=ROOT):
    from app.services.prediction_trial_v2 import storage_check

    try:
        at = now()
        saved = _read(root / "storage.json")
        since = datetime.fromisoformat(saved["since"]) if saved else at - timedelta(days=1)
        if since > at:
            raise ValueError("CLOCK_REGRESSION")
        storage_check(since.isoformat())
        return at
    except Exception:
        raise StorageStop from None


def _slot(at):
    at = at.astimezone(ZONE)
    return at.replace(hour=max(h for h in SLOTS if h <= at.hour), minute=0, second=0, microsecond=0).isoformat()


def _due(item, at, required):
    if not item:
        return True
    previous = datetime.fromisoformat(item["at"])
    age = at - previous
    if age < timedelta(minutes=15):
        return False
    if item["slot"] != _slot(at):
        return True
    if set(required) - set(item["required"]):
        return True
    result = item["result"]
    if result.get("more_pending") and result.get("written_dates"):
        return True
    if result["status"] in {"BUSY", "WORKING"}:
        return True
    # 停用的付费接口不会在本档重试。官网尚未公布净值时仍保留原限次补取。
    if result["dividend_status"] == "PAID_API_DISABLED" and result["nav_status"] in {"SUCCEEDED", "PAID_API_DISABLED"}:
        return False
    # 空事件表没有变成新证据之前，不在每次巡检时重抓。
    if result["nav_status"] == "SUCCEEDED" and result["dividend_status"] in {"VERIFIED", "EMPTY_UNRESOLVED"}:
        return False
    attempts = item["attempts"]
    return attempts <= len(RETRIES) and age >= RETRIES[attempts - 1]


def _required(ledger, at):
    required = defaultdict(set)
    for order in ledger["pending_orders"]:
        # 当天未收盘的交易不应触发额外行情请求。
        day = order["trade_date"]
        if day < at.date().isoformat() or (day == at.date().isoformat() and at.hour >= 19):
            required[order["fund_code"]].add(day)
    return required


def _guard(owner_hash, start, root):
    next_check = time.monotonic() + 45
    logon = os.environ.get("FUND_RECOVERY_LOGON")
    stop = root.parent / "workspace-runtime/recovery-manual-stop.txt"

    def budget():
        nonlocal next_check
        if logon and stop.exists():
            stamp = int(stop.read_text(encoding="utf-8-sig").strip())
            if abs(int(logon) - stamp) <= 10:
                raise Busy
        if time.monotonic() - start >= LIMIT_SECONDS:
            raise BudgetReached
        if time.monotonic() >= next_check:
            check_storage(root)
            next_check = time.monotonic() + 45
        if digest(_owner()) != owner_hash:
            raise ScopeChanged

    return budget


def _refresh(state, ledger, root, budget, sync, *, eid_interval=None):
    book = state["funds"]
    at = now()
    needed = _required(ledger, at)
    # 优先处理从未尝试及最久未查的份额，防止慢来源长期占用整轮。
    queue = sorted(ledger["codes"], key=lambda c: (book.get(c, {}).get("at", ""), c))
    selected = [code for code in queue if _due(book.get(code), at, needed[code])]
    completed, requests, written = [], 0, 0
    run = dict(attempted=completed)
    for code in selected:
        budget()
        old = book.get(code, {})
        previous = old.get("result", {})
        missing = set(old.get("gaps", [])) | needed[code]
        started = now()
        slot = _slot(started)
        attempts = old["attempts"] + 1 if old.get("slot") == slot else 1
        working = {"status": "WORKING", "nav_status": "UNKNOWN", "dividend_status": "UNKNOWN"}
        item = dict(at=started.isoformat(), slot=slot, required=sorted(needed[code]), gaps=sorted(missing),
                    attempts=attempts, result=working)
        book[code] = item
        _save(root / "state.json", state)
        try:
            result = sync(code, started, budget=budget, required_dates=sorted(missing))
        except (StorageStop, OSError, ScopeChanged, BudgetReached, Busy):
            raise
        except Exception as error:
            # 仅存异常类型，不记录供应商响应、数据库连接串或账本参数。
            result = dict(fund_code=code, status="FAILED", nav_status="FAILED", dividend_status="UNKNOWN",
                          message=type(error).__name__, network_requests=None)
        if result["status"] in {"FAILED", "BUSY"} and not result.get("read_back_at"):
            result["last_known_nav"] = previous.get("latest_nav_date") or previous.get("last_known_nav")
        item["result"] = result
        item["gaps"] = sorted((missing - set(result.get("read_back_dates", [])))
                              | set(result.get("nav_missing", [])) | set(result.get("nav_conflicts", [])))
        requests = None if requests is None or result.get("network_requests") is None else (
            requests + result["network_requests"]
        )
        completed.append(code)
        written += len(result.get("written_dates", []))
        if code == "008888" and eid_interval:
            # 当只基金返回即检查。避免后续基金耗尽预算导致本次更正/冲突未撤证。
            run["network_requests"] = requests
            eid_interval(state, ledger, run, budget)
            requests = run["network_requests"]
        _save(root / "state.json", state)
    return dict(run, network_requests=requests, written_dates_count=written)


def _alerts(ledger, state, at):
    alerts = list(ledger["alerts"])
    due = [p for p in ledger["plans"] if p["state"] == "DUE"]
    # 给刚登录或刚到 10 点的原定投服务留一次完整的检查机会。
    old = state.get("due_since", {})
    current = {}
    for plan in due:
        key = digest(plan)
        since = current[key] = old.get(key, at.isoformat())
        if at - datetime.fromisoformat(since) >= timedelta(minutes=3):
            alerts.append(dict(kind="DUE", fund_code=plan["fund_code"], date=plan["execution_date"], count=1,
                               scheduled_date=plan["scheduled_date"]))
    state["due_since"] = current
    return alerts


def _notify(total):
    """在当前 Windows 登录会话请求一次本地提示，不发送给任何外部联系人。"""
    script = r"""
    $ErrorActionPreference='Stop'
    Add-Type -AssemblyName System.Windows.Forms
    $icon=New-Object System.Windows.Forms.NotifyIcon
    try {
        $icon.Icon=[Drawing.SystemIcons]::Information
        $icon.Visible=$true
        $body='定投有 '+$env:FUND_NOTICE_COUNT+' 期待核，请查看账户巡检摘要。未执行历史补买。'
        $icon.ShowBalloonTip(8000,'基金雷达 · 模拟账户',$body,'Info')
        Start-Sleep -Seconds 9
    } finally { $icon.Dispose() }
    """
    try:
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        proc = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-STA", "-WindowStyle", "Hidden",
                               "-Command", script], capture_output=True, timeout=25,
                              env={**os.environ, "FUND_NOTICE_COUNT": str(int(total))},
                              creationflags=subprocess.CREATE_NO_WINDOW)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _remind(alerts, state, at, notify):
    # 同一期从逾期到 Java 登记 MISSED 只提示一次。旧记录首轮汇总，之后仅提示变化。
    groups = Counter()
    for item in alerts:
        kind = "MISSED" if item["kind"] == "EXPIRED" else item["kind"]
        groups[digest([kind, item["fund_code"], item["date"], item["scheduled_date"]])] += item["count"]
    sent = state.get("sent", {})
    extra = sum(max(0, n - sent.get(k, 0)) for k, n in groups.items())
    if not extra:
        state["sent"] = dict(groups)
        return {"status": "NO_NEW_ALERTS", "new_count": 0}
    if state.get("notice_retry") and at < datetime.fromisoformat(state["notice_retry"]):
        return {"status": "LOCAL_REPORT_ONLY", "new_count": extra}
    if notify(extra):
        state["sent"] = dict(groups)
        state.pop("notice_retry", None)
        return {"status": "WINDOWS_REQUESTED", "new_count": extra}
    state["notice_retry"] = (at + timedelta(hours=1)).isoformat()
    return {"status": "LOCAL_REPORT_ONLY", "new_count": extra}


def _report(ledger, state, run, alerts, notification):
    results = {code: row["result"] for code, row in state["funds"].items() if code in ledger["codes"]}
    counts = ledger["counts"]
    pending = Counter()
    intervals = {code: state["funds"][code]["interval"] for code in results
                 if state["funds"][code].get("interval", {}).get("status") == "VERIFIED"
                 and state["funds"][code]["interval"].get("end")
                 and state["funds"][code]["interval"]["end"] == (
                     results[code].get("latest_nav_date") or max(results[code].get("read_back_dates", []), default=None)
                 )}
    if intervals.get("008888", {}).get("basis") == "CSRC_EID_008888_INTERVAL_V1":
        from app.services.simulation_dividend_eid import current_pointer

        if not current_pointer(intervals["008888"]):
            del intervals["008888"]
    waiting = Counter()
    for order in ledger["pending_orders"]:
        pending[order["fund_code"]] += order["count"]
        code, day = order["fund_code"], order["trade_date"]
        r = results.get(code, {})
        if day not in r.get("read_back_dates", []):
            reason = "current_day_nav" if day == ledger["as_of"][:10] else "earlier_nav"
        elif code not in intervals and r.get("dividend_status") != "VERIFIED":
            reason = "dividend"
        else:
            reason = "settlement_review"
        waiting[reason] += order["count"]
    market = dict(scope=len(ledger["codes"]), checked=len(results),
                  nav_ok=sum(r["nav_status"] == "SUCCEEDED" for r in results.values()),
                  dividend_ok=sum(r["dividend_status"] == "VERIFIED" for r in results.values()),
                  empty_dividend=sum(r["dividend_status"] == "EMPTY_UNRESOLVED" for r in results.values()),
                  dividend_conflicts=sum(r["dividend_status"] == "DIVIDEND_CONFLICT" for r in results.values()),
                  interval_verified=len(intervals))
    summary = dict(as_of=ledger["as_of"], counts=counts, market=market, cycle=run, notification=notification,
                   settlement=ledger.get("settlement_job"), history_start=ledger["history_start"],
                   pending_breakdown=dict(waiting))
    lines = ["# 模拟账户巡检", "", f"北京时间 {ledger['as_of'][:19].replace('T', ' ')}",
             "", f"今日定投已下单 {counts['ordered_today']} 期，跳过 {counts['skipped_today']} 期，"
             f"还在执行窗口内待下单 {counts['due']} 期。当日错过 {counts['missed_today']} 期。",
             f"待确认订单共 {counts['pending']} 笔。已过期但账本尚未登记的计划有 {counts['expired']} 期。",
             f"其中等当日净值 {waiting['current_day_nav']} 笔，早期净值待核 {waiting['earlier_nav']} 笔，"
             f"分红证据待核 {waiting['dividend']} 笔，等结算或需复核 {waiting['settlement_review']} 笔。",
             f"自 {ledger['history_start']} 起执行或登记的已错过期次共 {counts['missed']} 期。"
             "这里只检查和提醒，未调用历史补买。", "",
             f"最近一次逐只检查覆盖 {len(results)}/{market['scope']} 只，净值齐备 {market['nav_ok']} 只，"
             f"分红事件已核 {market['dividend_ok']} 只。空表 {market['empty_dividend']} 只，"
             f"其中模拟账本区间核对通过 {len(intervals)} 只。"
             f"分红冲突 {market['dividend_conflicts']} 只。",
             "区间核对只覆盖表中截至日，不替代管理人公告、研究评分证据或未来分红记录。", ""]
    job = summary["settlement"]
    if job:
        last = job.get("attempted_at") or "暂无"
        status = {"SUCCEEDED": "完成", "RUNNING": "处理中", "FAILED": "失败", "PARTIAL": "部分完成"}
        lines.extend([f"原结算任务最近登记状态为{status.get(job['status'], '待核实')}，记录时间为 {last}。", ""])
    labels = {"MISSED": "已错过", "EXPIRED": "过期未登记", "DUE": "到点未下单",
              "SKIPPED": "已跳过", "REVIEW": "记录异常"}
    by_day = defaultdict(list)
    for a in alerts:
        by_day[a["date"], a["kind"], a.get("reason", "")].append(a)
    lines.extend(["## 需要核对的期次", ""])
    reasons = {"NO_VERIFIABLE_NAV": "当时未识别到可核验的同源净值", "MERGED_SAME_DAY": "同日顺延合并",
               "OTHER": "详见原计划执行记录"}
    for (day, kind, reason), rows in sorted(by_day.items(), reverse=True):
        codes = "、".join(sorted({a["fund_code"] for a in rows}))
        n = sum(a["count"] for a in rows)
        lines.append(f"- {day} {labels[kind]} {n} 期 {codes} {reasons.get(reason, '')}".rstrip())
    if not by_day:
        lines.append("本次没有发现异常期次。")
    lines.extend(["", "## 各基金最近检查结果", "",
                  "| 基金 | 检查时间 | 最新净值日 | 净值 | 分红 | 核对截至日 | 待确认笔数 |",
                  "|---|---|---|---|---|---|---:|"])
    names = dict(SUCCEEDED="齐备", VERIFIED="通过", EMPTY_UNRESOLVED="空表待核", WAITING="来源待查",
                 FAILED="待重试", BUSY="同步中", PARTIAL="有缺项", UNKNOWN="待查", WORKING="核对中",
                 DIVIDEND_CONFLICT="分红冲突", NO_PERMISSION="未获授权", TRANSPORT_FAILED="来源暂不可用",
                 PAID_API_DISABLED="付费接口已停用")
    for code in ledger["codes"]:
        r = results.get(code, {})
        stamp = state["funds"].get(code, {}).get("at", "")[:16].replace("T", " ")
        nav = r.get("nav_status", "UNKNOWN")
        div = r.get("dividend_status", "UNKNOWN")
        verified = r.get("dividends_verified_at")
        checked = str(datetime.fromisoformat(verified).astimezone(ZONE).date()) if verified else ""
        if code in intervals:
            div, checked = "账本区间已核", intervals[code]["end"]
        lines.append(f"| {code} | {stamp or '—'} | {r.get('latest_nav_date') or '—'} | {names.get(nav, nav)} "
                     f"| {names.get(div, div)} | {checked or '—'} | {pending[code]} |")
    return summary, "\n".join(lines) + "\n"


def run_cycle(root=ROOT, *, sync=None, notify=_notify):
    reconcile = None
    if sync is None:
        from app.services.simulation_dividend_coverage import reconcile
        from app.services.simulation_recovery_market import sync_one

        sync = sync_one
    start = time.monotonic()
    check_storage(root)
    with _lock(root):
        ledger = read_ledger(now())
        state = _read(root / "state.json")
        if state.get("owner_hash") != ledger["owner_hash"]:
            state = {"owner_hash": ledger["owner_hash"], "funds": {}}
        budget = _guard(ledger["owner_hash"], start, root)
        try:
            use_original = reconcile and tushare_access.is_free("fund_div") and tushare_access.is_free("fund_nav")
            eid_interval = None
            if reconcile and not use_original and "008888" in ledger["codes"]:
                from app.services.simulation_dividend_eid import after_sync

                eid_interval = after_sync
            run = _refresh(state, ledger, root, budget, sync, eid_interval=eid_interval)
            if use_original:
                report = reconcile(state, ledger, budget=budget)
                run["intervals_checked"] = report["checked"]
                if run["network_requests"] is not None:
                    run["network_requests"] += report["network_requests"]
        except BudgetReached:
            run = {"status": "TIME_LIMIT", "network_requests": None}
        if run.get("attempted") or run.get("status") or run.get("intervals_checked"):
            ledger = read_ledger(now())
            if ledger["owner_hash"] != state["owner_hash"]:
                raise ScopeChanged
        if digest(_owner()) != ledger["owner_hash"]:
            raise ScopeChanged
        at = datetime.fromisoformat(ledger["as_of"])
        alerts = _alerts(ledger, state, at)
        stamp = check_storage(root)
        notice = _remind(alerts, state, at, notify)
        summary, markdown = _report(ledger, state, run, alerts, notice)
        _save(root / "state.json", state)
        _save(root / "latest.json", dict(summary=summary, ledger=ledger, alerts=alerts))
        _write(root / "summary.md", markdown)
        _save(root / "storage.json", {"since": stamp.isoformat()})
        return summary
