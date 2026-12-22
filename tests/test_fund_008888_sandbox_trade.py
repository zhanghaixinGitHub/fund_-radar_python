"""仅在临时目录模拟一份经审阅的原件，不连接正式原件仓、账户或外部网站。"""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256

import pytest
from app.services import fund_008888_account as chip
from app.services import fund_008888_sandbox_identity as identity
from app.services import fund_008888_sandbox_trade as trade
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_account as readers
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_exposure_common import save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

AT = datetime.fromisoformat("2026-12-21T11:04:00+08:00")
CODE = "008888"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "BASE", tmp_path / ".local-runs")
    monkeypatch.setattr(trade.execution, "PROJECT", tmp_path)
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(trade, "now", lambda: AT)
    monkeypatch.setattr(trade, "check_storage", lambda: None)
    held = {CODE: dict(shares="12", version=digest("test holding"))}
    monkeypatch.setattr(readers, "_owner", lambda scope: "tester")
    monkeypatch.setattr(readers, "_holdings", lambda *args: deepcopy(held))
    monkeypatch.setattr(chip, "bind", lambda owner, h, at, **kwargs: (h, {}))
    monkeypatch.setattr(trade.execution, "exposure", lambda *a: {"watch": [dict(security="X", combined_pct="3")]})
    created = AT - timedelta(minutes=4)
    batch = identity.folder("2026-12-21", "trade-test") / "batch"
    state = dict(scope=[CODE], scope_hash=digest([CODE]), owner_user_id="tester", supplement_run_id="new-job",
                 scope_selection=select_single_holding(CODE, [CODE]), window=window(AT), checked_at=created.isoformat(),
                 created_at=created.isoformat(), sandbox_008888="FRESH_V1", formal=False, published=False)
    task = dict(fund_code=CODE, field="advice_conditions", required_date="2026-12-21")
    catalog = dict(job_id="new-job", window=state["window"], tasks=[task])
    save(batch / "run.json", state)
    save(batch / "supplement-catalog.json", catalog)
    state[trade.auto.MARKER] = {"groups": {}}
    last = (AT - timedelta(seconds=2)).isoformat()
    rows = [dict(task, status="REVIEW_REQUIRED", auto_receipt=trade.auto.VERSION, attempted_at=last)]
    root = trade._inbox(batch).parent / "originals"
    root.mkdir(parents=True)
    source = root / "sample.txt"
    quotes = dict(subscription="样例允许申购", redemption="样例允许赎回", limits="样例限额10元",
                  settlement="样例预计5天到账", fees="样例费率0.1%")
    source.write_text(CODE + trade.NAME + "测试" + "。".join(quotes.values()), encoding="utf-8")
    sha = sha256(source.read_bytes()).hexdigest()
    ref = dict(channel="支付宝", share_class="C", fund_code=CODE, received_at=last, raw_sha256=sha,
               raw_path=str(source), published_at=scope_of(state).cutoff, url="https://test.alipay.com/sample")
    review = dict(submit=True, channel="支付宝", public_sources=[ref], summary="仅测试使用",
                  checks={k: dict(result=v, status="VERIFIED", checked_at=last, source_ref=sha)
                          for k, v in quotes.items()})
    packet = dict(identity=trade.identity(state), reviewed_by="fixture", account_version=digest(held),
                  fund_code=CODE, trade_review=review)
    return batch, state, rows, packet, held, source


def _stage(case):
    batch, state, rows, packet, _, _ = case
    save(trade._inbox(batch), packet)
    return trade.stage_if_available(batch, state, rows, guard=lambda: None)


def test_absent_or_unsubmitted_review_does_nothing(case):
    batch, state, rows, packet, _, _ = case
    assert trade.stage_if_available(batch, state, rows, guard=pytest.fail) is rows
    packet["trade_review"]["submit"] = False
    assert _stage(case) is rows
    assert trade.readback_if_staged(batch, state, rows) is None


@pytest.mark.parametrize("change", ["owner", "batch", "ledger", "source", "other", "future", "old", "no_quote",
                                     "missing", "summary", "unverified", "outside", "not_c", "tamper"])
def test_ineligible_review_never_writes_proof(case, change):
    batch, state, _, packet, _, source = case
    review = packet["trade_review"]
    ref = review["public_sources"][0]
    match change:
        case "owner":
            packet["identity"]["owner_hash"] = digest("not current")
        case "batch":
            packet["identity"]["job_id"] = "previous"
        case "ledger":
            packet["account_version"] = digest("changed")
        case "source":
            ref["url"] = "https://alipay.com.example.org/"
        case "other":
            ref["channel"] = "其他渠道"
        case "future":
            review["checks"]["fees"]["checked_at"] = (AT + timedelta(seconds=1)).isoformat()
        case "old":
            ref["received_at"] = (AT - timedelta(days=1)).isoformat()
        case "no_quote":
            review["checks"]["limits"]["result"] = "限额20元"
        case "missing":
            del review["checks"]["settlement"]
        case "summary":
            review["summary"] = ""
        case "unverified":
            review["checks"]["fees"]["status"] = "REVIEW_REQUIRED"
        case "outside":
            ref["raw_path"] = str(batch / "public-terms/sales.html")
        case "not_c":
            ref["share_class"] = "A"
        case "tamper":
            source.write_bytes(b"edited")
    with pytest.raises(ValueError):
        _stage(case)
    assert list(trade._inbox(batch).parent.glob("*.json")) == [trade._inbox(batch)]
    assert state["checked_at"] == state["created_at"]


def test_full_review_readback_and_changed_account(case):
    batch, state, rows, _, held, source = case
    before = source.read_bytes()
    result = _stage(case)
    assert result[0]["status"] == "NEW_VERIFIED" and "auto_receipt" not in result[0]
    assert rows[0]["status"] == "REVIEW_REQUIRED" and before == source.read_bytes()
    save(batch / "run.json", state, replace=True)
    save(batch / "supplement-funds/008888.json", dict(job_id="new-job", window=state["window"], items=result))
    replay = trade.readback_if_staged(batch, state, result)
    assert replay["verified"] and not replay["formal"] and not replay["execution_approved"]
    assert replay["channel"] == "支付宝" and set(replay["checks"]) == set(chip.CONDITIONS)
    held[CODE]["version"] = digest("changed")
    with pytest.raises(ValueError, match="TRADE_EXECUTION"):
        trade.readback_if_staged(batch, state, result)
    with pytest.raises(ValueError, match="TRADE_BATCH"):
        trade.stage_if_available(batch, state, rows, guard=lambda: None)
