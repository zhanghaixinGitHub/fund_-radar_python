"""008888 正式试跑前只读复核。无取件、开启、补跑、切换服务或签发权限。"""

import argparse
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from hashlib import file_digest, sha256
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from sqlalchemy import text

from app.commands.fund_ready_sources import ERRORS, SYMBOLS, owner_id
from app.db.session import get_engine
from app.services import fund_008888_account as account
from app.services import fund_008888_benchmark as benchmark
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services import fund_008888_quotes as quotes
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_daily_run_audit import plan
from app.services.fund_daily_scope import single_run_name
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_rating import plan_rating
from app.services.fund_f04_execution import audit_day
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_schema import REV, inspect_schema
from app.services.fund_ready_sources import ReadySources
from app.services.fund_ready_sources_receipts import API, permission, required_session
from app.services.prediction_trial_v2 import storage_check

CODE = account.CODE
LOCAL = PROJECT / ".local-runs"
REPORTS = LOCAL / "daily-recovery" / "reports"
BASE = REPORTS / "2026-12-17"
BASELINE = "a9589031f91a2895355e1f65d3b7bcae65853a215b3b2d7e76229f41e731adbe"
RUNTIME = "c5974da15c33c59fe04ad7f1d47853834ceb2a09044943c34f96b2548d60bc0f"
POLICY = "BOOT-INF/classes/com/fundradar/core/advice/HoldingAdvicePolicy"
SETTLED_CLASSES = tuple("BOOT-INF/classes/com/fundradar/core/" + name + ".class" for name in (
    "advice/HoldingAdviceService", "simulation/SimulationAccounting", "simulation/SimulationRepository"))
MANAGED = re.compile(r"fund-core-sha256-([0-9a-f]{64})\.jar")
LEGACY = re.compile(r"fund-core-[0-9]{8}-[0-9]{6}-[0-9]{3}\.jar")
# 预检不提前判断本轮影响方向。只有本轮资料冻结后才能逐周期核对。
ON_RUN = ["CUTOFF_AND_RIGHTS", "NAV_SYNC_READBACK", "DAILY_CHANGE_RECEIPTS", "FOUR_HORIZON_GAPS",
          "CHANNEL_AND_LOT_TERMS", "SAME_RELEASE_AND_UI", "END_EVENT_AND_USAGE"]


def _require(ok, label):
    if not ok:
        raise ValueError("CHIP_TRIAL_" + label)


def _fixed(name, sha):
    path = BASE / (name + ".json")
    payload = path.read_bytes()
    _require(path.resolve() == path and sha256(payload).hexdigest() == sha, "BASELINE")
    return json.loads(payload)


def _status():
    script = "& .\\dev.ps1 -Action Status | ConvertTo-Json -Compress"
    result = subprocess.run([shutil.which("pwsh.exe") or "powershell.exe", "-NoProfile", "-NonInteractive",
                             "-Command", script], cwd=PROJECT.parent, capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout.decode("utf-8-sig"))


def _package(folder, name):
    _require(isinstance(name, str) and (MANAGED.fullmatch(name) or LEGACY.fullmatch(name)), "RUNTIME_PATH")
    path = folder / name
    _require(path.resolve() == path, "RUNTIME_PATH")
    managed = MANAGED.fullmatch(name)
    result = dict(name=name, managed=bool(managed), present=False, chip_policy=False, archive_valid=False)
    if not path.is_file():
        return result
    with path.open("rb") as stream:
        version = file_digest(stream, "sha256").hexdigest()
        result.update(present=True, sha256=version)
        if managed and managed[1] != version:
            return result
        try:
            stream.seek(0)
            with ZipFile(stream) as jar:
                entries = jar.namelist()
                policy, marker = POLICY + ".class", POLICY + "$ChipCoverage.class"
                if entries.count(policy) != 1 or not 0 < jar.getinfo(policy).file_size <= 1024 * 1024:
                    return result
                body = jar.read(policy)
                result["chip_policy"] = (entries.count(marker) == 1 and b"chipCoverage" in body
                                         and 0 < jar.getinfo(marker).file_size <= 1024 * 1024
                                         and b"ESTIMATED" in jar.read(marker))
                result["settled_availability"] = all(
                    entries.count(k) == 1 and 0 < jar.getinfo(k).file_size <= 1024 * 1024
                    and b"sellableShares" in jar.read(k) for k in SETTLED_CLASSES)
                result["archive_valid"] = entries.count(marker) <= 1
        except (BadZipFile, ZlibError, RuntimeError, EOFError, UnicodeError):
            pass
    return result


def _unique(pairs):
    _require(len(dict(pairs)) == len(pairs), "DUPLICATE_RECORD_KEY")
    return dict(pairs)


def _record(path, limit):
    _require(path.resolve() == path and path.is_file() and 0 < path.stat().st_size <= limit, "RUNTIME_RECORD")
    raw = path.read_bytes()
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    _require(isinstance(value, dict), "RUNTIME_RECORD")
    return value, sha256(raw).hexdigest()


def _switch(current, previous, *, settled=False):
    # 仅接受真实修复版、回切版、再次恢复修复版的有序健康读回，不拿早期隔离演练作证明。
    path = REPORTS / "2026-12-18" / "java-switch.json"
    # 同版新回执按实际部署日、运行包命名。最近一份损坏不能回退旧证明。
    if re.fullmatch("[0-9a-f]{64}", current):
        matches = sorted(REPORTS.glob(f"????-??-??/java-switch-{current}.json"))
        if matches:
            path = matches[-1]
    if not path.is_file():
        return "MISSING", None
    try:
        record, checksum = _record(path, 256 * 1024)
        steps = record.get("steps")
        day = path.parent.name
        _require(day >= "2026-12-18", "SWITCH_DAY")
        if day > "2026-12-18":
            _require(settled and record.get("java_only") is True and record.get("rollback_exercised") is True,
                     "SWITCH_SCOPE")
        _require(record.get("version") == "JAVA_SWITCH_V1" and isinstance(steps, list)
                 and len(steps) == 3 and record.get("rollback_exercised", True) is True, "SWITCH_RECORD")
        prior, others, launches = None, None, set()
        for step, mode, version in zip(steps, ("Reuse", "Previous", "Previous"),
                                       (current, previous, current), strict=True):
            _require(isinstance(step, dict) and step["mode"] == mode and step["sha256"] == version
                     and step["healthy"] is True, "SWITCH_VERSION")
            at = datetime.fromisoformat(step["checked_at"])
            _require(at.utcoffset() == timedelta(hours=8) and str(at.date()) == day
                     and (prior is None or prior < at), "SWITCH_TIME")
            if day > "2026-12-18":
                expected = dict(current=version, previous=previous if version == current else current)
                leaf = f"fund-core-sha256-{version}.jar"
                rows = step["services"]
                _require(step["history"] == expected and step["filename"] == leaf and len(rows) == 3
                         and {x["Service"] for x in rows} == {"java", "python", "vue"}
                         and all(x["Healthy"] is True and x["Running"] is True for x in rows)
                         and next(x["RuntimeJar"] for x in rows if x["Service"] == "java") == leaf
                         and (mode != "Previous" or step["package_write"]["publishedBytes"] == 0),
                         "SWITCH_READBACK")
                peers = step["other_listeners"]
                _require(set(peers) == {"python", "vue"} and (others is None or others == peers)
                         and all(all(type(peer[k]) is int and peer[k] > 0 for k in ("pid", "created"))
                                 for peer in peers.values()), "SWITCH_OTHER_LISTENERS")
                others = peers
                launch = step["java_pid"], step["created"]
                _require(all(type(n) is int and n > 0 for n in launch) and launch not in launches, "SWITCH_PROCESS")
                launches.add(launch)
            prior = at
        _require(prior <= now(), "SWITCH_FUTURE")
        return "VERIFIED", checksum
    except (ValueError, KeyError, TypeError, FileNotFoundError):
        return "INVALID", None


def _registered(folder, report):
    path = folder / "java-healthy.json"
    report["history_status"] = "MISSING" if not path.is_file() else "INVALID"
    try:
        history, version = _record(path, 4096)
        active, prior = history["current"], history.get("previous")
        _require(re.fullmatch("[0-9a-f]{64}", active), "CURRENT")
        listener = report["listener"]
        if not listener["archive_valid"] or listener["sha256"] != active:
            report["history_status"] = "CURRENT_MISMATCH"
            return
        report["current_hash_matches"] = True
        if prior is None:
            report["history_status"] = "NO_PREVIOUS"
            return
        _require(re.fullmatch("[0-9a-f]{64}", prior) and prior != active, "PREVIOUS")
        previous = _package(folder, f"fund-core-sha256-{prior}.jar")
        report["retained"] = previous
        if not previous["archive_valid"] or previous["sha256"] != prior:
            report["history_status"] = "PREVIOUS_UNVERIFIED"
            return
        evidence, receipt = _switch(active, prior, settled=listener.get("settled_availability", False))
        # 读取两个包期间如发生真实换版，不能把不同时间的监听与健康登记拼在一起。
        if version != _record(path, 4096)[1] or _status() != report["services"]:
            report.update(history_status="RUNTIME_CHANGED", current_hash_matches=False)
            return
        if evidence == "VERIFIED" and (not report["healthy"] or not listener["chip_policy"]):
            evidence = "SERVICES_UNHEALTHY" if not report["healthy"] else "POLICY_UNVERIFIED"
        report.update(history_status="VERIFIED", retained_hash_matches=True, rollback_status=evidence,
                      switch_receipt_sha256=receipt, rollback_exercised=evidence == "VERIFIED")
    except (ValueError, KeyError, TypeError, FileNotFoundError):
        report["current_hash_matches"] = False


def _runtime():
    status = _status()
    by_name = {r["Service"]: r for r in status}
    _require(len(by_name) == len(status) == 3 and set(by_name) == {"python", "java", "vue"}, "STATUS")
    healthy = all(r.get("Healthy") is True and r.get("Running") is True for r in status)
    folder = LOCAL / "workspace-runtime"
    active = by_name["java"].get("RuntimeJar")
    report = dict(healthy=healthy, services=status, listener=dict(present=False, chip_policy=False),
                  retained=dict(present=False, chip_policy=False), current_hash_matches=False,
                  retained_hash_matches=False, history_status="NO_LISTENER", rollback_exercised=False,
                  rollback_status="UNVERIFIED_RUNTIME", switch_receipt_sha256=None)
    if not active:
        return report
    try:
        listener = report["listener"] = _package(folder, active)
        if listener["managed"]:
            _registered(folder, report)
        else:
            # 旧时间戳路径仅展示 R03 当时留存的另一版，不能代替 current/previous 或实切回执。
            report["history_status"] = "LEGACY"
            samples = _fixed("r03-java-runtime", RUNTIME)["liveReadOnly"]["samples"]
            prior = samples["listener"] if active != samples["listener"]["file"] else samples["earlier"]
            old = report["retained"] = _package(folder, prior["file"])
            report["retained_hash_matches"] = (old["archive_valid"] and old["sha256"] == prior["sha256"]
                                               and old["sha256"] != listener.get("sha256"))
    except (ValueError, KeyError, TypeError, FileNotFoundError):
        report["history_status"] = "INVALID"
    return report


def _no_request():
    raise AssertionError("CHIP_TRIAL_OFFLINE")


def _indices(period, at):
    rows = {}
    grants = {}
    closed = period <= required_session(at)
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        schema = inspect_schema(conn)
        # 收盘前也能核对三类日线的登记。不能仅凭“尚未收盘”掩盖授权失效。
        for api in (API, "fund_daily", "daily"):
            try:
                grant = permission(conn, at) if api == API else quotes._grant(conn, api, at)
                grants[api] = grant["version"]
            except ERRORS:
                grants[api] = None
        sources = ReadySources(conn, budget=_no_request, clock=lambda: at)
        for symbol in SYMBOLS[CODE]:
            if not closed:
                rows[symbol] = dict(status="NOT_CLOSED")
                continue
            try:
                found = sources.cached(symbol, period, cutoff=at)
                rows[symbol] = (dict(status="OBSERVED", original=found[1]["sha256"],
                                     received_at=found[1]["received_at"], receipt=digest(found[1])) if found
                                else dict(status="MISSING"))
            except ERRORS:
                rows[symbol] = dict(status="REVIEW_REQUIRED")
    return dict(period=period, rows=rows, schema=schema["revision"], guard=schema["guard"], grants=grants,
                observed=sum(r["status"] == "OBSERVED" for r in rows.values()))


def _rating(reader, scope, at):
    before = _fixed("stage6-observations", BASELINE)["funds"][CODE]["preflight"]
    options = reader.rating_options(scope)
    current = plan_rating(CODE, at.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    record = reader.references(scope).get("rating")
    previous = {}
    if record and record["read_back"]:
        _require(record["fund_code"] == CODE and record["owner_hash"] == scope.owner_hash and
                 datetime.fromisoformat(record["published_at"]) <= at, "RATING_BINDING")
        previous = dict(rating_breakdown(CODE, record["value"], day=at.date()), version=record["version"])
    same = current["rating_month"] == before["rating_month"]
    pending = set(current["missing"])
    dates = {key: dict(count=len(days), first=days[0], last=days[-1], digest=digest(days))
             for key, days in current["missing_dates"].items() if days}
    checks = current["maintenance"]["checks"]
    return dict(as_of=current["as_of"], coverage_version=digest(options), prior_rating=previous,
                original_count=len(before["missing_inputs"]), same_month=same,
                resolved=sorted(set(before["missing_inputs"]) - pending) if same else [],
                missing=sorted(pending), missing_dates=dates, ready_for_recalculation=current["ready"],
                affected={k: sorted(pending.intersection(v)) for k, v in current["dependencies"].items()},
                checks={k: v.get("status", "SEE_EVIDENCE") for k, v in checks.items()})


def _disclosures_match(report):
    detail = report["exposure"]
    disclosed = detail.get("exposure") or {}
    rows = disclosed.get("top10") or []
    names = {row["code"]: row["combined_pct"] for row in rows}
    target = disclosed.get("reports", {}).get("159995", {}).get("version")
    # 收盘前没有本日行情回执。仍独立核对已披露持仓，收盘后再要求行情绑定同版报告。
    quotes_info = report["quotes"]
    before_close = quotes_info.get("status") == "NOT_CLOSED" and "target" not in quotes_info
    return (target and (before_close or quotes_info.get("target", {}).get("version") == target)
            and detail.get("companies", {}).get("verified") == 10 and len(rows) == 10
            and set(names) == set(quotes.SYMBOLS) - {quotes.TARGET}
            and report["account"].get("weight_version") == account.weight_version(names))


def _decision(report):
    if not report["account"]["positive"]:
        return dict(status="SKIPPED_NO_POSITIVE_POSITION", blocking=[], review=[], at_execution=[],
                    approval_granted=False)
    task, runtime, idx = report["task"], report["runtime"], report["indices"]
    rating, constituents = report["rating"], report["quotes"]
    grants = idx.get("grants", {})
    checks = {
        "ORIGINAL_TASK_REVIEW": task["config_matches_target"] and task["schedule_matches_target"]
                                and task["config_now"]["status"] == "PAUSED",
        "SERVICES": runtime["healthy"] and idx["schema"] == REV and idx["guard"],
        "DEPLOY_CHIP_POLICY": runtime["listener"]["chip_policy"] and runtime.get("current_hash_matches") is True,
        "RETAINED_PACKAGE": runtime["retained_hash_matches"],
        "ROLLBACK_EXERCISED": runtime.get("rollback_exercised") is True,
        "CLOSE_SOURCE_PERMISSIONS": all(grants.get(api) for api in (API, "fund_daily", "daily"))
                                    and len(set(grants.values())) == 1,
        "INDEX_RECEIPTS": idx["observed"] == len(SYMBOLS[CODE]) and set(idx["rows"]) == set(SYMBOLS[CODE])
                          and all(r["status"] == "OBSERVED" for r in idx["rows"].values()),
        "CLOSE_RECEIPTS": constituents["period"] == idx["period"] and constituents["ready_for_recheck"]
                          and set(constituents["rows"]) == set(quotes.SYMBOLS)
                          and all(r["status"] == "OBSERVED" for r in constituents["rows"].values()),
        "ACCOUNT_REVIEW": not report["account"]["pending"],
        "RATING_READBACK": bool(rating["prior_rating"]),
        "CORE_DISCLOSURES": _disclosures_match(report),
    }
    if constituents.get("status") == "NOT_CLOSED":
        checks.pop("INDEX_RECEIPTS")
        checks.pop("CLOSE_RECEIPTS")
        checks["WAIT_FOR_CLOSE"] = False
    blocking = [name for name, passed in checks.items() if not passed]
    # 待核项只限制受影响的输出，不要求未披露仓位或未来订单必须齐全。
    review = []
    if rating["missing"]:
        review.append("CONDITIONAL_RATING_ONLY")
    if report["exposure"].get("gaps"):
        review.append("DISCLOSED_EXPOSURE_ONLY")
    if report["account"].get("overlap", {}).get("no_weights"):
        review.append("PARTIAL_ACCOUNT_OVERLAP")
    nav = report["history"]["history"][CODE]["nav"]
    if nav.get("latest") and (report["account"].get("nav_date") or "") < nav["latest"]:
        review.append("LEDGER_NAV_BEHIND_RECEIPT")
    if not rating["same_month"] or any(report[k].get("as_of") != rating["as_of"]
                                      for k in ("history", "benchmark", "exposure")):
        blocking.append("NEW_MONTH_REVIEW")
    return dict(status="DEFER" if blocking else "AWAIT_AUTHORIZATION", blocking=blocking, review=review,
                at_execution=ON_RUN, approval_granted=False)


def run():
    at = now()
    owner = owner_id()
    scope = Scope(digest(owner), CODE, "trial-readiness-008888", at.isoformat())
    reader = AccountReaders(LOCAL / single_run_name(at, CODE))
    due = plan(at.date(), CODE)
    if due <= at:
        due = plan(at.date() + timedelta(days=1), CODE)
    report = dict(fund_code=CODE, checked_at=at.isoformat(), next_scheduled_cutoff=due.isoformat(),
                  preview_only=True, network_requests=0, production_writes=0, dispatch_requested=False,
                  account=account.review(owner, scope, at))
    if report["account"]["positive"]:
        period = required_session(due)
        _require(due > at, "DUE")
        # 不读取尚未收盘的交易日原件。
        prior = required_session(at)
        task = audit_day(at.date(), at=at, inspect_models=True)["items"][CODE]
        report["task"] = {k: task[k] for k in ("config_now", "config_matches_target", "schedule_matches_target",
                                               "dispatch_count", "actual_models")}
        report.update(runtime=_runtime(), indices=_indices(period, at), rating=_rating(reader, scope, at))
        if period <= prior:
            try:
                report["quotes"] = quotes.run(period)
            except quotes.INVALID:
                report["quotes"] = dict(period=period, ready_for_recheck=False, status="DISCLOSURE_OR_QUOTE_REVIEW")
        else:
            report["quotes"] = dict(period=period, ready_for_recheck=False, status="NOT_CLOSED")
        report.update(benchmark=benchmark.run(), history=history.run(), exposure=exposure.run())
        for key in ("quotes", "benchmark", "history", "exposure"):
            row = report[key]
            _require(row.get("fund_code", CODE) == CODE and not row.get("network_requests", row.get("requests"))
                     and not row.get("production_writes"), "SOURCE_SCOPE")
        _require(digest(owner_id()) == scope.owner_hash and report["account"] == account.review(owner, scope, at),
                 "LEDGER_CHANGED")
        _require(report["rating"]["coverage_version"] == digest(reader.rating_options(scope)), "INPUT_CHANGED")
    _require(now() < due, "WINDOW_CHANGED")
    report["decision"] = _decision(report)
    report["content_hash"] = digest(report)
    return report


def save(report):
    _require(report["content_hash"] == digest({k: v for k, v in report.items() if k != "content_hash"}), "HASH")
    at = datetime.fromisoformat(report["checked_at"])
    storage_check((at - timedelta(minutes=15)).isoformat())
    path = REPORTS / at.date().isoformat() / "008888-pretrial.json"
    _require(path.resolve() == path and path.is_relative_to(PROJECT) and path.drive.upper() == "D:", "DESTINATION")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as out:
        out.write(json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))
    _require(json.loads(path.read_bytes()) == report, "READBACK")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="只新增当天的本机复核摘要，已存在则拒绝覆盖")
    args = parser.parse_args()
    result = run()
    if args.save:
        print(save(result))
    print(json.dumps(dict(result["decision"], content_hash=result["content_hash"]), ensure_ascii=False))
