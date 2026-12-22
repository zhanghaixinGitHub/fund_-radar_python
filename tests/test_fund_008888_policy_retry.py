"""模拟隔离进程退出，只检查重试条件，不启动 Java、Vue 或模型。"""

import json
import subprocess

import pytest
from app.services import fund_008888_sandbox_release_runtime as runtime

CRASH = 0xC0000005


def outcome(code, out=b"", err=b""):
    return subprocess.CompletedProcess([], code, out, err)


@pytest.fixture
def runner(tmp_path, monkeypatch):
    clock = [120.0]
    calls = []
    payload = {"private": "样本"}
    source = tmp_path / "Decision.java"
    source.write_text("sample", encoding="utf-8")
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])

    def run(results, *, key="JAVA_POLICY", exe="java.exe", elapsed=2.0, write=None, cwd=None):
        def fake(args, **options):
            calls.append((args, options))
            clock[0] += elapsed
            payload["private"] = "changed"
            if write:
                write()
            item = results[len(calls) - 1]
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(runtime.subprocess, "run", fake)
        return runtime._run([tmp_path / exe, source], tmp_path, payload, cwd or tmp_path, key)

    return run, calls, source


def test_native_crash_replays_exact_same_input_once_with_remaining_budget(runner):
    run, calls, _ = runner
    assert run([outcome(CRASH), outcome(0, b'{"ok":true}')], elapsed=13.25) == '{"ok":true}'
    assert len(calls) == 2 and calls[0][0] == calls[1][0]
    first, second = (x[1] for x in calls)
    assert first["timeout"] == 45 and second["timeout"] == 31.75
    assert first["input"] is second["input"] and json.loads(first["input"])["private"] == "样本"
    assert first == dict(second, timeout=45)


@pytest.mark.parametrize("failure", [outcome(CRASH), outcome(17, err=b"private"), OSError("private")])
def test_retry_failure_is_terminal_and_does_not_disclose_output(runner, failure):
    run, calls, _ = runner
    with pytest.raises(ValueError, match="^FRESH_JAVA_POLICY_RETRY_FAILED$"):
        run([outcome(CRASH), failure])
    assert len(calls) == 2


@pytest.mark.parametrize("first", [outcome(1), outcome(-1), outcome(CRASH, b"private"),
                                   outcome(CRASH, err=b"private"), outcome(CRASH, b" ")])
def test_other_failures_and_any_output_stop_immediately(runner, first):
    run, calls, _ = runner
    with pytest.raises(ValueError, match="^FRESH_JAVA_POLICY_FAILED$"):
        run([first])
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["vue", "exe", "cwd", "file", "edit"])
def test_non_policy_or_first_write_not_replayed(runner, mode):
    run, calls, source = runner
    options = {
        "vue": dict(key="VUE_SSR", exe="node.exe"),
        "exe": dict(exe="node.exe"),
        "cwd": dict(cwd=source.parent.parent),
        "file": dict(write=lambda: (source.parent / "output").write_bytes(b"partial")),
        "edit": dict(write=lambda: source.write_bytes(b"changed")),
    }
    with pytest.raises(ValueError, match="^FRESH_(JAVA_POLICY|VUE_SSR)_FAILED$"):
        run([outcome(CRASH)], **options[mode])
    assert len(calls) == 1


def test_first_crash_consuming_all_time_cannot_start_another_process(runner):
    run, calls, _ = runner
    with pytest.raises(ValueError, match="^FRESH_JAVA_POLICY_RETRY_TIMEOUT$"):
        run([outcome(CRASH)], elapsed=45)
    assert len(calls) == 1


@pytest.mark.parametrize("retry", [False, True])
def test_timeout_never_retries_and_hides_sensitive_output(runner, retry):
    run, calls, _ = runner
    error = subprocess.TimeoutExpired("private", 3, output=b"private", stderr=b"private")
    expected = "FRESH_JAVA_POLICY_" + ("RETRY_" if retry else "") + "TIMEOUT"
    with pytest.raises(ValueError, match=f"^{expected}$"):
        run(([outcome(CRASH)] if retry else []) + [error])
    assert len(calls) == 1 + retry


def test_late_second_success_does_not_extend_deadline(runner):
    run, calls, _ = runner
    with pytest.raises(ValueError, match="^FRESH_JAVA_POLICY_RETRY_TIMEOUT$"):
        run([outcome(CRASH), outcome(0, b"{}")], elapsed=23)
    assert len(calls) == 2 and calls[1][1]["timeout"] == 22
