"""仅供当日隔离桌面演练。沿用启动脚本各步入口，票据和业务样本分开存放。"""

import json
import os
import re
import sys
import time
import traceback
from collections import Counter
from contextlib import chdir, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[2]
DAY = datetime.now(timezone(timedelta(hours=8))).date()
CODE = "008888"


def _require(ok, reason):
    if not ok:
        raise ValueError("DESKTOP_TRIAL_" + reason)


def _paths(work):
    work = Path(work).absolute()
    home, here = work / "home", work / "03-python"
    _require(work.drive.upper() == "D:" and work.parent == PROJECT / ".test-tmp"
             and re.fullmatch(rf"d{DAY:%d}[a-z0-9_-]{{5,8}}", work.name) and work.resolve() == work
             and all(p.is_dir() and p.resolve() == p for p in (home, here))
             and Path(os.environ["ISOLATED_IMPORT"]) == PROJECT and Path(os.environ["CODEX_HOME"]) == home,
             "ISOLATION")
    return here


def configure(work, trial):
    """在独立测试进程中重定向开票和用量保护。调用者提供实时会话计数，本模块不生成计数。"""
    here = _paths(work)
    from app.commands import fund_daily_gate as gate
    from app.commands import fund_daily_start_check as check
    from app.services import fund_daily_budget as budget
    from app.services import fund_daily_guard as guard
    from app.services import fund_daily_token_meter as meter
    from app.services import fund_daily_usage as usage
    from app.services import fund_materials_store as store
    from app.services.fund_008888_sandbox_identity import folder
    from app.services.fund_daily_resource_tokens import ID
    from app.services.fund_daily_scope import single_run_name
    from app.services.fund_exposure_common import now

    root = folder(str(DAY), os.environ["FUND_TRIAL"])
    _require((trial == root.name or Path(trial) == root) and now().date() == DAY
             and ID.fullmatch(os.environ["CODEX_THREAD_ID"]), "BINDING")
    directory = here / ".local-runs" / single_run_name(DAY, CODE)
    gate_root = here / ".local-runs/daily-recovery"
    ticket = gate_root / "funds" / CODE / "armed.json"
    _require(all(p.resolve() == p for p in (directory, ticket, ticket.with_name("active-session.json"))), "LINK")
    check.PROJECT = gate.PROJECT = store.PROJECT = here
    gate.GATE_ROOT = budget.GATE_ROOT = gate_root
    _require(DAY >= check.JOINT_FROM and str(DAY) >= guard.NATIVE_START == meter.NATIVE_START
             == usage.NATIVE_START, "DEPLOYMENT")
    return SimpleNamespace(here=here, trial=root, batch=root / "batch", directory=directory, ticket=ticket,
                           gate=gate, guard=guard, check=check)


def _start(ctx, args):
    from app.services.direction_1d_protocol import ZONE

    _require(not ctx.trial.exists() and not ctx.ticket.exists() and not ctx.directory.exists(), "ALREADY_USED")
    scheduled = datetime.fromisoformat(os.environ["SIMULATED_DISPATCH"])
    epoch = float(os.environ["DISPATCH_EPOCH"])
    _require(scheduled.tzinfo and scheduled.astimezone(ZONE).date() == DAY and 0 <= time.time() - epoch < 7200,
             "DISPATCH")
    check = ctx.check
    prior = check._prior

    def clock():
        return scheduled + timedelta(seconds=time.time() - epoch)

    def delay(seconds):
        due = check.plan(DAY, CODE)
        _require(0 < seconds <= (due - scheduled).total_seconds()
                 and not ctx.ticket.exists() and not ctx.directory.exists(), "WAIT")
        start = time.perf_counter()
        time.sleep(seconds)
        (ctx.here / "waited.txt").write_text(str(time.perf_counter() - start), encoding="utf8")

    def previous(root, code, at):
        return prior(PROJECT / ".local-runs", code, at)

    with (patch.object(check, "now", clock), patch.object(check, "sleep", delay),
          patch.object(check, "_prior", previous)):
        return check.main(args)


@contextmanager
def audit_tushare(here, stage):
    """仅在隔离子进程统计实际发送次数。拒绝未获准的接口，不保存令牌或报文。"""
    import httpx

    from app.integrations import tushare_access

    counter = Counter()
    blocked = Counter()
    original = httpx.HTTPTransport.handle_request

    def send(client, request):
        if request.url.host == "tushare.pro" or request.url.host.endswith(".tushare.pro"):
            data = json.loads(request.content)
            if request.method != "POST" or data.get("api_name") != "daily":
                blocked["other"] += 1
                raise ValueError("DESKTOP_TRIAL_PAID_DISABLED")
            tushare_access.require_free("daily", data.get("params"))
            counter["daily"] += 1
        return original(client, request)

    path = here / f"requests-{stage}.json"
    _require(not path.exists() and path.resolve() == path, "REQUEST_AUDIT")
    try:
        with patch.object(httpx.HTTPTransport, "handle_request", send):
            yield
    finally:
        with path.open("x", encoding="utf-8") as fp:
            json.dump(dict(sent=counter, blocked=blocked), fp)


def _initialize(ctx):
    from app.services import fund_008888_sandbox_run as flow
    from app.services import fund_materials_store as store
    from app.services.fund_exposure_common import now, read, save

    ticket = read(ctx.ticket)
    _require(ticket.get("enabled") and ticket["fund_code"] == CODE and ticket["day"] == str(DAY)
             and ticket["run_dir"] == str(ctx.directory) and ticket["thread_id"] == os.environ["CODEX_THREAD_ID"]
             and not ticket["identity"] and not ctx.directory.exists() and not ctx.trial.exists(), "PREDICTION")
    info = ctx.guard.current(ctx.ticket.parent, ticket, at=now())
    _require(ticket.get("token_reserve") == ctx.guard.WAIT_POLICY and info.get("stop_new_work") is False
             and info.get("supplement_allowed") is not False and info.get("supplement_closed") is False, "GUARD")
    # 与原独立准备进程相同，业务目录从空白样本创建，绝不让正式开票身份进入准备模块。
    with chdir(PROJECT), patch.dict(os.environ), patch.object(store, "PROJECT", PROJECT):
        os.environ.pop("CODEX_THREAD_ID", None)
        with audit_tushare(ctx.here, "initialize"):
            root = flow.start(ctx.trial.name)
        _require(root == ctx.trial, "TRIAL")
        launch, _, state = flow.binding(root)
    _require(datetime.fromisoformat(ticket["armed_at"]) <= datetime.fromisoformat(launch["started_at"])
             and state["status"] == "READY_FOR_DISPATCH" and state["sandbox_only"] and not state["formal"], "STATE")
    save(ctx.directory / "run.json", state, share_materials=False)
    print(json.dumps(dict(run_dir=str(ctx.directory), status=state["status"])))
    return 0


def _focus(ctx, detail):
    from app.services import fund_daily_focus as focus

    original = focus._ticket

    def mapped(directory, binding, code):
        _require(directory == ctx.batch and code == CODE, "FOCUS")
        with patch.object(focus, "PROJECT", ctx.here):
            return original(ctx.directory, binding, code)

    def summary(directory, *, at):
        _require(directory == ctx.batch, "GUARD")
        return ctx.guard.summary(ctx.directory, at=at)

    with patch.object(focus, "_ticket", mapped), patch.object(focus, "summary", summary):
        result = focus.focus(ctx.batch, CODE, **(dict(section="local", field="round") if detail else {}))
        data = focus.encode(result)
    _require(result["ticket"] == "BOUND", "UNBOUND")
    if result["before_new_work"] != "STOP":
        _require(("summary" if detail else "signals") in result["local"], "FOCUS_DATA")
    (ctx.here / ("round.txt" if detail else "focus.txt")).write_text(str(len(data.encode("utf8"))), encoding="utf8")
    print(data)
    return 0


def _run(ctx, stage, args):
    from app.services.fund_exposure_common import now, read

    fund = ["--fund-code", CODE]
    run = ["--run-dir", str(ctx.directory), *fund]
    if stage == "start_check" and args == fund:
        return _start(ctx, args)
    if stage == "arm" and not args:
        _require(ctx.trial.exists() == ctx.ticket.exists() == (ctx.directory / "run.json").exists(), "ARM_ORDER")
        ctx.ticket.parent.mkdir(parents=True, exist_ok=True)
        options = SimpleNamespace(fund_code=CODE, thread_id=os.environ["CODEX_THREAD_ID"],
                                  run_dir=None, rerun_current_window=False)
        ctx.gate.arm(options, now(), ctx.directory.name, ctx.ticket)
        return 0
    if stage == "prediction" and args == ["--initialize-only", "--single-fund", CODE]:
        return _initialize(ctx)
    if stage == "gate" and args == ["--action", "check", *fund]:
        with patch.object(sys, "argv", ["fund_daily_gate", *args]):
            ctx.gate.main()
        return 0

    from app.services.fund_008888_sandbox_run import binding
    from app.services.fund_daily_commander import identity

    _, _, state = binding(ctx.trial)
    _require(state == read(ctx.directory / "run.json") and identity(state) == read(ctx.ticket)["identity"], "BATCH")
    if stage == "commander" and args == [*run, "--action", "status", "--details"]:
        from app.commands.fund_daily_check import read_supplement_work
        from app.services.fund_daily_commander import Commander

        at = now()
        audit = read_supplement_work(ctx.batch, state, at)
        snap = Commander(ctx.batch, state, at, audit=audit).snapshot()
        _require(snap["identity"] == identity(state) and len(snap["funds"]) == 1, "COMMANDER")
        print(json.dumps(snap, ensure_ascii=False, default=str))
        return 0 if snap["can_finish"] else 2
    if stage == "focus" and args in (run, [*run, "--section", "local", "--field", "round"]):
        return _focus(ctx, args != run)
    raise ValueError("DESKTOP_TRIAL_ARGS")


def main(argv):
    here = _paths(Path.cwd().parent)
    _require(Path.cwd() == here and argv[:2] == ["-B", "-m"] and len(argv) >= 3, "COMMAND")
    stage = argv[2].removeprefix("app.commands.fund_daily_")
    _require(stage != argv[2] and stage in {"start_check", "arm", "prediction", "gate", "commander", "focus"}, "STAGE")
    sys.path.insert(0, str(PROJECT))
    try:
        ctx = configure(here.parent, os.environ["FUND_TRIAL"])
        with (here / "log.txt").open("a", encoding="utf8") as stream:
            stream.write(stage + " ")
        return _run(ctx, stage, argv[3:])
    except Exception as exc:
        frames = [(Path(v.filename).name, v.lineno) for v in traceback.extract_tb(exc.__traceback__)[-6:]]
        reason = str(exc) if re.fullmatch(r"[A-Z][A-Z0-9_]{1,80}", str(exc)) else ""
        (here / f"error-{stage}.txt").write_text(f"{type(exc).__name__} {reason} {frames}", encoding="utf8")
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
