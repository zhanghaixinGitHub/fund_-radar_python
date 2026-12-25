"""当日隔离交付适配器。仅接收当前桌面会话已经提交的一次联合审阅。"""

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.commands import fund_daily_joint as command
from app.services import fund_008888_desktop_start as start
from app.services import fund_008888_joint as joint
from app.services import fund_008888_rehearsal_model as model
from app.services import fund_008888_sandbox_run as flow
from app.services import fund_008888_sandbox_terms as terms
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import require
from app.services.fund_daily_commander import identity
from app.services.fund_exposure_common import now, read

PROVIDER = "codex_app_server"


def _native(path, limit=65536):
    require(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1
            and 0 < path.stat().st_size <= limit, "DESKTOP_INPUT")
    return path.read_text(encoding="utf-8-sig").strip()


def _usage(work, ticket, guard):
    """仅复制计数和本次会话摘要。高一笔可能是等待工具的开销，不得算在审阅名下。"""
    for _ in range(2):
        raw = json.loads(_native(work / "usage.json"), object_pairs_hook=joint._pairs)
        records = raw["records"]
        info = guard()
        if isinstance(records, list) and records and info["events"] == len(records):
            break
    index = work / "review-index.txt"
    require(raw["thread_id"] == os.environ["CODEX_THREAD_ID"] == ticket["thread_id"]
            and raw["model"] == model.MODEL and raw["effort"] == model.EFFORT
            and isinstance(records, list) and records and (len(records) == 3 or index.is_file()), "DESKTOP_SOURCE")
    number = int(_native(index, 16)) if index.is_file() else 3
    require(info.get("delivery_allowed") is True and info["meter"] == "OBSERVED" and not info["stop_new_work"]
            and info["events"] == len(records) and info["total_tokens"] == records[-1]["cumulative"],
            "DESKTOP_METER")
    return dict(session_hash=digest(ticket["thread_id"]), model=raw["model"], effort=raw["effort"],
                dispatch_epoch=float(os.environ["DISPATCH_EPOCH"]), review_index=number, records=records,
                observed_at=now().isoformat(), events=info["events"], total_tokens=info["total_tokens"])


def _review_event(meter, marker):
    records, index = meter["records"], meter["review_index"]
    require(meter["session_hash"] == marker["session_hash"] and meter["model"] == model.MODEL
            and meter["effort"] == model.EFFORT and type(index) is int and 1 <= index <= len(records)
            and meter["events"] == len(records), "DESKTOP_SESSION")
    last = datetime.fromtimestamp(meter["dispatch_epoch"], UTC)
    checked = datetime.fromisoformat(meter["observed_at"])
    total = 0
    for row in records:
        at = datetime.fromisoformat(row["at"])
        counts = model._meter(row["usage"])
        total += counts["total_tokens"]
        require(last <= at <= checked and type(row["cumulative"]) is int and row["cumulative"] == total
                and row["usage"]["total_tokens"] == counts["total_tokens"], "DESKTOP_COUNTER")
        last = at
    require(total == meter["total_tokens"] and total < flow.LIMIT and checked <= now(), "DESKTOP_TOTAL")
    selected = records[index - 1]
    require(datetime.fromisoformat(marker["started_at"]) <= datetime.fromisoformat(selected["at"]), "DESKTOP_TIME")
    return selected


def _response(root, receipt, context, marker, evidence, answer):
    """独立读回时以同一封存输入、提交凭据、会话和真实审阅序号重算响应。"""
    submitted = evidence["submission"]
    meter = evidence["usage"]
    request = digest(joint.question(context))
    packet = dict(binding=marker["binding"], context=context, question_hash=request)
    require(receipt["formal"] is False and receipt["trial"] == root.name == marker["trial"]
            and receipt["fund_code"] == start.CODE and receipt["day"] == str(start.DAY)
            and marker["provider"] == PROVIDER and marker["start_hash"] == digest(receipt)
            and marker["job_id"] == receipt["job_id"] and marker["request"] == request
            and marker["batch"] == context["batch"] == answer["batch"]
            and marker["binding"] == submitted["binding"] and submitted["packet_hash"] == digest(packet)
            and submitted["answer_hash"] == digest(answer) and evidence["marker_hash"] == digest(marker),
            "DESKTOP_ANSWER")
    record = _review_event(meter, marker)
    began, ended = datetime.fromisoformat(marker["started_at"]), datetime.fromisoformat(record["at"])
    require(datetime.fromisoformat(receipt["started_at"]) <= began <= datetime.fromisoformat(submitted["at"])
            <= datetime.fromisoformat(meter["observed_at"]) and ended < flow.deadline(receipt), "DESKTOP_ORDER")
    return dict(provider=PROVIDER, requested_model=model.MODEL, reasoning_effort=model.EFFORT,
                model_hash=digest(context), request_digest=request, answer=answer, usage=model._meter(record["usage"]),
                started_at=marker["started_at"], ended_at=record["at"],
                seconds=round((ended - began).total_seconds(), 3),
                session_hash=marker["session_hash"], review_index=meter["review_index"], evidence_hash=digest(evidence))


def verify_response(root, receipt, context, marker, result):
    evidence = flow._load(root, "desktop-review.json")
    require(result == _response(root, receipt, context, marker, evidence, result["answer"]), "DESKTOP_READBACK")


class Backend:
    def __init__(self, ctx):
        self.ctx = ctx

    def _bound(self, directory):
        ctx = self.ctx
        ticket = read(ctx.ticket)
        receipt, _, state = flow.binding(ctx.trial)
        require(directory == ctx.directory and state == read(directory / "run.json")
                and ticket["thread_id"] == os.environ["CODEX_THREAD_ID"] and ticket["identity"] == identity(state)
                and state["sandbox_only"] and not state["formal"], "DESKTOP_BINDING")
        return receipt, state, ticket

    def prepare(self, directory, guard):
        root, batch = self.ctx.trial, self.ctx.batch
        receipt, state, ticket = self._bound(directory)
        require(not any((root / file).exists() for file in (
            "model-start.json", "model-response.json", "model-failure.json", "desktop-review.json",
            "review-input.json", "delivery.json", "validation.json")), "DESKTOP_REUSED")

        def collect():
            info = guard()
            require(not info.get("supplement_closed") and info.get("supplement_allowed") is not False,
                    "SUPPLEMENT_CLOSED")
            flow.guard(receipt, supplement=True)

        collect()
        terms.collect(batch, state, guard=collect)
        terms.collect_help(batch, state, guard=collect)
        guard()
        flow._current_position(batch, state)
        _, _, _, context = flow.strict(root, create=True)
        guard()
        marker = dict(provider=PROVIDER, trial=root.name, job_id=receipt["job_id"], start_hash=digest(receipt),
                      binding=joint._binding(ticket), batch=context["batch"], session_hash=digest(ticket["thread_id"]),
                      request=digest(joint.question(context)), started_at=now().isoformat())
        flow._record(root / "model-start.json", marker)
        return context

    def submit(self, directory, context, answer, guard):
        root = self.ctx.trial
        receipt, state, ticket = self._bound(directory)
        marker = flow._load(root, "model-start.json")
        require(marker["binding"] == joint._binding(ticket)
                and flow._load(root, "review-input.json")["context"] == context
                and not any((root / name).exists() for name in (
                    "desktop-review.json", "model-response.json", "model-failure.json", "delivery.json",
                    "validation.json")), "DESKTOP_SUBMISSION")
        evidence = dict(submission=read(joint._file(directory, "submission")), marker_hash=digest(marker),
                        usage=_usage(self.ctx.here.parent, ticket, guard))
        result = _response(root, receipt, context, marker, evidence, answer)
        flow._current_position(self.ctx.batch, state)
        guard()
        flow._record(root / "desktop-review.json", evidence)
        flow._record(root / "model-response.json", result)
        original = flow.guard

        def check(launch, *, supplement=False):
            original(launch, supplement=supplement)
            guard()

        # 已交回的唯一审阅只可读回。即使隔离文件中途丢失，也不能退回另起模型的旧演练入口。
        with (patch.object(flow, "guard", check),
              patch.object(model, "run_model", side_effect=ValueError("FRESH_DESKTOP_NO_SECOND_MODEL"))):
            validation = flow.finish(root, create=True)
        guard()
        steps = flow._load(root, "delivery.json")["steps"]
        score = dict(score=steps["rating"].get("score"), as_of=steps["rating"].get("month"), formal=False)
        advice = dict(formal=False, decision=steps["advice"].get("decision"),
                      status=steps["advice"].get("advice_state"))
        return dict(passed=validation["passed"], read_back=validation["read_back"], blockers=validation["blockers"],
                    periods=validation["periods"], score=score, advice=advice)


def execute(action):
    work = Path.cwd().parent
    ctx = start.configure(work, os.environ["FUND_TRIAL"])
    require(Path.cwd() == ctx.here, "DESKTOP_CWD")
    _, at = ctx.check._scheduled_session(start.CODE)
    require(at.date() == start.DAY and start.DAY >= ctx.check.JOINT_FROM, "DESKTOP_DAY")
    if action == "submit":
        ctx.check.verify_running_services()
    line = command.answer_line() if action == "submit" else None
    with start.audit_tushare(ctx.here, action):
        return command.run(ctx.directory, action, Backend(ctx), line)


def main(argv):
    require(argv[:3] == ["-B", "-m", "app.commands.fund_daily_joint"], "DESKTOP_COMMAND")
    with patch.object(sys, "argv", argv[2:]):
        return command.main(execute)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
