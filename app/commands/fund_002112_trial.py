"""002112 实跑前检查。默认只读，--save 仅封存本次核对结果，不派发、评分或操作账户。"""

import argparse
import json
import os
import re
import sqlite3
import tomllib
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from app.commands import fund_008888_trial as infrastructure
from app.services import fund_002112_peer_trial as peer
from app.services import fund_002112_trial_account as account
from app.services import fund_002112_trial_sources as sources
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_daily_profiles import profiles
from app.services.fund_daily_quality import rating_breakdown
from app.services.fund_daily_run_audit import TARGET, _paused_then, _reader, plan
from app.services.fund_daily_scope import single_run_name
from app.services.fund_evidence_index import Scope
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_rating import plan_rating
from app.services.fund_f04_execution import audit_day
from app.services.fund_ready_account import AccountReaders, _session
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_schema import REV, inspect_schema
from app.services.fund_ready_sources_receipts import required_session
from app.services.prediction_trial_v2 import save_once
from app.services.simulation_recovery import check_storage

CODE = "002112"
REQUIRED = ("DailyArm -FundCode 002112", "--single-fund 002112", "120", "finish", "verify",
            "股债", "DailyGateStatus", "002112.md", "00:30")
LOCAL = PROJECT / ".local-runs"


def _check(ok, reason):
    if not ok:
        raise ValueError("DEBON_TRIAL_" + reason)


def _hook(home, project):
    source = project / ".codex" / "hooks.json"
    script = project / "fund-single-daily-stop-hook.ps1"
    config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    stops = json.loads(source.read_bytes())["hooks"]["Stop"]
    wanted = f"pwsh.exe -NoProfile -NonInteractive -File {script.as_posix()} -FundCode {CODE}"
    matches = [(i, j, hook) for i, group in enumerate(stops) for j, hook in enumerate(group["hooks"])
               if CODE in hook.get("command", "")]
    info = dict(single=len(matches) == 1, exact_command=False, trust_record=False, callback_verified=False)
    if len(matches) != 1 or not script.is_file() or script.resolve() != script:
        return info
    i, j, hook = matches[0]
    trusted = config.get("hooks", {}).get("state", {}).get(f"{source}:stop:{i}:{j}", {})
    info["exact_command"] = (hook["command"] == wanted and hook.get("type") == "command"
                             and hook.get("timeout") == 60 and not stops[i].get("matcher"))
    info["trust_record"] = (config.get("projects", {}).get(str(project), {}).get("trust_level") == "trusted"
                            and trusted.get("enabled", True) is True
                            and config.get("features", {}).get("hooks", True) is True
                            and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", trusted.get("trusted_hash", ""))))
    # 存在应用信任登记不等于已触发。真实回调及所属会话只能留到实跑核。
    return dict(info, script_sha256=sha256(script.read_bytes()).hexdigest(), entry=digest(hook))


def _task(at):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config = tomllib.loads((home / "automations" / CODE / "automation.toml").read_text(encoding="utf-8-sig"))
    with closing(_reader(home / "sqlite/codex.db")) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM automations WHERE id=?", (CODE,)).fetchone()
        _check(row is not None, "TASK_MISSING")
    fields = ("id", "kind", "name", "prompt", "model", "reasoning_effort", "execution_environment",
              "status", "rrule", "created_at", "updated_at")
    prompt_hash = sha256(row["prompt"].encode()).hexdigest()
    same = (all(config[k] == row[k] for k in fields) and config["model_prompt_sha256"] == prompt_hash
            and config["target"]["type"] == row["target_type"] == "project"
            and config["target"]["project_id"] == row["project_id"] and bool(row["project_id"])
            and config["cwds"] == json.loads(row["cwds"]) == [str(PROJECT.parent)]
            and row["execution_environment"] == "local" and row["kind"] == "cron")
    armed = read(GATE_ROOT / "funds" / CODE / "armed.json")
    hook = _hook(home, PROJECT.parent)
    audit = audit_day(at.date(), at=at, inspect_models=True)["items"][CODE]
    plans = [plan(at.date() - timedelta(days=i), CODE) for i in (1, 0)]
    pauses = {str(due.date()): _paused_then(GATE_ROOT, home, CODE, row["created_at"], due, at, [])
              for due in plans if row["updated_at"] <= due.timestamp() * 1000 <= at.timestamp() * 1000}
    return dict(status=row["status"], matches=same, model=row["model"], effort=row["reasoning_effort"],
                model_ok=(row["model"], row["reasoning_effort"]) == TARGET and audit["config_matches_target"],
                schedule_ok=audit["schedule_matches_target"] and audit["config_now"]["rrule"] == row["rrule"],
                prompt_sha256=prompt_hash, prompt_checks=all(k in row["prompt"] for k in REQUIRED),
                task_version=digest([row[k] for k in fields]), pauses=pauses, hook=hook,
                dispatch_count=audit["dispatch_count"], actual_models=audit["actual_models"],
                paused=row["status"] == audit["config_now"]["status"] == "PAUSED"
                and row["next_run_at"] is None and row["next_run_nominal_at"] is None
                and armed.get("enabled") is False and armed.get("fund_code") == CODE)


def _rating(reader, scope, at):
    options = reader.rating_options(scope)
    current = plan_rating(CODE, at.date(), **{k: v for k, v in options.items() if k != "dossier_ref"})
    record = reader.references(scope).get("rating")
    previous = {}
    if record and record["read_back"]:
        _check(record["fund_code"] == CODE and record["owner_hash"] == scope.owner_hash
               and datetime.fromisoformat(record["published_at"]) <= at, "RATING_BINDING")
        previous = dict(rating_breakdown(CODE, record["value"], day=at.date()), version=record["version"])
    before = infrastructure._fixed("stage6-observations", infrastructure.BASELINE)["funds"][CODE]["preflight"]
    same = current["rating_month"] == before["rating_month"]
    missing = set(current["missing"])
    actions = current["maintenance"]["actions"]
    return dict(as_of=current["as_of"], coverage_version=digest(options), prior_rating=previous,
                original_count=len(before["missing_inputs"]), same_month=same, missing=sorted(missing),
                newly_identified=sorted(missing - set(before["missing_inputs"])) if same else [],
                pending_without_action=sorted(missing - set(actions)), actions=actions,
                missing_dates={k: dict(count=len(v), first=v[0], last=v[-1], version=digest(v))
                               for k, v in current["missing_dates"].items() if v},
                checks=current["maintenance"]["checks"], held=current["maintenance"]["held"],
                ready_for_recalculation=current["ready"], published=False,
                affected={k: sorted(missing.intersection(v)) for k, v in current["dependencies"].items()})


def _quotes(period, at):
    from app.services import fund_002112_quotes as quotes

    listed = set(profiles()[CODE]["market_references"])
    disclosed = set(quotes.SYMBOLS)
    indices = set(sources.SYMBOLS[CODE]) | {"CBA00203"}
    _check(len(disclosed) == 10 and indices | disclosed <= listed and not indices & disclosed, "ROSTER")
    if period > required_session(at):
        result = dict(period=period, observed=0, rows={}, ready_for_recheck=False, status="WAIT_FOR_CLOSE")
    else:
        result = quotes.run(period)
        _check(result["fund_code"] == CODE and result["period"] == period and result["network_requests"] == 0,
               "QUOTE_SCOPE")
    rows = result["rows"]
    complete = (result["ready_for_recheck"] and set(rows) == disclosed and result["observed"] == len(disclosed)
                and all(r["status"] == "OBSERVED" and datetime.fromisoformat(r["received_at"]) <= at
                        for r in rows.values()) and len({r["receipt"] for r in rows.values()}) == len(disclosed))
    return dict(result, disclosed_only=True, complete=complete, expected=len(disclosed),
                observation_only=sorted(listed - indices - disclosed), all_references=len(listed))


def _decision(report):
    task, runtime, idx = report["task"], report["runtime"], report["indices"]
    funds, rating = report["account"], report["rating"]
    checks = {
        "ORIGINAL_TASK_REVIEW": all(task[k] for k in ("matches", "paused", "model_ok", "schedule_ok",
                                                      "prompt_checks")) and task["dispatch_count"] == 0,
        "PAUSE_HISTORY": all(task["pauses"].values()),
        "STOP_HOOK": all(task["hook"][k] for k in ("single", "exact_command", "trust_record")),
        "SERVICES": runtime["healthy"] and runtime["current_hash_matches"]
                    and runtime["schema"] == REV and runtime["guard"],
        "ROLLBACK": runtime["retained_hash_matches"] and runtime["rollback_exercised"],
        "POSITION": funds["positive"] and funds["available"] and idx["positive"],
        "ACCOUNT": not funds["pending"] and funds["fee_schedule_matches"] and funds["funding_verified"],
        "SCENARIOS": set(funds["allocation"]["scenarios"]) == {"lower", "disclosed", "higher"},
        "RATING_READBACK": rating["prior_rating"].get("as_of") == rating["as_of"] and rating["same_month"],
        "RATING_ACTIONS": not rating["pending_without_action"],
        "DISCLOSED_STOCKS": report["quotes"]["complete"],
        "INDEX_RECEIPTS": idx["observed"] == idx["expected"] == 3 and set(idx["rows"]) == set(sources.SYMBOLS[CODE])
                          and all(r["observed"] for r in idx["rows"].values()),
    }
    blocking = {k for k, ok in checks.items() if not ok} | set(idx["blocking"])
    if (idx["eligible"] != 3 or not all(r["eligible"] for r in idx["rows"].values())) and not idx["blocking"]:
        blocking.add("INDEX_REVIEW")
    review = set(funds["review"] + idx["review"])
    if rating["missing"]:
        review.add("CONDITIONAL_RATING_ONLY")
    if not report["peer"]["ready"]:
        review.add("PEER_HISTORY")
    return dict(status="DEFER" if blocking else "AWAIT_AUTHORIZATION", approval_granted=False,
                blocking=sorted(blocking), review=sorted(review), checks=checks,
                at_execution=sorted(set(infrastructure.ON_RUN + funds["at_execution"] + ["REAL_STOP_CALLBACK"])))


def run():
    at = check_storage()
    owner = owner_id()
    scope = Scope(digest(owner), CODE, "trial-readiness-002112", at.isoformat())
    reader = AccountReaders(LOCAL / single_run_name(at, CODE))
    start = reader.positions(scope)
    due = plan(at.date(), CODE)
    if due <= at:
        due = plan(at.date() + timedelta(days=1), CODE)
    report = dict(fund_code=CODE, checked_at=at.isoformat(), next_scheduled_cutoff=due.isoformat(),
                  preview_only=True, network_requests=0, production_writes=0, dispatch_requested=False)
    if not start["positive"]:
        return dict(report, decision=dict(status="SKIPPED_NO_POSITIVE_POSITION", approval_granted=False))
    report["task"] = _task(at)
    report["indices"] = sources.review(at, required_session(due))
    report["quotes"] = _quotes(report["indices"]["period"], at)
    report["account"] = account.review(owner, scope, at)
    report["peer"] = peer.review(at)
    report["rating"] = _rating(reader, scope, at)
    runtime = infrastructure._runtime()
    with _session() as session:
        schema = inspect_schema(session.connection())
    report["runtime"] = dict(schema=schema["revision"], guard=schema["guard"],
                             **{k: runtime[k] for k in ("healthy", "current_hash_matches", "retained_hash_matches",
                                                         "rollback_exercised", "rollback_status",
                                                         "switch_receipt_sha256")})
    _check(owner == owner_id() and start["business_version"] == reader.positions(scope)["business_version"]
           and report["account"]["account_version"] == account.review(owner, scope, at)["account_version"]
           and report["task"] == _task(at) and at <= now() < due, "CONTEXT_CHANGED")
    check_storage()
    report["decision"] = _decision(report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefetch", action="store_true",
                        help="仅在当前交易日的预取窗口按本人正份额取 3 指数及披露前十")
    parser.add_argument("--save", action="store_true", help="在 D 盘报告目录按时间另存，只写核验记录")
    args = parser.parse_args()
    if args.prefetch:
        from app.commands.fund_ready_sources import prefetch_trial_close

        collected = prefetch_trial_close(CODE)
    report = run()
    if args.prefetch:
        report["prefetch"] = {k: collected.get(k) for k in ("status", "reason", "period", "observed", "retry_at")}
    result = dict(checked_at=report["checked_at"], **report["decision"])
    if args.save:
        stamp = datetime.fromisoformat(report["checked_at"])
        path = infrastructure.REPORTS / str(stamp.date()) / f"002112-pretrial-{stamp:%H%M%S%f}.json"
        save_once(path, report)
        result.update(report=str(path), version=digest(report))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
