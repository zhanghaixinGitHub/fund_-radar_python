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
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from app.commands import fund_008888_pre_model as calendar
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import folder
from app.services.fund_exposure_common import PROJECT, now, read, save

MODEL, EFFORT = "gpt-6.3-astra", "xhigh"
DAY, CODE = "2026-12-23", "008888"
SIM = datetime.fromisoformat(DAY + "T00:28:06.738+08:00")
ROOT = PROJECT.parent
BASE = PROJECT / ".local-runs/daily-recovery/reports" / DAY
BIN = os.environ["CODEX_APP_RUNTIME_CLI_PATH"]
AUTO = Path(os.environ["CODEX_HOME"]) / "automations" / CODE / "automation.toml"


def require(ok, msg):
    if not ok:
        raise ValueError("DESKTOP_" + msg)


def put(path, item):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def fingerprint():
    items = [
        ROOT / "daily-start.ps1",
        ROOT / "daily-review.ps1",
        ROOT / ".codex/hooks.json",
        AUTO,
        PROJECT / ".local-runs/daily-prediction-20261223-fund-008888/run.json",
        PROJECT / ".local-runs/daily-recovery/funds/008888/armed.json",
        PROJECT / ".local-runs/daily-recovery/funds/008888/last-stop-check.json",
    ]
    for sub in ("commands", "services"):
        items += [
            p
            for p in (PROJECT / "app" / sub).glob("*.py")
            if p.name.startswith(
                ("fund_008888_", "fund_daily_", "fund_ready_sources_receipts", "prediction_review_v2_publication")
            )
        ]
    return {p.name + ":" + p.parent.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in items}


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
        self.work = PROJECT / ".test-tmp" / ("d23" + uuid4().hex[:7])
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
        self.first = now()
        self.turn = None
        self.tid = None
        self.calls = []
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
        self.initial = fingerprint()
        self.roots = [self.work, self.out, self.root]
        self.start_disk = disk(self.roots)
        self.peak = dict(self.start_disk)
        self.samples = 0

    def mark(self, stage, **kw):
        row = dict(stage=stage, at=now().isoformat(), elapsed=round(time.monotonic() - self.clock, 3), **kw)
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
        for path in ["daily-start.ps1", "daily-review.ps1", "AGENTS.md"]:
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
        shim = f"""$ErrorActionPreference='Stop'
if ($args[2] -eq 'app.commands.fund_daily_joint') {{
  if ($args[4] -eq 'submit') {{
    $input | & '{sys.executable}' -B -X utf8 '{app}/fund_008888_desktop_business.py' @args
  }} else {{
    & '{sys.executable}' -B -X utf8 '{app}/fund_008888_desktop_business.py' @args
  }}
}} else {{
  & '{sys.executable}' -B -X utf8 '{app}/fund_008888_desktop_start.py' @args
}}
exit $LASTEXITCODE
"""
        (self.work / "shim.ps1").write_text(shim, encoding="utf-8-sig")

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
                "INSERT INTO threads VALUES(?,?,?,?)", (self.tid, str(self.log), int(SIM.timestamp()), int(time.time()))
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

    def local(self, ev):
        req = ev["params"]
        ok = False
        try:
            require(req["threadId"] == self.tid and req["tool"] == "fund_local", "TOOL")
            args = req["arguments"]
            cmd = args["cmd"].strip().replace("\r\n", "\n")
            ps = [shutil.which("pwsh.exe"), "-NoProfile", "-NonInteractive"]
            data = None
            if not self.calls and cmd == r".\daily-start.ps1 -FundCode 008888":
                label = "launch"
                ps += ["-File", str(self.work / "daily-start.ps1"), "-FundCode", CODE]
            else:
                require(
                    self.calls == ["launch"]
                    and cmd.startswith("@'\n")
                    and cmd.endswith("\n'@ | .\\daily-review.ps1 -FundCode 008888"),
                    "REVIEW_COMMAND",
                )
                label = "submit"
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
            require(self.last < 300000 and (time.monotonic() - self.clock) < 7100, "TIME_OR_TOKENS")
            run = subprocess.run(
                ps,
                input=data,
                capture_output=True,
                env=self.env,
                cwd=self.work,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=min(2000 if label == "launch" else 1600, 7100 - (time.monotonic() - self.clock)),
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
                for k in ("stage", "status", "error", "reason", "location", "passed", "blockers")
                if obj.get(k) is not None
            }
            self.mark(label + "_result", exit=run.returncode, chars=len(content), details=safe)
            if not good or run.returncode:
                self.errors.append("INCOMPLETE_" + label)
                if label == "submit" and not (self.root / "model-response.json").exists():
                    # 保留被拒的原始提交供离线检验，不得重交或用作下一轮判断。
                    (self.out / "rejected-review.json").write_bytes(data)
            ok = True
        except Exception as exc:
            err = str(exc) if type(exc) is ValueError and str(exc).startswith("DESKTOP_") else type(exc).__name__
            self.errors.append(err)
            self.mark("tool_error", reason=err, line=traceback.extract_tb(exc.__traceback__)[-1].lineno)
            content = json.dumps({"status": "STOP", "reason": err})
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
        self.mark("dispatch", trial=self.trial, work=self.work.name)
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
        stamp = threading.Timer(7180, lambda: self.p.terminate())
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
            require(self.reply and self.counter == self.last > 0 and len(self.records) == len(self.responses), "METER")
            blocked = self.errors == ["INCOMPLETE_submit"] and (self.root / "validation.json").is_file()
            require(
                self.calls == ["launch", "submit"] and (blocked or not self.errors) and self.last < 300000, "INCOMPLETE"
            )
            require(self.parts and sorted(self.seen) == sorted(map(digest, self.parts)), "TRANSPORT_READBACK")
            from app.services.fund_008888_sandbox_stop import verify_stop

            proof = verify_stop(self.root)
            save(self.root / "stop-check.json", proof, share_materials=False)
            self.mark("stop_check", accepted=proof["accepted"], status=proof["stop"])
            require(proof["accepted"] is (not blocked) and proof["read_back"], "STOP_GATE")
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

    def finish(self, proof):
        final = fingerprint()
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
            passed=not self.errors and bool(proof and proof.get("accepted")),
            errors=self.errors,
            trigger="automation_cron_scheduled",
            transport="Codex app-server / single ephemeral thread / code_mode",
            inputs_hash=digest(self.initial),
            changed_files=different,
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
        save(self.out / "measurement.json", result, share_materials=False)
        require(read(self.out / "measurement.json") == result, "READBACK")


if __name__ == "__main__":
    raise SystemExit(Desktop(sys.argv[1]).run())
