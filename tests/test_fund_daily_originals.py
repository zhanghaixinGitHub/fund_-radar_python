"""隔离原件下载入口，检查补件用量、等待和在途回执。"""

import json
import sys
from contextlib import nullcontext
from datetime import timedelta

import httpx
import pytest
from app.commands import fund_daily_originals as command
from app.commands import fund_daily_prediction
from app.integrations import dbfund_reports
from app.services import fund_daily_guard as guard
from app.services import fund_exposure_common as exposure
from app.services import original_downloads
from tests.test_fund_daily_r05_stop import AT, scenario, write  # noqa: F401
from tests.test_fund_daily_reserve import reserved  # noqa: F401

URL = "https://example.org/sample.pdf"
END = AT + timedelta(minutes=30)


@pytest.fixture
def batch(reserved, monkeypatch, tmp_path):  # noqa: F811
    s = reserved
    write(s.directory / "run.json", dict(s.state, status="READY_FOR_DISPATCH", checklist_day=s.ticket["day"]))
    monkeypatch.setattr(exposure, "ROOT", tmp_path / "sources")
    monkeypatch.setattr(command, "PROJECT", tmp_path)
    monkeypatch.setattr(fund_daily_prediction, "PROJECT", tmp_path)
    monkeypatch.setattr(command, "now", lambda: s.clock[0])
    monkeypatch.setattr(httpx, "Client", lambda **kw: nullcontext())
    monkeypatch.setattr(dbfund_reports, "bounded_get", lambda *a: pytest.fail("不得发出新请求"))
    monkeypatch.setattr(sys, "argv", ["originals", "--run-dir", str(s.directory), "--action", "fetch",
                                     "--kind", "pdf", "--url", URL])
    return s


@pytest.mark.parametrize("mode", ["time", "limit", "meter", "paused", "reserve"])
def test_guard_blocks_fetch_before_shared_lookup(batch, monkeypatch, capsys, mode):
    s = batch
    monkeypatch.setattr(original_downloads, "fetch_original", lambda *a, **kw: pytest.fail("不得补件"))
    if mode == "time":
        s.clock[0] = END
    elif mode == "meter":
        s.usage.update(status="UNKNOWN", total_tokens=None)
    elif mode == "reserve":
        s.usage.update(total_tokens=204_882, recent_main_tokens=[30_233, 34_255, 35_284])
    else:
        s.usage.update(total_tokens=guard.LIMIT)
        if mode == "paused":
            guard.before_work(s.directory, s.clock[0], "check")
    calls = len(s.calls)
    with pytest.raises(SystemExit) as stopped:
        command.main()
    assert stopped.value.code == 2
    result = json.loads(capsys.readouterr().out)
    assert result["before_new_work"] == ("EXISTING_ONLY" if mode == "time" else "STOP")
    assert result["accepted"] is False
    if mode == "reserve":
        assert result["guard"]["status"] == "PAUSED_TOKEN_RESERVE"
    assert len(s.calls) == calls + int(mode in {"limit", "meter", "reserve"})


@pytest.mark.parametrize("mode", ["time", "limit"])
def test_guard_rechecked_after_shared_lock_wait(batch, monkeypatch, mode):
    def delayed_lookup(*args):
        if mode == "time":
            batch.clock[0] = END
        else:
            batch.usage.update(total_tokens=guard.LIMIT)

    monkeypatch.setattr(original_downloads, "_lookup", delayed_lookup)
    with pytest.raises(guard.WorkStopped):
        command.fetch(batch.directory, URL, "pdf", None)
    assert not (batch.directory / "supplement-original-receipts").exists()


def test_started_download_can_finish_and_audit_after_deadline(batch, monkeypatch, capsys):
    def download(*args):
        batch.clock[0] = END
        return b"%PDF-test"

    monkeypatch.setattr(dbfund_reports, "bounded_get", download)
    receipt = command.fetch(batch.directory, URL, "pdf", None)
    path = batch.directory / "supplement-original-receipts" / (receipt["request_hash"] + ".json")
    assert exposure.read(path)["sha256"] == receipt["sha256"]
    calls = len(batch.calls)
    monkeypatch.setattr(sys, "argv", ["originals", "--run-dir", str(batch.directory), "--action", "audit"])
    monkeypatch.setattr(command, "audit_supplement_originals", lambda directory: {"status": "PASSED"})
    with pytest.raises(SystemExit) as audited:
        command.main()
    assert audited.value.code == 0 and json.loads(capsys.readouterr().out)["status"] == "PASSED"
    assert len(batch.calls) == calls


def test_unguarded_ticket_can_reuse_shared_copy(batch, monkeypatch):
    ticket = {k: v for k, v in batch.ticket.items() if k not in {"work_guard", "supplement_minutes", "token_reserve"}}
    write(batch.path, ticket)
    calls = len(batch.calls)
    _, cached = original_downloads.fetch_original(URL, "pdf", 100, lambda: b"%PDF-cached")
    result = command.fetch(batch.directory, URL, "pdf", None)
    assert result["request_hash"] == cached["request_hash"] and len(batch.calls) == calls
