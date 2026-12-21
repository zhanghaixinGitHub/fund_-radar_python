"""离线历史对账不改变原结论，不解析索引中提到的任何文件。"""

import json

import pytest
from app.commands import fund_daily_inventory_audit as audit
from app.services.direction_1d_protocol import digest


@pytest.fixture
def sample():
    annex = """| S06 | 按持仓 | 收盘核对 | 核日期和交易场所 |
| J03 | A | 内部账本 | 只核同账户 |
## 123456 共 2 项
| 5 | CLOSE:X | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 7 | advice_ledger | 未填 | REUSED_VERIFIED | 未列 | J03 |
"""
    base = {"job_id": "private-job", "window": {"base_nav_date": "2026-12-15"}}
    common = {"fund_code": "123456", "status": "REUSED_VERIFIED"}
    stock = dict(common, field="CLOSE:X", required_date="2026-12-15",
                 observations={"records": [{"raw_path": "sensitive-path", "raw_sha256": "a" * 64}]},
                 evidence_ref="private/supplement-funds/123456.json")
    ledger = dict(common, field="advice_ledger", required_date=None, observations={"owner": "private-name"})
    receipt = dict(base, day=audit.DAY, fund_code="123456", items=[ledger, stock])
    catalog = dict(base, tasks=[dict(stock, affects=audit.PERIODS["四期"]), dict(ledger, affects=[])])
    return annex, {"123456": (catalog, receipt)}


def test_match_by_key_without_leaking_history_or_promoting_candidates(sample):
    result = audit.audit(*sample)
    assert result["matched"] == 2 and result["verified_now"] == 0
    assert result["reused_candidates"] == {"raw_path": 1, "none": 1}
    assert result["reused_self_without_sources"] == 1
    assert result["rows"][0]["gap"] == "内部账本待核"
    assert result["rows"][0]["required_date"] is None
    assert all(x not in json.dumps(result) for x in ("private", "sensitive-path", "a" * 64))


@pytest.mark.parametrize("case", ["batch", "duplicate", "missing", "shift_date", "status", "period", "no_route"])
def test_inconsistent_history_is_rejected(sample, case):
    annex, batches = sample
    catalog, receipt = batches["123456"]
    if case == "batch":
        receipt["job_id"] = "other"
    elif case == "duplicate":
        receipt["items"].append(receipt["items"][0])
    elif case == "missing":
        catalog["tasks"].pop()
    elif case == "shift_date":
        receipt["items"][0]["required_date"] = audit.DAY
    elif case == "status":
        receipt["items"][1]["status"] = "NEW_VERIFIED"
    elif case == "period":
        catalog["tasks"][0]["affects"] = []
    else:
        annex = annex.replace("四期 | S06", "四期 | S99")
    with pytest.raises(ValueError, match="INVENTORY_"):
        audit.audit(annex, batches)


def test_nested_requires_hash_and_path_in_same_record():
    assert not list(audit._nested([{"file": "private"}, {"sha256": "b" * 64}, {"file": "x", "sha256": "bad"}]))
    assert list(audit._nested({"items": [{"file": "private", "sha256": "b" * 64}]})) == ["file"]
    gap, _ = audit._triage("NOT_ATTEMPTED", "C01", ["file"])
    assert gap == "取数或验收入口待定位"


def test_hash_mismatch_is_rejected(tmp_path):
    path = tmp_path / "index.json"
    path.write_text(json.dumps({"hash": digest({"old": 1}), "payload": {"old": 2}}), encoding="utf-8")
    with pytest.raises(ValueError, match="INVENTORY_INDEX_HASH_CHANGED"):
        audit._load(path)
