"""只用临时目录和内存中的审阅样本，验证一次性交接与原命令的停止条件。"""

import json
import shutil
import subprocess
import sys
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.commands import fund_daily_joint as command
from app.services import fund_008888_joint as joint
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import read, save

DAY = "2026-12-24"
CUTOFF = DAY + "T00:30:00+08:00"
TEXT = "样本覆盖仍有局限，需要结合另一份原件逐项核对。"


def _period(horizon):
    def factor(key, follow):
        return ["OPERATING", key, follow, "影响范围" + TEXT, "传导过程" + TEXT, "影响路径" + TEXT,
                "失效条件" + TEXT, "CHANGED", "变化依据" + TEXT, "定价情况" + TEXT, "PARTIAL", "披露口径" + TEXT]

    row = dict(decision="UP", confidence="LOW", summary=horizon + TEXT, main=factor("a", "b"),
               counter=factor("b", "a"), checks={"scope": ["a", "LOWER", "现有依据" + TEXT, "后续验证" + TEXT]},
               topics={k: ["a", k + TEXT] for k in ("risk", "breadth", "operations", "flows")},
               gaps={"sample": ["b", "缺口条件" + TEXT, "WEAKER", "影响依据" + TEXT]},
               counter_scope=TEXT, tradeoff=TEXT, sensitivity=TEXT, change=TEXT, cross=TEXT, window_reason=TEXT,
               limitation=TEXT)
    if horizon == "M6_V1":
        row["scenarios"] = {k: ["b", k + TEXT, "路径" + TEXT, "验证" + TEXT]
                            for k in ("BASE", "FAVORABLE", "ADVERSE")}
    return row


@pytest.fixture
def sample(tmp_path, monkeypatch):
    context = dict(batch=digest("new"), cutoff=CUTOFF, gaps={"sample": TEXT},
                   evidence={key: dict(title=key, kind="REPORT", published="2026-12-23", text=TEXT,
                                       ref="private-document-" + key) for key in ("a", "b")},
                   periods={h: dict(allowed_drivers=["OPERATING"], checks={"scope": TEXT}) for h in PERIODS},
                   measures=dict(breadth=dict(observed=2), top_ten={}), input_layout="TABLE_V1")
    answer = dict(batch=context["batch"], classification=TEXT, periods={h: _period(h) for h in PERIODS},
                  advice={k: dict(status="NOT_CONFIRMED", assessment=TEXT) for k in ("market", "operations")})
    ticket = dict(day=DAY, armed_at=CUTOFF, run_dir=str(tmp_path), thread_id="isolated", work_guard="fixture",
                  identity=dict(scope=["008888"], job_id="new"), token_reserve=command.guard.WAIT_POLICY)
    result = dict(passed=True, read_back=True, blockers=[], score={"kind": "估算分"}, periods=list(PERIODS),
                  advice={"status": "QUALIFIED"}, private="internal-only")
    calls = []

    def prepare(directory, guard):
        guard()
        calls.append("prepare")
        return context

    def submit(directory, current, decoded, guard):
        guard()
        assert directory == tmp_path and current == context and decoded == joint.decode(context, canonical(answer))
        calls.append("submit")
        return result

    @contextmanager
    def scope(directory, line, *, at):
        assert directory == tmp_path and line == canonical(answer) and at.tzinfo
        calls.append("enter")
        try:
            yield
        finally:
            calls.append("leave")

    allowed = dict(meter="OBSERVED", stop_new_work=False)
    monkeypatch.setattr(command.budget, "_check_binding", lambda path, at, code: ticket if code == "008888" else {})
    monkeypatch.setattr(command.guard, "before_work", lambda path, at, action: allowed if action == "check" else {})
    monkeypatch.setattr(command.guard, "delivery_scope", scope)
    monkeypatch.setattr(command.guard, "delivery_check", lambda path, at: allowed)
    backend = SimpleNamespace(prepare=prepare, submit=submit)

    def run(action="submit"):
        return command.run(tmp_path, action, backend, canonical(answer) if action == "submit" else None)

    return SimpleNamespace(context=context, answer=answer, ticket=ticket, path=tmp_path, result=result,
                           calls=calls, backend=backend, run=run)


@pytest.mark.parametrize("symbol", ["000300_SH", "000905_SH", "980017_SZ", "159995_SZ", "600001_SH", "OTHER"])
def test_only_current_public_close_gaps_pause_the_bound_ticket(sample, monkeypatch, symbol):
    from app.services.fund_008888_auto_index import QUOTE_POLICY
    from app.services.fund_exposure_common import save

    reason = "DAILY_BUSINESS_UNVERIFIED_CLOSE_" + symbol
    saved = []

    def blocked(*args):
        raise ValueError(reason)

    sample.backend.prepare = blocked
    save(sample.path / "run.json", dict(quote_policy=QUOTE_POLICY), share_materials=False)
    monkeypatch.setattr(command.guard, "checkpoint", lambda *args, **kw: saved.append(kw["stop_record"]))
    with pytest.raises(ValueError, match=reason):
        sample.run("prepare")
    if symbol in ("OTHER", "600001_SH"):
        assert not saved
    else:
        assert len(saved) == 1 and saved[0]["status"] == "PAUSED_NO_PROGRESS"
        assert symbol.replace("_", ".") in saved[0]["continuation"]["reason"]
    assert not joint._file(sample.path, "packet").exists()


def test_command_prepares_and_submits_once_then_defers_to_real_stop(sample):
    start = sample.run("prepare")
    assert start["status"] == "REVIEW_ONCE" and start["next_action"] == "SUBMIT_ONCE"
    data = json.loads(start["review"].rsplit("\n", 1)[1])
    assert data["cutoff"] == CUTOFF and data["periods"]["T1"]["checks"] == {"scope": "q1"}
    assert "private-document" not in start["review"] and data["check_questions"] == {"q1": TEXT}
    with pytest.raises(FileExistsError):
        sample.run("prepare")
    result = sample.run()
    assert result["status"] == "AWAIT_STOP" and result["next_action"] == "END" and "private" not in result
    assert read(joint._file(sample.path, "result")) == result
    assert sample.calls == ["prepare", "enter", "submit", "leave"]
    with pytest.raises(FileExistsError):
        sample.run()
    assert sample.calls.count("submit") == 1 and sample.calls.count("prepare") == 1


def test_question_ids_survive_sorted_storage_and_keep_original_meaning(sample):
    # 真实规则按 T1 起排，保存后 M6_V1 在前。同一个问题跨期重复时也要保持引用一致。
    for key, row in sample.context["periods"].items():
        row["checks"] = {"scope": key + TEXT, "extra": TEXT}
        sample.answer["periods"][key]["checks"]["extra"] = ["b", "LOWER", "需核" + TEXT, "复查" + TEXT]
    review = sample.run("prepare")["review"]
    stored = read(joint._file(sample.path, "packet"))["context"]
    assert stored == sample.context and joint.question(stored) == review
    data = json.loads(review.rsplit("\n", 1)[1])
    for key, row in data["periods"].items():
        assert {k: data["check_questions"][v] for k, v in row["checks"].items()} == stored["periods"][key]["checks"]
    assert sample.run()["passed"]


def test_array_columns_and_named_round_trip(sample):
    decoded = joint.decode(sample.context, canonical(sample.answer))
    for horizon in PERIODS:
        row = decoded["periods"][horizon]
        assert row["main"] == dict(kind="OPERATING", ref="a", follow_ref="b", link="影响范围" + TEXT,
                                   mechanism="传导过程" + TEXT, path="影响路径" + TEXT, invalidation="失效条件" + TEXT,
                                   novelty="CHANGED", novelty_note="变化依据" + TEXT, pricing="定价情况" + TEXT,
                                   priced="PARTIAL", coverage="披露口径" + TEXT)
        assert row["counter"]["ref"] == "b" and row["counter"]["follow_ref"] == "a"
        assert row["checks"]["scope"] == dict(ref="a", status="LOWER", note="现有依据" + TEXT,
                                                follow_up="后续验证" + TEXT)
        assert row["topics"]["risk"] == dict(ref="a", effect="risk" + TEXT)
        assert row["gaps"]["sample"] == dict(ref="b", condition="缺口条件" + TEXT, effect="WEAKER",
                                               reason="影响依据" + TEXT)
    assert decoded["periods"]["M6_V1"]["scenarios"]["ADVERSE"] == dict(
        ref="b", assumptions="ADVERSE" + TEXT, path="路径" + TEXT, verification="验证" + TEXT)
    assert joint.decode(sample.context, canonical(decoded)) == decoded


def test_transport_delivers_each_original_and_rule_once(sample):
    for i in range(10):
        sample.context["evidence"][f"case{i}"] = dict(sample.context["evidence"]["a"], text=str(i) + TEXT * 29)
    sample.context["comparisons"] = {f"check{i}": TEXT * 30 for i in range(6)}
    text = joint.question(sample.context)
    parts = joint.transport_parts(text)
    assert len(parts) > 4 and max(len(x.encode()) for x in parts) < 8500
    restored = {}
    for i, part in enumerate(parts, 1):
        prefix, value = part.split("\n", 1)
        assert prefix == f"008888 REVIEW {i}/{len(parts)}"
        if i == 1:
            rules = value
        else:
            for k, section in json.loads(value).items():
                if k in ("evidence", "comparisons"):
                    assert not restored.setdefault(k, {}).keys() & section.keys()
                    restored[k].update(section)
                else:
                    assert k not in restored
                    restored[k] = section
    assert rules + "\n" + canonical(restored) == text


def test_named_factors_must_preserve_all_12_fields_without_guessing_extra_columns(sample):
    answer = joint.decode(sample.context, canonical(sample.answer))
    for row in answer["periods"].values():
        for role in ("main", "counter"):
            row[role] = dict(reversed(row[role].items()))
            assert len(row[role]) == 12
    assert joint.decode(sample.context, canonical(answer)) == answer
    answer["periods"]["T1"]["main"]["extra"] = TEXT
    with pytest.raises(ValueError, match="JOINT_FIELDS"):
        joint.decode(sample.context, canonical(answer))
    sample.answer["periods"]["T1"]["main"].insert(-1, TEXT)
    with pytest.raises(ValueError, match="JOINT_COLUMN_COUNT"):
        joint.decode(sample.context, canonical(sample.answer))


def test_transport_rejects_oversize_item_before_display(sample):
    sample.context["evidence"]["a"]["text"] = "原" * 3200
    with pytest.raises(ValueError, match="JOINT_TRANSPORT_LIMIT"):
        joint.transport_parts(joint.question(sample.context))


@pytest.mark.parametrize("field,topic", [("market", "breadth"), ("operations", "operations")])
def test_limited_topic_cannot_confirm_adverse_signal(sample, field, topic):
    sample.context["topics"] = {topic: {"status": "LIMITED"}}
    sample.answer["advice"][field]["status"] = "CONFIRMED"
    with pytest.raises(ValueError, match="JOINT_UNVERIFIED_TOPIC"):
        joint.decode(sample.context, canonical(sample.answer))
    sample.context["topics"][topic]["status"] = "VERIFIED"
    assert joint.decode(sample.context, canonical(sample.answer))["advice"][field]["status"] == "CONFIRMED"


@pytest.mark.parametrize("error,reason", [
    ("batch", "CHOICE"), ("period", "FIELDS"), ("short", "COLUMN_COUNT"), ("counter", "COUNTER"),
    ("follow", "REFERENCE"), ("topic", "REFERENCE"), ("gap", "REFERENCE"), ("scenario", "REFERENCE"),
    ("check", "REFERENCE"), ("factor", "REFERENCE"), ("block", "REVERSAL"), ("unknown", "REVERSAL"),
    ("reversal", "REVERSAL"),
])
def test_rejects_wrong_batch_shape_or_evidence_before_delivery(sample, error, reason):
    sample.run("prepare")
    row = sample.answer["periods"]["M6_V1"]
    edits = {
        "batch": lambda: sample.answer.update(batch=digest("old")),
        "period": lambda: sample.answer["periods"].pop("T1"),
        "short": lambda: row["main"].pop(),
        "counter": lambda: row["counter"].__setitem__(1, "a"),
        "follow": lambda: row["main"].__setitem__(2, "foreign"),
        "topic": lambda: row["topics"]["flows"].__setitem__(0, "foreign"),
        "gap": lambda: row["gaps"]["sample"].__setitem__(0, "foreign"),
        "scenario": lambda: row["scenarios"]["BASE"].__setitem__(0, "foreign"),
        "check": lambda: row["checks"]["scope"].__setitem__(0, "foreign"),
        "factor": lambda: row["main"].__setitem__(1, "foreign"),
        "block": lambda: row["checks"]["scope"].__setitem__(1, "BLOCK"),
        "unknown": lambda: row["gaps"]["sample"].__setitem__(2, "UNKNOWN"),
        "reversal": lambda: row["gaps"]["sample"].__setitem__(2, "REVERSES"),
    }
    edits[error]()
    with pytest.raises(ValueError, match="JOINT_" + reason):
        sample.run()
    assert sample.calls == ["prepare"] and not joint._file(sample.path, "submission").exists()
    if reason == "REVERSAL":
        row["decision"] = "ABSTAIN"
        assert joint.decode(sample.context, canonical(sample.answer))["periods"]["M6_V1"]["decision"] == "ABSTAIN"


@pytest.mark.parametrize("key", ["thread_id", "identity", "armed_at", "run_dir", "day", "packet"])
def test_old_ticket_and_modified_packet_do_not_accept_answers(sample, key):
    sample.run("prepare")
    if key == "packet":
        path = joint._file(sample.path, key)
        value = read(path)
        value["context"]["cutoff"] = "2026-12-24T00:31:00+08:00"
        save(path, value, replace=True, share_materials=False)
    else:
        sample.ticket[key] = "other"
    with pytest.raises(ValueError, match="JOINT_STALE"):
        sample.run()
    assert sample.calls == ["prepare"]


@pytest.mark.parametrize("cutoff", [
    "2026-12-23T00:30:00+08:00", "2026-12-24T00:31:00+08:00", "2026-12-24T00:30:00+07:00",
    "2026-12-24T00:30:00", "2026-12-24T00:30:01+08:00",
])
def test_wrong_day_time_or_offset_never_presents_packet(sample, cutoff):
    sample.context["cutoff"] = cutoff
    with pytest.raises(ValueError, match="JOINT_DAY"):
        sample.run("prepare")
    assert not joint._file(sample.path, "packet").exists()


@pytest.mark.parametrize("bad", [None, dict(read_back=False), dict(read_back=None), dict(blockers=["NO_RECEIPT"])])
def test_success_without_readback_is_not_accepted_or_replayed(sample, bad):
    sample.run("prepare")
    if bad is None:
        del sample.result["read_back"]
    else:
        sample.result.update(bad)
    with pytest.raises(ValueError, match="JOINT_READBACK"):
        sample.run()
    assert not joint._file(sample.path, "result").exists()
    with pytest.raises(FileExistsError):
        sample.run()
    assert sample.calls.count("submit") == 1


def test_incomplete_business_stops_with_short_summary(sample):
    sample.run("prepare")
    sample.result.update(passed=False, read_back=False, blockers=["NO_RECEIPT"])
    result = sample.run()
    assert result["status"] == "STOP" and result["blockers"] == ["NO_RECEIPT"]
    assert "private" not in result and result["next_action"] == "END"


@pytest.mark.parametrize("bad", [dict(work_guard=False), dict(independent_rerun=True), dict(token_reserve="old")])
def test_command_rejects_ineligible_ticket(sample, bad):
    sample.ticket.update(bad)
    with pytest.raises(ValueError, match="JOINT_TICKET"):
        sample.run("prepare")
    assert not sample.calls and not joint._file(sample.path, "start").exists()


def test_duplicate_keys_overlong_utf16_and_multiline(sample):
    with pytest.raises(ValueError, match="JOINT_DUPLICATE_KEY"):
        joint.decode(sample.context, '{"advice":{"market":"a","market":"b"}}')
    for invalid in ("🌏" * (joint.MAX_ANSWER // 2 + 1), canonical(sample.answer) + "\n", ""):
        with pytest.raises(ValueError, match="JOINT_SIZE"):
            joint.decode(sample.context, invalid)
    sample.context["evidence"]["a"]["text"] = "资" * (joint.MAX_PACKET // 3 + 1)
    with pytest.raises(ValueError, match="JOINT_PACKET_LIMIT"):
        sample.run("prepare")


def test_command_reads_one_utf8_answer_and_redacts_errors(monkeypatch, capsys):
    raw = '{"测试":"单行"}'
    monkeypatch.setattr(command.sys, "stdin", SimpleNamespace(buffer=BytesIO((raw + "\r\n").encode("utf-8-sig"))))
    assert command.answer_line() == raw
    monkeypatch.setattr(command.sys, "argv", ["joint", "--action", "submit", "--fund-code", "008888"])

    def denied(action):
        raise ValueError("sensitive internal details")

    assert command.main(denied) == 2
    response = json.loads(capsys.readouterr().out)
    assert response["status"] == "STOP" and response["reason"] == "ValueError"
    assert "sensitive" not in str(response)


def test_stopped_command_does_not_open_packet(sample, monkeypatch, capsys):
    info = dict(meter="OBSERVED", status="PAUSED_TOKEN_LIMIT", total_tokens=300000,
                reason="budget", stop_new_work=True)
    monkeypatch.setattr(command.guard, "before_work", lambda *args: info)
    monkeypatch.setattr(command.sys, "argv", ["joint", "--action", "prepare", "--fund-code", "008888"])
    assert command.main(sample.run) == 2
    assert json.loads(capsys.readouterr().out) == dict(status="STOP", reason=info["status"], total_tokens=300000)
    assert not sample.calls and not joint._file(sample.path, "start").exists()


@pytest.mark.parametrize("case", ["chinese", "extra", "oversize", "other"])
def test_submit_powershell_reads_one_review_from_pipe(tmp_path, case):
    shell = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("requires pwsh")
    shutil.copyfile(Path(__file__).resolve().parents[2] / "daily-review.ps1", tmp_path / "daily-review.ps1")
    (tmp_path / "03-python").mkdir()
    (tmp_path / "dev-env.ps1").write_text("$pythonExe = Join-Path $PSScriptRoot 'stub.ps1'", encoding="utf-8-sig")
    python = sys.executable.replace("'", "''")
    (tmp_path / "stub.ps1").write_text(
        "if (($args -join ' ') -ne '-B -m app.commands.fund_daily_joint --action submit --fund-code 008888')"
        " { throw 'BAD_ARGS' }\n"
        f"$input | & '{python}' -B -X utf8 -c 'import sys; print(sys.stdin.read().strip())'",
        encoding="utf-8-sig",
    )
    line = json.dumps({"review": "四期联合核查，$变量保留。🤝" + "中" * (27001 if case == "oversize" else 15000)},
                      ensure_ascii=False)
    value = line + ("\n{}" if case == "extra" else "")
    code = "002112" if case == "other" else "008888"
    stop = "$ErrorActionPreference='Stop'\n"
    inputs = "@'\n" + value + "\n'@"
    if case == "extra":
        inputs = "@('{}','{}')"
    run = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command",
                          stop + inputs + " | .\\daily-review.ps1 -FundCode " + code],
                         cwd=tmp_path, capture_output=True, timeout=20)
    if case == "chinese":
        assert run.returncode == 0 and run.stdout.decode("utf-8-sig").strip() == line
    else:
        assert run.returncode != 0 and not run.stdout
