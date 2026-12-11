import io
import json
import subprocess
from types import SimpleNamespace

import pytest
from scripts import kimi_single_fund_stop_hook as hook


def run_hook(monkeypatch, capsys, completed):
    monkeypatch.setattr(hook.sys, "argv", ["hook", "--fund-code", "002112"])
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(hook.subprocess, "run", lambda *args, **kwargs: completed)
    code = hook.main()
    output = capsys.readouterr()
    return code, output


def test_incomplete_business_uses_kimi_blocking_exit_code(monkeypatch, capsys):
    code, output = run_hook(monkeypatch, capsys, SimpleNamespace(
        returncode=0, stdout=json.dumps({"decision": "block", "reason": "继续原任务"}), stderr="",
    ))
    assert code == 2
    assert output.out == ""
    assert "继续原任务" in output.err


@pytest.mark.parametrize("decision", [{}, {"continue": False, "stopReason": "到时限"}, {
    "status": "SKIPPED_NO_POSITIVE_POSITION",
}])
def test_allowed_results_return_zero(monkeypatch, capsys, decision):
    code, output = run_hook(monkeypatch, capsys, SimpleNamespace(
        returncode=0, stdout=json.dumps(decision), stderr="",
    ))
    assert code == 0
    assert json.loads(output.out) == {}


@pytest.mark.parametrize("completed", [
    SimpleNamespace(returncode=1, stdout="", stderr="failure"),
    SimpleNamespace(returncode=0, stdout="not-json", stderr=""),
])
def test_adapter_errors_are_fail_open(monkeypatch, capsys, completed):
    code, output = run_hook(monkeypatch, capsys, completed)
    assert code == 1
    assert "fail-open" in output.err


def test_timeout_is_fail_open(monkeypatch, capsys):
    monkeypatch.setattr(hook.sys, "argv", ["hook", "--fund-code", "002112"])
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO("{}"))

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("gate", 55)

    monkeypatch.setattr(hook.subprocess, "run", timeout)
    assert hook.main() == 1
    assert "fail-open" in capsys.readouterr().err
