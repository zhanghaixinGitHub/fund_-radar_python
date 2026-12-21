import json
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from time import monotonic

import httpx
import pytest
from app.integrations.fund_public_directories import FUNDS, MAX_BYTES, SOURCES, fetch_directory, parse_directory
from app.services.fund_daily_discovery import collect, combine, discovery_requirements, review_hints
from app.services.fund_daily_profiles import holding_checklist_profile, profiles, save_pending
from app.services.fund_daily_scope import check_scheduled_runner, select_single_holding
from app.services.fund_exposure_common import read
from app.services.fund_materials_store import versioned_save
from app.services.prediction_window_v2 import POLICY

AT = datetime.fromisoformat("2026-12-11T00:32:00+08:00")
CUT = AT.replace(minute=30)
ARTICLE = "202612103952744264.html"


@pytest.fixture(autouse=True)
def isolated_directories(monkeypatch):
    from app.services import fund_pilot_collection as collector

    monkeypatch.setattr(collector, "exposure", lambda *_: {"watch": []})
    monkeypatch.setattr(collector, "check_nav", lambda *_: {})
    monkeypatch.setattr(collector, "sleep", lambda *_: None)


def state(code):
    return {"owner_user_id": "test-owner", "scope": [code], "scope_selection": select_single_holding(code, [code]),
            "supplement_run_id": "job-" + code, "status": "READY_FOR_DISPATCH", "funds": {},
            "checked_at": AT.isoformat(), "window": {"generation_policy": POLICY, "calendar_version": "test",
            "window_open_at": AT.replace(minute=0).isoformat(), "base_nav_date": "2026-12-10",
            "target_nav_date": "2026-12-11", "deadline_at": "2026-12-12T00:00:00+08:00"}}


def detail(code):
    return (f'<title>测试基金({code})</title><a href="http://fund.eastmoney.com/a/{ARTICLE}?track=1">'
            '<span class="newsTit">半导体</span><span class="newsData">12-10</span></a>'
            '<a href="/gonggao/008888,AN2026.html"><span class="newsTit">基金公告</span></a>'
            f'<a href="https://other.example/a/{ARTICLE}"><span class="newsTit">外域</span></a>').encode()


def test_news_dates_and_duplicate_paths_are_conservative():
    first = parse_directory("008888", detail("008888"))
    assert len(first) == 1 and first[0]["url"] == "https://fund.eastmoney.com/a/" + ARTICLE
    samples = {key: {"status": "SAMPLE", "rows": first} for key in ("008888", "159995")}
    review = combine("008888", CUT, samples)
    assert not review["candidates"]
    assert len(review["time_pending"]) == 1 and len(review["time_pending"][0]["occurrences"]) == 2
    for stamp, bucket in (("00:29", "candidates"), ("00:30", "candidates"), ("00:31", "excluded_late")):
        page = f'<title>基金要闻</title><li><span>2026-12-11 {stamp}</span><a href="{ARTICLE}">芯片</a></li>'
        rows = parse_directory("headlines", page.encode("gb18030"))
        result = combine("008888", CUT, {**samples, "headlines": {"rows": rows}})
        assert len(result[bucket]) == 1 and not result["time_pending"]
    with pytest.raises(ValueError, match="IDENTITY"):
        parse_directory("002112", detail("008888"))


def test_policy_and_us_market_cutoff():
    gov = [{"TITLE": "光通信", "URL": f"https://www.gov.cn/zhengce/202612/content_{num}.htm",
            "DOCRELPUBTIME": date} for num, date in enumerate(["2026-12-09", "2026-12-11", "2026-12-12"])]
    rows = parse_directory("gov", json.dumps(gov).encode())
    r = combine("002112", CUT, {"gov": {"rows": rows}})
    assert [len(r[k]) for k in ("candidates", "time_pending", "excluded_late")] == [1, 1, 1]
    rss = b"""<rss><channel><item><title>FOMC statement</title>
        <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261210a.htm</link>
        <pubDate>Thu, 10 Dec 2026 11:31:00 -0500</pubDate></item></channel></rss>"""
    fed = parse_directory("fed", rss)
    assert fed[0]["published_at"] == "2026-12-11T00:31:00+08:00"
    assert combine("017437", CUT, {"fed": {"rows": fed}})["excluded_late"]


@pytest.mark.parametrize(("status", "raw", "result"), [
    (403, b"", "ACCESS_REQUIRED"), (429, b"", "RATE_LIMITED"), (200, b"", "FORMAT_CHANGED"),
    (302, b"", "HTTP_FAILURE"), (200, b"x" * (MAX_BYTES + 1), "RESPONSE_TOO_LARGE"),
    (200, "<title>身份核实</title>".encode(), "ACCESS_REQUIRED"),
], ids=["denied", "limited", "empty", "redirect", "large", "challenge"])
def test_failure_is_never_no_news(status, raw, result):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, content=raw))) as client:
        assert fetch_directory(client, "008888", monotonic() + 5)["status"] == result
        assert fetch_directory(client, "008888", monotonic() - 1)["status"] == "TIME_BUDGET"


def test_single_scope_shared_lists_and_frozen_receipts(tmp_path):
    calls = []

    def get(request):
        key = next((key for key, url in SOURCES.items() if url == str(request.url)), None)
        if not key:
            return httpx.Response(403)
        calls.append(key)
        assert not request.headers.get("X-Service-Token")
        return httpx.Response(200, content=detail(key)) if key.isdigit() else httpx.Response(403)

    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        def run(folder, current):
            return collect(folder, current, client=client, clock=lambda: AT, check_budget=lambda *_: None)

        assert run(tmp_path, {**state("008888"), "scope": []}) is None
        assert run(tmp_path, {**state("008888"), "scope": ["008888", "002112"]}) is None
        assert run(tmp_path, state("001021")) is None and not calls
        for code in FUNDS:
            folder, current = tmp_path / code, state(code)
            versioned_save(folder / "run.json", current)
            result = run(folder, current)
            assert result["cutoff"] == CUT.isoformat() and result["evidence_eligible"] is False
            assert result == read(folder / "worker-evidence" / code / "observations/discovery.json")
            hints = review_hints(folder, code, result["identity"])
            assert hints["discovery_articles"]["status"] == "REVIEW_REQUIRED"
            assert hints["discovery_policy"]["status"] == "ACCESS_REQUIRED"
            assert hints["discovery_discussion"]["status"] == "ACCESS_REQUIRED"
            with pytest.raises(ValueError, match="REVIEW_IDENTITY"):
                review_hints(folder, code, {})
            assert len(result["time_pending"]) == 1 and result["status"] == "REVIEW_REQUIRED"
            assert run(folder, current) == result
            with pytest.raises(ValueError, match="BINDING_CHANGED"):
                run(folder, {**current, "supplement_run_id": "wrong"})
        assert sorted(calls) == sorted(SOURCES)


@pytest.mark.parametrize("code", FUNDS)
def test_actual_pilot_profiles_enter_original_queue(tmp_path, monkeypatch, code):
    from app.services import fund_daily_profiles as module

    monkeypatch.setattr(module, "now", lambda: AT)
    monkeypatch.setattr("app.services.fund_daily_checklist_dates.calendar", lambda: ([], "test"))
    profile = holding_checklist_profile(profiles()[code] | {"name": code})
    tasks = save_pending(tmp_path / "run", state(code), records={code: profile})
    extra = [row for row in tasks if row["field"].startswith("discovery_")]
    assert len(extra) == 7 and all(row["information_cutoff"] == CUT.isoformat() for row in extra)
    text = (tmp_path / "fund-supplements" / f"{code}.md").read_text(encoding="utf8")
    assert "discovery.json" in text and "基金吧、股吧" in text
    assert ("159995.html" in text) == (code == "008888")
    assert ("federalreserve.gov" in text) == (code == "017437")
    assert not discovery_requirements("001021")


def test_retired_kimi_session_cannot_claim_debang(monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "session_legacy")
    with pytest.raises(ValueError, match="停止 Kimi"):
        check_scheduled_runner("002112")
    check_scheduled_runner("008888")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread")
    check_scheduled_runner("002112")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 文件锁")
def test_same_minute_initialization_retries_only_lock(tmp_path, monkeypatch):
    import msvcrt

    from app.commands.fund_daily_prediction import run_lock

    original = msvcrt.locking
    calls = []

    def contend(fd, mode, count):
        calls.append(mode)
        if len(calls) == 1:
            raise PermissionError("busy")
        return original(fd, mode, count)

    monkeypatch.setattr(msvcrt, "locking", contend)
    with run_lock(tmp_path / "busy.lock", init_wait_seconds=2):
        assert calls == [msvcrt.LK_NBLCK, msvcrt.LK_NBLCK]
    assert calls[-1] == msvcrt.LK_UNLCK


def test_template_attaches_only_attempted_channels_and_rejects_directory_as_proof(tmp_path, monkeypatch, capsys):
    from app.commands import fund_daily_commander as command
    from app.services.fund_daily_commander import initialize_material_ledger, merge_worker_receipt
    from app.services.fund_daily_supplements import DailySupplements

    code = "017437"
    directory = tmp_path / ".local-runs" / "run"
    current = state(code)
    monkeypatch.setattr(command, "PROJECT", tmp_path)
    monkeypatch.setattr("app.services.fund_daily_profiles.now", lambda: AT)
    monkeypatch.setattr("app.services.fund_daily_checklist_dates.calendar", lambda: ([], "test"))
    monkeypatch.setattr(DailySupplements, "check_storage", lambda self: None)
    profile = holding_checklist_profile(profiles()[code] | {"name": code})
    versioned_save(directory / "run.json", current)
    initialize_material_ledger(directory, current, DailySupplements(directory, current, {code: profile}))
    current["status"] = "READY_FOR_DISPATCH"
    versioned_save(directory / "run.json", current)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(403))) as client:
        collect(directory, current, client=client, clock=lambda: AT, check_budget=lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["commander", "--action", "template", "--fund-code", code,
                                      "--run-dir", str(directory)])
    with pytest.raises(SystemExit) as exit_code:
        command.main()
    assert exit_code.value.code == 0
    receipt = json.loads(capsys.readouterr().out)
    rows = {row["field"]: row for row in receipt["items"]}
    assert rows["discovery_discussion"]["status"] == "ACCESS_REQUIRED"
    assert rows["discovery_policy"]["status"] == "ACCESS_REQUIRED"
    receipt["reviewed_by"] = "test"
    merge_worker_receipt(directory, current, receipt, project=tmp_path)
    rows["discovery_policy"].update(status="NEW_VERIFIED", public_sources=[{"published_date": "2026-12-09"}])
    with pytest.raises(ValueError, match="DIRECTORY_IS_NOT_VERIFIED_EVIDENCE"):
        merge_worker_receipt(directory, current, receipt, project=tmp_path)


@pytest.mark.skipif(not shutil.which("pwsh.exe"), reason="需本机 PowerShell 7")
def test_real_hook_prescreen_routes_versioned_ticket_only(tmp_path):
    # 复制生产入口，用假的子进程替代正式检查，绝不接触真实任务目录或生产票据。
    hook = Path(__file__).resolve().parents[2] / "fund-single-daily-stop-hook.ps1"
    if not hook.is_file():
        pytest.skip("独立 Python 仓库没有工作区入口")
    target = tmp_path / hook.name
    shutil.copyfile(hook, target)
    (tmp_path / "dev-env.ps1").write_text(
        "function global:Invoke-GateProbe { process { $global:LASTEXITCODE = 0; '{\"decision\":\"block\"}' } }\n"
        "function global:Join-Path { param($root,$child) if ($child -eq '.venv/Scripts/python.exe') "
        "{ 'Invoke-GateProbe' } else { Microsoft.PowerShell.Management\\Join-Path $root $child } }\n",
        encoding="utf8")
    for code in FUNDS:
        ticket = tmp_path / "03-python/.local-runs/daily-recovery/funds" / code / "armed.json"
        versioned_save(ticket, {"enabled": True, "fund_code": code, "thread_id": "bound"})
        for session in ("other", "bound"):
            result = subprocess.run(["pwsh.exe", "-NoProfile", "-NonInteractive", "-File", str(target),
                                     "-FundCode", code], text=True, capture_output=True, check=True,
                                    input=json.dumps({"hook_event_name": "Stop", "session_id": session}), timeout=15)
            assert json.loads(result.stdout) == ({"decision": "block"} if session == "bound" else {})
