"""T09 只用独立小样本反查路由、编号、影响及目录边界。"""

import json
from copy import deepcopy
from hashlib import sha256

import pytest
from app.commands import fund_daily_f01_inventory as inv
from app.services.direction_1d_protocol import digest


def fixture(monkeypatch):
    monkeypatch.setattr(inv, "TOPICS", {"002112": {"bonds": ["债券", "管理人", "核对披露口径"]}})
    route = {"work": "来源核查", "importance": "按持仓", "proposed_sources": ["primary", "fallback"]}
    row = {"fund_code": "002112", "field": "CLOSE:000988.SZ", "required_date": "2026-12-15", "next_step": "核时间",
           "route": "S06", "old_status": "REUSED_VERIFIED", "output": "预测", "affects": ["T1", "T5_V1"]}
    topic = {"fund_code": "002112", "field": "analysis_bonds", "optional": False, "routes": ["S06"]}
    aux = dict(topic, fund_code="017437", field=inv.OPTIONAL, optional=True)
    original = {"routes": {"S06": route}, "rows": [row, dict(row, field="CLOSE:688001.SH")],
                "separate_topics": [topic, aux]}
    previous = {"groups": {"QUOTE_TIME_PENDING": {"positions": [1, 2]}}}
    return original, previous, {"002112": {"000988.SZ"}}


def test_watch_priority_and_topic_impact(monkeypatch):
    data, groups, watch = fixture(monkeypatch)
    rows, topics, effects = inv.make_rows(data, groups, watch)
    assert [r[1] for r in rows] == ["A", "B"]
    assert len(topics) == 2 and topics[1][1:3] == ["C", "OPTIONAL"]
    report = {"inventory_hash": digest(data), "rows": rows, "topics": topics, "effects": effects,
              "outputs": inv.OUTPUTS, "reason": inv.REASONS}
    item = inv.resolve(report, data, 1)
    assert item["effects"]["T1"].startswith("缺此") and item["effects"]["M6_V1"] == "不直接影响"
    assert set(inv.resolve(report, data, 2, topic=True)["effects"].values()) == {"不直接影响"}
    assert inv.resolve(report, data, 1, topic=True)["evidence"] == "f01-bond-calendar.json"
    assert inv.resolve(report, data, 1, topic=True)["next_step"] == "核对披露口径"
    for n in (0, -1, 3):
        with pytest.raises(ValueError):
            inv.resolve(report, data, n)
    data["rows"][0]["required_date"] = "2026-12-14"
    with pytest.raises(ValueError):
        inv.resolve(report, data, 1)


@pytest.mark.parametrize("failure", ["route", "missing", "repeated", "same_key", "unknown", "topic", "role", "period"])
def test_no_forged_coverage(monkeypatch, failure):
    data, groups, watch = fixture(monkeypatch)
    if failure == "route":
        data["rows"][0]["route"] = "H99"
    elif failure == "missing":
        groups["groups"]["QUOTE_TIME_PENDING"]["positions"].pop()
    elif failure == "repeated":
        groups["groups"]["QUOTE_TIME_PENDING"]["positions"].append(1)
    elif failure == "same_key":
        data["rows"][1] = deepcopy(data["rows"][0])
    elif failure == "unknown":
        groups["groups"] = {"NO_SUCH_OUTCOME": {"positions": [1, 2]}}
    elif failure == "topic":
        data["separate_topics"].pop()
    elif failure == "role":
        data["separate_topics"][0]["optional"] = True
    else:
        data["rows"][0]["affects"] = []
    with pytest.raises(ValueError):
        inv.make_rows(data, groups, watch)


def test_evidence_envelope_and_wrong_sha(tmp_path, monkeypatch):
    path = tmp_path / "envelope.json"
    path.write_text(json.dumps({"hash": digest({}), "payload": {"wrong": 1}}))
    with pytest.raises(ValueError):
        inv.read_proof(path)
    monkeypatch.setattr(inv, "LINK", tmp_path)
    key = sha256(b"abc").hexdigest()
    target = tmp_path / (key + ".json")
    target.write_bytes(b"abc")
    assert inv.read_blob(target, key, ".json") == b"abc"
    target.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        inv.read_blob(target, key, ".json")
    with pytest.raises(ValueError):
        inv.read_blob(path, key, ".json")


def test_notice_catalog_is_not_auto_complete_or_applicable():
    row = {"fund": "002112", "catalog_total": 2, "article_id": "AN1", "title_hint": "新增T类"}
    check = inv.notice_check([row], "002112", {"AN1", "AN3"})
    assert check["t_class"] == ["AN1"] and not check["complete"] and check["outside_first_page"] == 1
    assert inv.notice_check([row, dict(row, article_id="AN2")], "002112", set())["complete"]
    with pytest.raises(ValueError):
        inv.notice_check([row], "008888", set())
    with pytest.raises(ValueError):
        inv.notice_check([row, row], "002112", set())


@pytest.mark.parametrize(("field", "status", "result"), [
    ("CLOSE:CBA00203", "REVIEW_REQUIRED", "BOND"), ("CLOSE:000905.SH", "REVIEW_REQUIRED", "TRANSFER_PENDING"),
    ("discovery_discussion", "ACCESS_REQUIRED", "ACCESS_REQUIRED"), ("outcome_nav", "NOT_PUBLISHED", "NOT_PUBLISHED"),
    ("NOTICES", "REVIEW_REQUIRED", "NOTICE"), ("discovery_policy", "REVIEW_REQUIRED", "DIRECTORY"),
])
def test_remaining_queue(field, status, result):
    row = {"field": field, "old_status": status, "fund_code": "002112"}
    assert inv.reason_for(row, "FOLLOW_ORIGINAL") == result


def test_enrichment_requires_the_same_rating_month(monkeypatch):
    data, groups, watch = fixture(monkeypatch)
    data["rows"][0].update(field="rating_cost", output="评分", affects=[], old_status="NOT_ATTEMPTED")
    groups["groups"] = {"RATING_INPUTS": {"positions": [1]}, "QUOTE_TIME_PENDING": {"positions": [2]}}
    rows, topics, effects = inv.make_rows(data, groups, watch)
    report = {"rows": rows, "topics": topics, "effects": effects, "outputs": inv.OUTPUTS, "reason": inv.REASONS}
    detail = dict(data["rows"][0], calculation="缺归档", raw="条款待核", next_step="按份额核对原文")
    ratings = {"funds": {"002112": {"rows": [detail]}}}
    record = inv.enriched(report, data, ratings, 1)
    assert record["next_step"] == detail["next_step"] and record["dependency"] == "缺归档"
    detail["required_date"] = "2026-11-30"
    with pytest.raises(ValueError):
        inv.enriched(report, data, ratings, 1)
