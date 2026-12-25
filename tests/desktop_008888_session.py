"""008888 第七阶段原会话演练。仅允许隔离根目录两个入口，记录本次真实单会话用量。"""

import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
import traceback
from contextlib import closing
from ctypes import wintypes as wt
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app.commands import fund_008888_pre_model as calendar
from app.integrations import tushare_access
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_auto_index import QUOTE_POLICY
from app.services.fund_008888_sandbox_identity import folder
from app.services.fund_exposure_common import PROJECT, now, read, save

MODEL, EFFORT = "gpt-6.3-astra", "xhigh"
DAY, CODE = str(now().date()), "008888"
WALL_DAY = DAY
PROJECTION = None
SIM = datetime.fromisoformat(DAY + "T00:32:42.032+08:00")
ROOT = PROJECT.parent
BASE = PROJECT / ".local-runs/daily-recovery/reports" / DAY
BIN = os.environ["CODEX_APP_RUNTIME_CLI_PATH"]
AUTO = Path(os.environ["CODEX_HOME"]) / "automations" / CODE / "automation.toml"
LAUNCH_STEPS = ["start_check", "arm", "prediction", "arm", "commander", "focus", "focus"]
SCRIPTS = ["daily-start.ps1", "daily-review.ps1", "AGENTS.md"]


def require(ok, msg):
    if not ok:
        raise ValueError("DESKTOP_" + msg)


def put(path, item):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def fingerprint(work):
    items = [
        Path(__file__),
        *(ROOT / name for name in SCRIPTS),
        *(work / name for name in (*SCRIPTS, "dev-env.ps1", "dev.ps1", "shim.ps1", ".trial-root")),
        ROOT / ".codex/hooks.json",
        AUTO,
        PROJECT / f".local-runs/daily-prediction-{WALL_DAY.replace('-', '')}-fund-008888/run.json",
        PROJECT / "app/core/service_version.py",
        PROJECT / "app/integrations/tushare_access.py",
        PROJECT / "app/integrations/fund_008888_public_quotes.py",
        PROJECT / "app/data/calendars/verified_extensions.json",
        PROJECT / "app/services/fund_f03_nav.py",
        PROJECT / "app/services/fund_f03_nav_source.py",
        PROJECT / "app/services/fund_ready_sources.py",
        PROJECT / "app/services/fund_f03_sources.py",
        PROJECT / "app/services/fund_close_recovery.py",
        PROJECT / ".local-runs/daily-recovery/funds/008888/armed.json",
        PROJECT / ".local-runs/daily-recovery/funds/008888/last-stop-check.json",
    ]
    if PROJECTION:
        original = PROJECT / f".local-runs/daily-prediction-{DAY.replace('-', '')}-fund-008888"
        if PROJECTION.get("mode") == "TODAY_DISPATCH":
            gate = PROJECT / ".local-runs/daily-recovery/funds/008888"
            items.extend((gate / "reports" / DAY / "execution-quality.json",
                          original / "fund-business/008888/business-status.json",
                          original / "fund-business/008888/joint-result.json",
                          original / "supplement-funds/008888.json", original / "commander-live-check.json"))
        else:
            require(not original.exists(), "FORMAL_BATCH_EXISTS")
        items.extend((Path(__file__).with_name("desktop_008888_clock.py"), work / "projection.json"))
        items.extend((PROJECT / "app/services").glob("simulation_dividend*.py"))
        items.extend((PROJECT / "app/services/simulation_market.py", PROJECT / "app/schemas/simulation_market.py",
                      PROJECT / "app/services/fund_prediction_outcome_calendar.py",
                      PROJECT / "app/services/simulation_recovery.py"))
        items.extend((PROJECT / "app/integrations").glob("fund_008888_eid_*.py"))
        items.extend((PROJECT / "app/data/calendars").glob("cn_a_share_*.json"))
    for sub in ("commands", "services"):
        items += [
            p
            for p in (PROJECT / "app" / sub).glob("*.py")
            if p.name.startswith(
                ("fund_008888_", "fund_daily_", "fund_ready_sources_receipts", "prediction_review_v2_publication")
            )
        ]
    def key(path):
        if path == AUTO:
            return "automation/008888"
        return ("trial/" + path.relative_to(work).as_posix() if path.is_relative_to(work)
                else "source/" + path.relative_to(ROOT).as_posix())

    return {key(p): hashlib.sha256(p.read_bytes()).hexdigest()
            if p.is_file() and p.resolve() == p else None for p in set(items)}


def _failure(label, details):
    reasons = [details.get(k) for k in ("cause", "guard", "error", "reason")]
    reasons.extend(details.get("blockers") or [])
    code = next((s for s in reasons if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_:,.-]{1,128}", s)),
                "DESKTOP_" + label.upper() + "_STOP")
    stage = details.get("stage") or details.get("step") or label
    return dict(command=label, stage=stage, reason=code, location=details.get("location"))


def _http(here):
    result = {}
    for path in here.glob("requests-*.json"):
        require(path.resolve() == path and path.stem in {"requests-initialize", "requests-prepare", "requests-submit"},
                "REQUEST_STAGE")
        data = json.loads(path.read_text("utf8"))
        require(data["blocked"] == {} and data["sent"].keys() <= {"daily"}
                and all(type(count) is int and count >= 0 for count in data["sent"].values()), "REQUEST_RESTRICTED")
        result[path.stem] = dict(sent=data["sent"], blocked={})
    return result


def allocation(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    open_file.restype = wt.HANDLE
    info = kernel.GetFileInformationByHandleEx
    info.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    info.restype = wt.BOOL
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    handle = open_file("\\\\?\\" + str(path), 128, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = ctypes.create_string_buffer(24)
        if not info(handle, 1, result, 24):
            raise ctypes.WinError(ctypes.get_last_error())
        return int.from_bytes(result.raw[:8], "little")
    finally:
        kernel.CloseHandle(handle)


def disk(roots):
    files = size = allocated = 0
    seen = set()
    for root in roots:
        if not root.exists():
            continue
        for base, _folders, names in os.walk(root, followlinks=False):
            for name in names:
                p = Path(base) / name
                try:
                    st = p.stat()
                    key = st.st_dev, st.st_ino
                    if key in seen:
                        continue
                    amount = allocation(p)
                    files += 1
                    size += st.st_size
                    allocated += amount
                    seen.add(key)
                except FileNotFoundError:
                    continue
    return dict(files=files, logical_bytes=size, allocated_bytes=allocated)


class Desktop:
    def __init__(self, trial):
        self.trial = trial
        self.root = folder(DAY, trial)
        self.work = PROJECT / ".test-tmp" / ("d" + DAY[-2:] + uuid4().hex[:7])
        self.home = self.work / "home"
        self.here = self.work / "03-python"
        self.out = BASE / ("session-" + trial)
        require(
            now().date() == SIM.date()
            and self.work.drive.upper() == "D:"
            and not self.root.exists()
            and not self.out.exists()
            and not self.work.exists(),
            "ISOLATED_NEW",
        )
        self.out.mkdir()
        self.here.mkdir(parents=True)
        if PROJECTION:
            put(self.work / "projection.json", dict(PROJECTION, trial=trial))
        (self.home / "sessions").mkdir(parents=True)
        (self.home / "sqlite").mkdir()
        self.records = []
        self.done = threading.Event()
        self.events = []
        self.last = 0
        self.counter = 0
        self.responses = set()
        self.parts = []
        self.seen = []
        self.jobs = []
        self.lock = threading.Lock()
        self.tool_lock = threading.Lock()
        self.first = now()
        self.turn = None
        self.tid = None
        self.calls = []
        self.failure = None
        self.audit = {}
        self.stages = []
        self.errors = []
        self.reply = None
        self.clock = time.monotonic()
        self.app = tomllib.loads(AUTO.read_text("utf8"))
        require(
            self.app["status"] == "ACTIVE"
            and self.app["id"] == CODE
            and self.app["model"] == MODEL
            and self.app["reasoning_effort"] == EFFORT
            and "REVIEW_ONCE" in self.app["prompt"],
            "APP",
        )
        self.copy_launch()
        self.initial = fingerprint(self.work)
        require(all(self.initial.values()) and all((self.work / name).read_bytes() == (ROOT / name).read_bytes()
                                                   for name in SCRIPTS), "ENTRY_COPY")
        self.roots = [self.work, self.out, self.root]
        self.start_disk = disk(self.roots)
        self.peak = dict(self.start_disk)
        self.samples = 0

    def mark(self, stage, **kw):
        row = dict(stage=stage, at=now().isoformat(), elapsed=round(time.monotonic() - self.clock, 3), **kw)
        if PROJECTION:
            row["wall_at"] = datetime.now(SIM.tzinfo).isoformat()
        self.events.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    def sample(self):
        while not self.done.wait(9):
            try:
                sample = disk(self.roots)
                self.peak = {k: max(v, self.peak[k]) for k, v in sample.items()}
                self.samples += 1
            except Exception:
                self.errors.append("DISK_SAMPLE")

    def copy_launch(self):
        for path in SCRIPTS:
            shutil.copyfile(ROOT / path, self.work / path)
        (self.work / ".trial-root").write_text("008888 isolated", encoding="utf8")
        (self.work / "dev-env.ps1").write_text(
            "$pythonExe = Join-Path $PSScriptRoot 'shim.ps1'\n", encoding="utf-8-sig"
        )
        (self.work / "dev.ps1").write_text(
            "param($Action,$FundCode)\nif ($Action -ne 'DailyArm' -or $FundCode -ne '008888') { exit 9 }\n"
            "& $pythonExe -B -m app.commands.fund_daily_arm\nexit $LASTEXITCODE\n",
            encoding="utf-8-sig",
        )
        app = PROJECT / "app/services"
        runner = f"'{Path(__file__).with_name('desktop_008888_clock.py')}' " if PROJECTION else ""
        shim = f"""$ErrorActionPreference='Stop'
if ($args[2] -eq 'app.commands.fund_daily_joint') {{
  if ($args[4] -eq 'submit') {{
    $input | & '{sys.executable}' -B -X utf8 {runner}'{app}/fund_008888_desktop_business.py' @args
  }} else {{
    & '{sys.executable}' -B -X utf8 {runner}'{app}/fund_008888_desktop_business.py' @args
  }}
}} else {{
  & '{sys.executable}' -B -X utf8 {runner}'{app}/fund_008888_desktop_start.py' @args
}}
exit $LASTEXITCODE
"""
        (self.work / "shim.ps1").write_text(shim, encoding="utf-8-sig")

    def check_stage(self, phase):
        require(fingerprint(self.work) == self.initial and self.work.resolve() == self.work
                and self.root == folder(DAY, self.trial), "FILES_CHANGED")
        require(QUOTE_POLICY == "LIVE_FREE_ONLY_V1" and tushare_access._FREE_APIS == {"daily"}, "QUOTE_POLICY")
        self.audit = _http(self.here)
        log = self.here / "log.txt"
        self.stages = log.read_text("utf8").split() if log.is_file() else []
        if phase == "new":
            require(not self.audit and not self.root.exists() and not self.stages
                    and not (self.here / ".local-runs").exists(), "ALREADY_STARTED")
            return
        if phase != "failed":
            expected = {"requests-initialize", "requests-prepare"}
            if phase == "completed":
                expected.add("requests-submit")
            require(self.audit.keys() == expected and self.stages == LAUNCH_STEPS, "STAGE_ORDER")
        batch = self.root / "batch"
        if phase != "failed" or (batch / "run.json").exists():
            state = read(batch / "run.json")
            require(state.get("quote_policy") == QUOTE_POLICY and state["sandbox_only"] and not state["formal"]
                    and not state["published"] and state["checked_at"][:10] == DAY, "BATCH_POLICY")
        report = batch / "live-quotes/report.json"
        if phase != "failed" or report.exists():
            prices = read(report)
            require(not prices.get("replayed") and not any(row.get("replay") for row in prices["rows"]),
                    "ARCHIVED_PRICE")
            if PROJECTION and phase in ("prepared", "completed"):
                from tests.desktop_008888_clock import check_live, match_firsts

                check_live(PROJECTION, prices, self.here, self.audit)
                match_firsts(PROJECTION, prices, report.parent)
        if phase == "prepared":
            require((self.root / "model-start.json").is_file()
                    and not any((self.root / n).exists() for n in
                                ("model-response.json", "desktop-review.json", "delivery.json", "validation.json")),
                    "NOT_PREPARED")
        elif phase == "completed":
            require(read(self.root / "validation.json")["passed"] is True and state["status"] == "CLOSED",
                    "NOT_COMPLETED")

    def send(self, obj):
        with self.lock:
            self.p.stdin.write((json.dumps(obj) + "\n").encode())
            self.p.stdin.flush()

    def rpc(self, i, name, **params):
        self.send(dict(method=name, params=params, **({"id": i} if i else {})))

    def trace(self, kind, **payload):
        with self.log.open("a", encoding="utf8") as f:
            f.write(json.dumps(dict(timestamp=now().isoformat(), type=kind, payload=payload)) + "\n")

    def registration(self, thread):
        self.tid = thread["id"]
        require(
            thread["ephemeral"] and thread["threadSource"] == "automation" and thread["source"] == "vscode", "THREAD"
        )
        self.log = self.home / "sessions" / ("rollout-" + self.tid + ".jsonl")
        self.trace("session_meta", id=self.tid, thread_source=thread["threadSource"])
        self.trace("turn_context", model=MODEL, effort=EFFORT)
        with closing(sqlite3.connect(self.home / "sqlite/codex.db")) as db:
            db.executescript(
                "CREATE TABLE automations(id,status); INSERT INTO automations VALUES('008888','ACTIVE'); "
                "CREATE TABLE automation_runs(automation_id,thread_id,created_at,source_cwd,status);"
            )
            db.execute(
                "INSERT INTO automation_runs VALUES(?,?,?,?,?)",
                (CODE, self.tid, int(SIM.timestamp() * 1000), str(self.work), "IN_PROGRESS"),
            )
            db.commit()
        with closing(sqlite3.connect(self.home / "state_5.sqlite")) as db:
            db.executescript(
                "CREATE TABLE threads(id,rollout_path,created_at,updated_at);"
                "CREATE TABLE thread_spawn_edges(parent_thread_id,child_thread_id);"
            )
            db.execute(
                "INSERT INTO threads VALUES(?,?,?,?)",
                (self.tid, str(self.log), int(SIM.timestamp()), int(now().timestamp()))
            )
            db.commit()
        calendar.ROOT = self.work
        action = calendar.decide(
            dict(session_id=self.tid, cwd=str(self.work), source="startup", hook_event_name="SessionStart"),
            home=self.home,
            at=SIM,
            gate=self.work / "calendar",
        )
        proof = read(self.work / "calendar" / (DAY + ".json"))
        require(
            action is None and proof["decision"] == "ALLOW" and proof["session_hash"] == digest(self.tid), "PRE_MODEL"
        )
        self.mark("calendar", decision=proof["decision"], session=digest(self.tid), origin=thread["source"])
        self.env = dict(
            os.environ,
            ISOLATED_IMPORT=str(PROJECT),
            CODEX_HOME=str(self.home),
            CODEX_THREAD_ID=self.tid,
            DISPATCH_EPOCH=str(self.first.timestamp()),
            SIMULATED_DISPATCH=SIM.isoformat(),
            FUND_TRIAL=self.trial,
            PYTHONPATH=str(self.here),
        )
        self.env.pop("CODEX_SESSION_ID", None)

    def native(self, params):
        require(params["threadId"] == self.tid and params["turnId"] == self.turn, "NATIVE_BINDING")
        response = digest(params["responseId"])
        require(response not in self.responses, "DUPLICATE_RESPONSE")
        self.responses.add(response)
        u = params["usage"]
        totals = {
            k: u[k] + sum(x["usage"][v] for x in self.records)
            for k, v in [
                ("inputTokens", "input_tokens"),
                ("cachedInputTokens", "cached_input_tokens"),
                ("outputTokens", "output_tokens"),
                ("totalTokens", "total_tokens"),
            ]
        }
        self.account(dict(threadId=self.tid, tokenUsage=dict(last=u, total=totals)), native=True)

    def account(self, params, native=False):
        require(params["threadId"] == self.tid, "METER_ID")
        use = params["tokenUsage"]
        fields = {
            "input_tokens": "inputTokens",
            "cached_input_tokens": "cachedInputTokens",
            "output_tokens": "outputTokens",
            "total_tokens": "totalTokens",
        }

        def convert(x):
            return {k: x[v] for k, v in fields.items()}

        usage, ttl = convert(use["last"]), convert(use["total"])
        if not native:
            if not ttl["total_tokens"] or self.counter == ttl["total_tokens"]:
                return
            matching = [r for r in self.records if r["cumulative"] == ttl["total_tokens"]]
            require(len(matching) == 1 and matching[0]["usage"] == usage, "NATIVE_MISMATCH")
            self.counter = ttl["total_tokens"]
            self.trace("event_msg", type="token_count", info=dict(total_token_usage=ttl, last_token_usage=usage))
            return
        require(all(ttl[k] == sum(x["usage"][k] for x in self.records) + usage[k] for k in fields), "CUMULATIVE")
        require(
            usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]
            and usage["input_tokens"] >= usage["cached_input_tokens"] >= 0,
            "USAGE",
        )
        self.last = ttl["total_tokens"]
        entry = dict(at=now().isoformat(), usage=usage, cumulative=self.last)
        self.records.append(entry)
        self.trace("token_usage_record", thread_id=self.tid, session_id=self.tid, usage=usage, thread_token_usage=ttl)
        put(self.work / "usage.json", dict(thread_id=self.tid, model=MODEL, effort=EFFORT, records=self.records))
        self.mark("usage", number=len(self.records), delta=usage["total_tokens"], used=self.last)

    def seconds_left(self):
        left = 7100 - (time.monotonic() - self.clock)
        if PROJECTION and PROJECTION.get("mode") != "TODAY_DISPATCH":
            from tests.desktop_008888_clock import remaining, wall

            left = min(left, remaining(SIM, wall()) - 80)
        return left

    def local(self, ev):
        req = ev["params"]
        ok = False
        label = "tool"
        acquired = self.tool_lock.acquire(blocking=False)
        try:
            require(acquired and self.failure is None and not self.errors, "NO_REDISPATCH")
            require(req["threadId"] == self.tid and req["tool"] == "fund_local", "TOOL")
            args = req["arguments"]
            cmd = args["cmd"].strip().replace("\r\n", "\n")
            ps = [shutil.which("pwsh.exe"), "-NoProfile", "-NonInteractive"]
            data = None
            if not self.calls and cmd == r".\daily-start.ps1 -FundCode 008888":
                label = "launch"
                self.check_stage("new")
                ps += ["-File", str(self.work / "daily-start.ps1"), "-FundCode", CODE]
            else:
                require(
                    self.calls == ["launch"]
                    and cmd.startswith("@'\n")
                    and cmd.endswith("\n'@ | .\\daily-review.ps1 -FundCode 008888"),
                    "REVIEW_COMMAND",
                )
                label = "submit"
                self.check_stage("prepared")
                line = cmd.split("\n")[1]
                require(
                    len(cmd.split("\n")) == 3
                    and len(line.encode("utf-16-le")) <= 54000
                    and isinstance(json.loads(line), dict),
                    "REVIEW_PAYLOAD",
                )
                data = line.encode("utf8")
                require(len(self.records) in (2, 3), "REVIEW_SEQUENCE")
                (self.work / "review-index.txt").write_text("3", encoding="utf8")
                ps += [
                    "-Command",
                    "[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false);"
                    "[Console]::In.ReadToEnd() | & .\\daily-review.ps1 -FundCode 008888",
                ]
            (self.work / f"timing-{label}.txt").write_text(now().isoformat(), encoding="utf8")
            self.calls.append(label)
            self.mark(label + "_start")
            if label == "submit":
                for _ in range(120):
                    if len(self.records) >= 3:
                        break
                    time.sleep(0.1)
                require(len(self.records) >= 3, "MISSING_REQUEST_USAGE")
            require(self.last < 300000 and self.seconds_left() > 0, "TIME_OR_TOKENS")
            run = subprocess.run(
                ps,
                input=data,
                capture_output=True,
                env=self.env,
                cwd=self.work,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=min(2000 if label == "launch" else 1600, self.seconds_left()),
            )
            content = run.stdout.decode("utf-8-sig").strip()
            obj = json.loads(content)
            require(isinstance(obj, dict) and len(content) < 100000, "OUTPUT")
            if label == "launch":
                good = obj.get("status") == "REVIEW_ONCE" and obj.get("before_new_work") == "SUBMIT_ONCE"
                if good:
                    self.parts = obj["review"]
                    require(isinstance(self.parts, list) and len(self.parts) > 1, "TRANSPORT")
            else:
                good = obj.get("status") == "AWAIT_STOP" and obj.get("passed") is True and obj.get("read_back") is True
            safe = {
                k: obj.get(k)
                for k in ("stage", "step", "status", "error", "cause", "guard", "reason",
                          "location", "passed", "blockers")
                if obj.get(k) is not None
            }
            self.mark(label + "_result", exit=run.returncode, chars=len(content), details=safe)
            if not good or run.returncode:
                self.failure = _failure(label, safe)
                self.errors.append(self.failure["reason"])
                if label == "submit" and not (self.root / "model-response.json").exists():
                    # 保留被拒的原始提交供离线检验，不得重交或用作下一轮判断。
                    (self.out / "rejected-review.json").write_bytes(data)
                self.check_stage("failed")
            else:
                require(obj.get("day") == DAY and obj.get("fund_code") == CODE, "RESPONSE_BINDING")
                self.check_stage("prepared" if label == "launch" else "completed")
            ok = True
        except Exception as exc:
            err = str(exc) if type(exc) is ValueError and str(exc).startswith("DESKTOP_") else type(exc).__name__
            self.failure = self.failure or _failure(label, {"reason": err})
            self.errors.append(err)
            self.mark("tool_error", reason=err, line=traceback.extract_tb(exc.__traceback__)[-1].lineno)
            content = json.dumps({"status": "STOP", "reason": err})
        finally:
            if acquired:
                self.tool_lock.release()
        self.send(dict(id=ev["id"], result=dict(success=ok, contentItems=[dict(type="inputText", text=content)])))

    def start(self):
        definition = dict(
            type="function",
            name="fund_local",
            deferLoading=False,
            description=(
                "Isolated transport for the two exact PowerShell invocations in this automation. "
                "It runs each to completion and returns the original script output. "
                "Use this as the exec_command fallback. No other commands."
            ),
            inputSchema=dict(
                type="object",
                properties=dict(
                    cmd=dict(type="string"), max_output_tokens=dict(type="integer"), yield_time_ms=dict(type="integer")
                ),
                required=["cmd"],
                additionalProperties=False,
            ),
        )
        cfg = {
            "features.code_mode": True,
            "features.code_mode_only": True,
            "features.shell_tool": False,
            "features.multi_agent": False,
            "project_root_markers": [".trial-root"],
            "web_search": "disabled",
        }
        self.rpc(
            2,
            "thread/start",
            cwd=str(self.work),
            model=MODEL,
            threadSource="automation",
            sessionStartSource="startup",
            approvalPolicy="never",
            sandbox="read-only",
            ephemeral=True,
            experimentalRawEvents=True,
            config=cfg,
            historyMode="paginated",
            dynamicTools=[definition],
            allowProviderModelFallback=False,
        )

    def handle(self, ev):
        m = ev.get("method")
        i = ev.get("id")
        p = ev.get("params", {})
        if "error" in ev:
            self.mark("rpc_error", code=ev["error"].get("code"), request=i)
            raise ValueError("DESKTOP_RPC")
        if m == "item/tool/call":
            proc = threading.Thread(target=self.local, args=(ev,), daemon=True)
            self.jobs.append(proc)
            proc.start()
        elif i == 1:
            self.rpc(None, "initialized")
            self.start()
        elif i == 2:
            res = ev["result"]
            require(res["model"] == MODEL, "MODEL")
            self.registration(res["thread"])
            head = (
                f"Automation: {self.app['name']}\nAutomation ID: 008888\n"
                "Automation memory: isolated\nLast run: isolated\n\n"
            )
            self.rpc(
                3,
                "turn/start",
                threadId=self.tid,
                input=[],
                turnTrigger="automation_cron_scheduled",
                effort=EFFORT,
                model=MODEL,
                toolOutput=dict(
                    name="automation_update", namespace="codex_app", output=head + self.app["prompt"], retain=True
                ),
            )
        elif m == "turn/started":
            require(not self.turn and p["threadId"] == self.tid, "ONE_TURN")
            self.turn = p["turn"]["id"]
            self.mark("one_turn", turn_hash=digest(self.turn))
        elif m == "rawResponseItem/completed":
            item = p["item"]
            if item.get("type") in ("function_call", "custom_tool_call"):
                self.trace("response_item", type=item["type"], name=item.get("name"))
                self.mark("assistant_tool", name=item.get("name"))
            if (
                item.get("type") in ("function_call_output", "custom_tool_call_output")
                and item.get("name") != "automation_update"
            ):
                raw = str(item.get("output", ""))
                truncated = bool("Warning: truncated output" in raw or re.search(r"…[0-9]+ tokens truncated…", raw))
                if truncated:
                    self.errors.append("INCOMPLETE_TOOL_RESPONSE")
                for part in self.parts:
                    if part in raw:
                        self.seen.append(digest(part))
                self.mark(
                    "tool_response",
                    chars=len(raw),
                    error="Script failed" in raw,
                    truncated=truncated,
                )
        elif m == "rawResponse/completed":
            self.native(p)
        elif m == "thread/tokenUsage/updated":
            self.account(p)
        elif m == "item/completed" and p["item"]["type"] == "agentMessage":
            self.reply = p["item"]["text"]
        elif m == "error":
            self.mark("host_error", retry=bool(p.get("willRetry")))
        elif m == "turn/completed":
            require(self.turn == p["turn"]["id"], "TURN_ID")
            self.mark("turn_completed", status=p["turn"]["status"], confirmed=self.counter)
            self.ended = now()
            require(p["turn"]["status"] == "completed", "TURN_STATUS")
            return True
        elif i is not None and "method" in ev:
            self.send(dict(id=i, error=dict(code=-32601, message="No additional actions in trial")))
        return False

    def run(self):
        self.check_stage("new")
        require(self.seconds_left() > 0, "STOP_BEFORE_ORIGINAL")
        self.mark("dispatch", trial=self.trial, work=self.work.name, code_hash=digest(self.initial),
                  quote_policy=QUOTE_POLICY)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_TOOL_CALL_ID")
        }
        self.p = subprocess.Popen(
            [BIN, "app-server"],
            cwd=self.work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        stamp = threading.Timer(self.seconds_left() + 80, lambda: self.p.terminate())
        stamp.start()
        monitor = threading.Thread(target=self.sample, daemon=True)
        monitor.start()
        proof = None
        try:
            self.rpc(
                1,
                "initialize",
                clientInfo=dict(name="fund_daily_audit", title="008888 isolated desktop", version="1"),
                capabilities=dict(experimentalApi=True),
            )
            for line in self.p.stdout:
                if self.handle(json.loads(line)):
                    break
            else:
                raise ValueError("DESKTOP_DISCONNECTED")
            for task in self.jobs:
                task.join(timeout=5)
            require(all(not t.is_alive() for t in self.jobs), "TOOL_STILL_RUNNING")
            proof = self.stop()
        except Exception as e:
            reason = str(e) if re.fullmatch(r"[A-Z0-9_]{1,105}", str(e)) else type(e).__name__
            self.errors.append(reason)
            self.mark(
                "blocked",
                reason=reason,
                frames=[[Path(f.filename).name, f.lineno] for f in traceback.extract_tb(e.__traceback__)[-5:]],
            )
        finally:
            stamp.cancel()
            if self.p.poll() is None:
                self.p.terminate()
            self.p.wait(timeout=15)
            self.done.set()
            monitor.join(timeout=5)
            self.finish(proof)
        return int(bool(self.errors))

    def stop(self):
        from app.services.fund_008888_sandbox_stop import verify_desktop_stop

        require(self.counter == self.last > 0 and len(self.records) == len(self.responses), "METER")
        if not self.failure:
            require(self.reply and self.calls == ["launch", "submit"] and not self.errors, "SESSION_SEQUENCE")
            require(self.parts and sorted(self.seen) == sorted(map(digest, self.parts)), "TRANSPORT_READBACK")
        self.check_stage("failed" if self.failure else "completed")
        proof = verify_desktop_stop(self.root, self.work, thread_id=self.tid, turn_id=self.turn, at=self.ended,
                                    records=self.records, confirmed=self.counter, failure=self.failure)
        path = (self.root if self.root.is_dir() else self.out) / "stop-check.json"
        require(path.resolve() == path and not path.exists(), "STOP_PATH")
        save(path, proof, share_materials=False)
        require(read(path) == proof and proof["accepted"] is (self.failure is None)
                and proof["continuation_sent"] is False and proof["token_total"] == self.counter
                and proof["events"] == len(self.records), "STOP_GATE")
        self.mark("stop_check", accepted=proof["accepted"], status=proof["stop"], tokens=proof["token_total"],
                  phase=proof.get("receipt_phase"), failure=self.failure)
        return proof

    def finish(self, proof):
        final = fingerprint(self.work)
        different = sorted(k for k in set(self.initial) | set(final) if self.initial.get(k) != final.get(k))
        if different:
            self.errors.append("FILES_CHANGED")
        sample = disk(self.roots)
        self.peak = {k: max(v, self.peak[k]) for k, v in sample.items()}
        elapsed = round(time.monotonic() - self.clock, 3)
        print("END", elapsed, "seconds", self.last, "tokens", self.errors, "differences", different[:10], flush=True)
        result = dict(
            formal=False,
            published_online=False,
            trial=self.trial,
            orders=0,
            started=self.first.isoformat(),
            total_seconds=elapsed,
            day=DAY,
            cutoff=DAY + "T00:30:00+08:00",
            simulated_dispatch=SIM.isoformat(),
            passed=not self.errors and not self.failure and bool(proof and proof.get("accepted")
                                                               and proof.get("read_back")),
            errors=self.errors,
            failure=self.failure,
            stages=self.stages,
            quote_policy=QUOTE_POLICY,
            trigger="automation_cron_scheduled",
            transport="Codex app-server / single ephemeral thread / code_mode",
            inputs_hash=digest(self.initial),
            changed_files=different,
            tushare_http=self.audit,
            automation_prompt=digest(self.app["prompt"]),
            model=MODEL,
            reasoning_effort=EFFORT,
            extra_model_sessions=0,
            thread_hash=digest(self.tid),
            events=self.events,
            records=self.records,
            expected_parts=list(map(digest, self.parts)),
            returned_parts=self.seen,
            totals=self.last or None,
            confirmed=self.counter or None,
            stop=proof,
            final_message=self.reply[:640] if self.reply else None,
            project_start=self.start_disk,
            project_end=sample,
            project_peak=self.peak,
            samples=self.samples,
            delta={k: sample[k] - self.start_disk[k] for k in sample},
            trial_files=disk([self.root]),
            workspace_files=disk([self.work]),
        )
        if PROJECTION:
            result["projection"] = PROJECTION
            result["wall_finished_at"] = datetime.now(SIM.tzinfo).isoformat()
            result["elapsed_seconds"] = elapsed
            waited = self.here / "waited.txt"
            result["pre_arm_wait_seconds"] = float(waited.read_text("utf8")) if waited.is_file() else 0
            log = self.here / "wire.jsonl"
            if log.is_file():
                result["wire"] = [json.loads(row) for row in log.read_text("utf8").splitlines()]
        save(self.out / "measurement.json", result, share_materials=False)
        require(read(self.out / "measurement.json") == result, "READBACK")


def original_dispatch(ticket, report, stop, current):
    """只读已结束的今日原派发时刻。绝不复用其票据、判断或网络回包。"""
    dispatch = report["dispatch_audit"]["current"]
    day = current.date().isoformat()
    require(ticket["fund_code"] == report["fund_code"] == dispatch["fund_code"] == CODE
            and ticket["day"] == report["day"] == dispatch["day"] == day and ticket["enabled"] is False
            and not ticket.get("independent_rerun") and not report.get("independent_rerun")
            and report["phase"] == "STOP" and report["armed_at"] == ticket["armed_at"]
            and report["stop_invocation_id"] == stop["invocation_id"] and ticket["thread_id"] == stop["thread_id"]
            and report["stop_status"] == stop["status"] and dispatch["thread_matched"] is True
            and dispatch["dispatch_count"] == 1 and dispatch["status"] == "DISPATCHED", "ORIGINAL_NOT_STOPPED")
    sent = datetime.fromisoformat(dispatch["dispatched_at"])
    due = current.replace(hour=0, minute=30, second=0, microsecond=0)
    require(sent.utcoffset() == due.utcoffset() and sent.date() == due.date() and sent.hour == 0
            and report["planned_at"] == due.isoformat() and max(sent, due) <= datetime.fromisoformat(ticket["armed_at"])
            <= datetime.fromisoformat(stop["checked_at"]) < current, "ORIGINAL_CLOCK")
    return sent


def today_dispatch():
    """只复现启动器的提前唤醒。新业务、实收时间和 HTTP 请求全用白天真实时间。"""
    global SIM, PROJECTION
    from app.core.service_version import verify_running_services
    from app.services import fund_008888_preflight as preflight
    from app.services import fund_close_recovery as close
    from app.services.fund_008888_schedule import research_day

    gate = PROJECT / ".local-runs/daily-recovery/funds/008888"
    at = now()
    report = read(gate / "reports" / DAY / "execution-quality.json")
    SIM = original_dispatch(read(gate / "armed.json"), report, read(gate / "last-stop-check.json"), at)
    cutoff = datetime.fromisoformat(report["planned_at"])
    require(research_day(at.date())[0] == "TRADING_DAY" and at.hour < 17, "DAYTIME")
    owner, held = close._position()
    require(held, "NO_HOLDING")
    day = datetime.fromisoformat(close.exchange.required_session(cutoff)).date()
    quotes = preflight._quotes(day, at, owner, close.ROOT)
    require(quotes["status"] == "FIRST_RECEIPTS" and not quotes["missing"]
            and len(quotes["receipts"]) == 14 and set(quotes["receipts"]) == set(quotes["expected"]),
            "FIRST_RECEIPTS")
    ledger = preflight._ledger(owner, at)
    require(not ledger["issue"] and ledger["nav_date"] == str(day), "PENDING_LEDGER")
    checked = dict(quotes=quotes, ledger=ledger, cutoff=cutoff.isoformat(), services=verify_running_services())
    PROJECTION = dict(mode="TODAY_DISPATCH", wall_anchor=now().isoformat(), dispatch=SIM.isoformat(),
                      shift_seconds=0, preflight=checked, simulated_clock=False, actual_first_receipts=True)


def next_cutoff():
    """先实查真实首收。只有隔离演练可以把派发时钟推到下一次凌晨。"""
    global DAY, WALL_DAY, BASE, SIM, PROJECTION
    from app.services import fund_008888_preflight as preflight
    from tests import desktop_008888_clock as clock

    checked = clock.wall()
    SIM = clock.next_dispatch(checked)
    report = preflight.inspect(checked)
    anchor = clock.wall()
    require(report.get("checked_at") == checked.isoformat() and checked <= anchor, "PREFLIGHT_TIME")
    clock.admit(report, anchor, SIM)
    DAY = str(SIM.date())
    WALL_DAY = str(SIM.date() - timedelta(days=1))
    require(not (PROJECT / f".local-runs/daily-prediction-{DAY.replace('-', '')}-fund-008888").exists(),
            "FORMAL_BATCH_EXISTS")
    BASE = BASE.parent / DAY
    BASE.mkdir(exist_ok=True)
    shift = clock.bind(anchor, SIM)
    PROJECTION = dict(wall_anchor=anchor.isoformat(), dispatch=SIM.isoformat(), shift_seconds=shift.total_seconds(),
                      preflight=report, simulated_clock=True, actual_first_receipts=True)


if __name__ == "__main__":
    require(len(sys.argv) == 2 or sys.argv[2:] in (["--next-cutoff"], ["--today-dispatch"]), "ARGUMENTS")
    if len(sys.argv) == 3:
        today_dispatch() if sys.argv[2] == "--today-dispatch" else next_cutoff()
    raise SystemExit(Desktop(sys.argv[1]).run())
