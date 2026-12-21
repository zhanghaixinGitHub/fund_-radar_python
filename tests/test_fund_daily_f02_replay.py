"""F02 离线回放测试，不使用真实账户、网络或历史目录。"""

import json
from hashlib import sha256

import pytest
from app.commands import fund_daily_f02_replay as replay


def test_index_bytes_whitelist_and_replacement(tmp_path, monkeypatch):
    raw = b"sample"
    checksum = sha256(raw).hexdigest()
    monkeypatch.setattr(replay, "ROOT", tmp_path)
    monkeypatch.setattr(replay, "INDEXES", {"000300.SH": checksum})
    path = tmp_path / "raw" / (checksum + ".json")
    path.parent.mkdir()
    path.write_bytes(raw)
    assert replay.read_index_bytes(checksum) == raw
    with pytest.raises(ValueError, match="INDEX_NOT_ALLOWED"):
        replay.read_index_bytes("../private")
    path.write_bytes(b"revised")
    with pytest.raises(ValueError, match="VERSION_CHANGED|BYTES_CHANGED"):
        replay.read_index_bytes(checksum)


def test_index_price_and_amount():
    symbol = "000300.SH"
    raw = json.dumps({"code": 0, "data": {"fields": replay.FIELDS, "has_more": False,
                                          "items": [[symbol, "20261215", 101, 100, 1, 20]]}}).encode()
    h = sha256(raw).hexdigest()
    at = "2026-12-16T12:01:42+08:00"
    ref = "reference-quote:" + symbol + ":" + h
    src = {"raw_sha256": h, "available_at": at, "published_date": replay.TRADE_DATE, "url": replay.TS, "id": ref}
    row = {"field": "CLOSE:" + symbol, "required_date": replay.TRADE_DATE,
           "observations": {"source": src, "quote": {"date": replay.TRADE_DATE, "source_ref": ref, "close": 101,
                                                      "previous_close": 100, "change_pct": 1,
                                                      "turnover_thousand_cny": 20}}}
    meta = {"api": "index_daily", "sha256": h, "pre_request_at": None, "received_at": at}
    quotes = replay.original._quotes(raw)
    assert replay._quote_facts(row, quotes, meta)["amount"] == "20"
    row["observations"]["quote"]["turnover_thousand_cny"] = 30
    with pytest.raises(ValueError, match="AMOUNT_MISMATCH"):
        replay._quote_facts(row, quotes, meta)
    src["published_at"] = at
    with pytest.raises(ValueError, match="QUOTE_MISMATCH"):
        replay._quote_facts(row, quotes, meta)


@pytest.mark.parametrize("alter", ["other_class", "wrong_fund", "other_period", "wrong_article"])
def test_report_identity_and_c_share(alter):
    source = {"params": {"art_code": "AN1", "show_all": 1}, "article_id": "AN1",
              "url": "https://np-cnotice-fund.eastmoney.com/api/content/ann", "published_on": "2026-10-27",
              "title": "样例"}
    data = {"notice_content": "样例2026年第3季度报告 2026 年 9 月 30 日 下属分级基金的交易代码 001412 002112",
            "notice_title": "样例", "notice_date": "2026-10-27 00:00:00", "art_code": "AN1",
            "security": [{"stock": "002112", "short_name": "样例C"}]}

    def inspect():
        return replay._report_content(json.dumps({"success": 1, "data": data}).encode(), source, "002112")

    assert inspect()["share"] == "C"
    if alter == "other_class":
        data["security"][0]["short_name"] = "样例T"
    elif alter == "wrong_fund":
        data["security"][0]["stock"] = "001412"
    elif alter == "other_period":
        data["notice_content"] = data["notice_content"].replace("第3", "第2")
    else:
        data["art_code"] = "AN2"
    with pytest.raises(ValueError, match="F02_REPORT_"):
        inspect()


def test_repeated_or_foreign_key_never_replaces_other_row():
    item = {"fund_code": "008888", "field": "CLOSE:000905.SH", "required_date": replay.TRADE_DATE,
            "status": "REUSED_VERIFIED"}
    inv = {"rows": [{**item, "old_status": item["status"]}]}
    for code, rows in (("002112", [item]), ("008888", [item, item])):
        with pytest.raises(ValueError, match="F02_REPLAY_KEY"):
            replay._rows({code: {"items": rows}}, inv)


def test_naive_timestamp_rejected():
    with pytest.raises(ValueError, match="TIMEZONE_REQUIRED"):
        replay._instant("2026-12-15")


def test_private_checks_never_supply_cross_fund_fact():
    row = {"fund_code": "002112", "field": "advice_ledger"}
    internal = {("002112", "advice_ledger"): {"result": "REPORT_SNAPSHOT_MATCH", "report_by_cutoff": False}}
    found = replay._row_result(row, {}, {}, {}, {}, internal)
    assert not found["cross_fund"] and found["type"] == "PRIVATE_VERSION"
    assert found["verification"]["report_by_cutoff"] is False


def test_context_and_source_are_bound_to_each_receipt():
    code = "002112"
    source = {"sha256": "a" * 64, "authorization_verified": False, "change_verified": False}
    context = {"fund_code": code, "cutoff": replay.CUTOFF.isoformat(), "checked_at": "2026-12-16T13:30:00+08:00"}
    rows = []
    for kind, size in (("QUOTE", 100), ("REPORT", 3), ("PRIVATE_VERSION", 4), ("CALENDAR", 2)):
        for _ in range(size):
            rows.append(replay._seal({"type": kind, "ordinal": len(rows) + 1, "accepted": False, "fund_code": code,
                                      "field": "field" + str(len(rows)), "required_date": replay.TRADE_DATE,
                                      "context_hash": replay.digest(context), "sha256": source["sha256"],
                                      "source_check_hash": replay.digest(source)}))
    value = {"version": replay.VERSION, "checked_at": "2026-12-16T13:30:00+08:00", "production_accepted": 0,
             "input_sha256": replay.AUDITS, "cutoff": replay.CUTOFF.isoformat(), "contexts": {code: context},
             "sources": {source["sha256"]: source}, "rows": rows}
    assert replay.verify(value)
    source["change_verified"] = True
    with pytest.raises(ValueError, match="SOURCE_CHANGED"):
        replay.verify(value)
    source["change_verified"] = False
    context["fund_code"] = "008888"
    with pytest.raises(ValueError, match="CONTEXT_CHANGED"):
        replay.verify(value)
    rows[0]["accepted"] = True
    with pytest.raises(ValueError, match="RECEIPT_CHANGED"):
        replay.verify(value)
