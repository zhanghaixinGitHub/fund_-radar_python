"""只读离线小样本，验证预测和补件使用同一原件与时点规则。"""

import json
from datetime import datetime
from hashlib import sha256

import pytest
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.prediction_review_v2 import validate_review_v2
from app.services.prediction_window_v2 import POLICY
from tests.test_prediction_review_v2 import sample

OPEN = "2026-12-17T00:00:00+08:00"
CUTOFF = datetime.fromisoformat("2026-12-17T07:00:00+08:00")
PRICE = {"trade_date": "2026-12-16", "symbol": "us.NDX", "currency": "USD", "close": 25951.63}
TENCENT = {"code": 0, "data": {"us.NDX": {"day": [["2026-12-16", "2", "25951.63", "3", "1", "20"]]}}}
READ = [{"kind": "FACT", "ref": "market"}]


def body_in(doc, body):
    text = json.dumps(body)
    doc.update(body=text, source_hash=digest(text), body_hash=digest(text))


@pytest.fixture
def quote(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "SOURCE_ROOT", tmp_path)

    def make(raw=TENCENT, body=PRICE, *, code="017437", kind="MARKET_DATA", host="web.ifzq.gtimg.cn"):
        source = tmp_path / "response.json"
        original = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
        source.write_bytes(original)
        doc = {
            "id": "close", "kind": kind, "url": f"https://{host}/quotes",
            "raw_path": str(source), "raw_sha256": sha256(original).hexdigest(),
            "published_date": "2026-12-16", "published_at": "2026-12-16T16:10:00-05:00",
            "available_at": "2026-12-17T07:05:00+08:00",
        }
        body_in(doc, body)
        return {"fund_code": code, "facts": {"market": {"source_refs": ["close"]}}, "documents": [doc]}

    return make


@pytest.mark.parametrize("code", ["002112", "008888", "017437"])
def test_strict_only_for_new_window(code):
    assert evidence.strict_daily_evidence(code, CUTOFF)
    prior = {"window_open_at": "2026-12-16T00:00:00+08:00"}
    assert not evidence.strict_daily_evidence(code, CUTOFF, window=prior)
    assert not evidence.strict_daily_evidence("000001", CUTOFF)


def test_source_local_day_or_clock_required():
    doc = {"published_date": "2026-12-16"}
    assert public_by_cutoff(doc, CUTOFF)
    assert not public_by_cutoff(doc, CUTOFF, overseas=True)
    doc["available_at"] = "2026-12-17T07:00:00+08:00"
    assert public_by_cutoff(doc, CUTOFF, overseas=True)
    doc["published_at"] = "2026-12-16T23:00:01+00:00"
    assert not public_by_cutoff(doc, CUTOFF)
    doc["published_at"] = "2026-12-16T18:00:00"
    assert not public_by_cutoff(doc, CUTOFF)
    assert not public_by_cutoff({}, CUTOFF)


@pytest.mark.parametrize(("changes", "error"), [
    ({"url": ""}, "URL_REQUIRED"),
    ({"raw_path": ""}, "ORIGINAL_IDENTITY"),
    ({"body_hash": "1" * 64}, "SOURCE_IDENTITY"),
    ({"raw_sha256": "0" * 64}, "DIGEST_MISMATCH"),
    ({"published_at": None}, "NOT_VISIBLE"),
    ({"raw_path": r"D:\other\DISCOVERY.json"}, "DIRECTORY_IS_NOT"),
    ({"raw_source": {"file": "old/daily-directory-samples/q.json"}}, "DIRECTORY_IS_NOT"),
    ({"source_path": "old/%64iscovery.json"}, "DIRECTORY_IS_NOT"),
])
def test_fact_reference_requires_verifiable_raw_source(quote, changes, error):
    data = quote()
    data["documents"][0].update(changes)
    with pytest.raises(ValueError, match=error):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


@pytest.mark.parametrize(("refs", "error"), [
    ([], "FACT_SOURCE_REQUIRED"), (["close", "absent"], "SOURCE_UNRESOLVED"),
])
def test_all_fact_references_must_resolve(quote, refs, error):
    data = quote()
    data["facts"]["market"]["source_refs"] = refs
    with pytest.raises(ValueError, match=error):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


def test_raw_tencent_replay_detects_substitutions_and_copied_discovery(quote):
    data = quote()
    evidence.validate_reading_evidence(data, READ, CUTOFF)
    for bad in ({"close": 25951.62}, {"currency": "CNY"}, {"trade_date": "2026-12-15"}, {"symbol": "us.AAPL"}):
        body_in(data["documents"][0], {**PRICE, **bad})
        with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
            evidence.validate_reading_evidence(data, READ, CUTOFF)
    data = quote({**TENCENT, "copy": {"evidence_eligible": False}})
    with pytest.raises(ValueError, match="DIRECTORY_IS_NOT"):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


def test_indirect_market_fact_needs_post_close_publication(quote):
    data = quote()
    data["documents"][0]["published_at"] = "2026-12-16T15:59:59-05:00"
    with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


def test_cfets_previous_beijing_day_and_matching_value(quote):
    raw = {"head": {"rep_code": "200"}, "data": {"searchlist": ["USD/CNY"]},
           "records": [{"date": "2026-12-16", "values": ["6.7066"]}]}
    fx = {"date": "2026-12-16", "USD_CNY": 6.7066}
    data = quote(raw, fx, kind="FX_REFERENCE_DATA", host="www.chinamoney.com.cn")
    doc = data["documents"][0]
    doc.pop("published_at")
    evidence.validate_reading_evidence(data, READ, CUTOFF)
    body_in(doc, {**fx, "USD_CNY": 6.7067})
    with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


def test_treasury_matches_original_and_publication_time(quote):
    xml = b"""<feed><entry><id>daily_treasury_real_yield_curve</id>
        <NEW_DATE>2026-12-16</NEW_DATE><TC_10YEAR>2.78</TC_10YEAR>
        <updated>2026-12-16T21:10:00+00:00</updated></entry></feed>"""
    row = {"trade_date": "2026-12-16", "real_10y_pct": 2.78, "updated_at": "2026-12-17T05:10:00+08:00"}
    data = quote(xml, row, host="home.treasury.gov")
    evidence.validate_reading_evidence(data, READ, CUTOFF)
    body_in(data["documents"][0], {**row, "real_10y_pct": 2.99})
    with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


@pytest.mark.parametrize("code", ["002112", "008888"])
def test_tushare_multiday_original_must_cover_every_quote(quote, code):
    rows = [["159995.SZ", "20261216", 1.45], ["159995.SZ", "20261215", 1.40]]
    fields = ["ts_code", "trade_date", "close"]
    raw = {"code": 0, "data": {"fields": fields, "items": rows}}
    body = [dict(zip(fields, row, strict=True)) for row in rows]
    data = quote(raw, body, code=code, host="api.tushare.pro")
    evidence.validate_reading_evidence(data, READ, CUTOFF)
    body[1]["close"] = 1.49
    body_in(data["documents"][0], body)
    with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
        evidence.validate_reading_evidence(data, READ, CUTOFF)


def test_supplement_mixed_sources_cannot_borrow_single_proof(quote, tmp_path):
    source = quote()["documents"][0]
    proof = tmp_path / "response.json"
    row = {"evidence_ref": str(proof), "evidence_sha256": source["raw_sha256"], "public_sources": [source]}
    evidence.validate_supplement_sources(row, "017437", CUTOFF, proof, proof.read_bytes())
    row["public_sources"].append({"url": "https://example.org/report", "published_date": "2026-12-01"})
    with pytest.raises(ValueError, match="ORIGINAL_IDENTITY"):
        evidence.validate_supplement_sources(row, "017437", CUTOFF, proof, proof.read_bytes())
    with pytest.raises(ValueError, match="DIRECTORY_IS_NOT"):
        evidence.validate_supplement_sources(row, "017437", None, proof, b'{"evidence_eligible":false}')
    cached = {"payload": {"url": source["url"], "observed_at": OPEN, "rows": [], "response_sha256": "a" * 64}}
    with pytest.raises(ValueError, match="DIRECTORY_IS_NOT"):
        evidence.validate_supplement_sources(row, "017437", None, proof, json.dumps(cached).encode())


@pytest.mark.parametrize(("code", "field"), [
    ("002112", "MATERIALS"), ("008888", "TARGET:159995"), ("017437", "FX"), ("017437", "CLOSE:NDX.US"),
])
def test_core_supplement_cannot_delete_cutoff(code, field, tmp_path):
    with pytest.raises(ValueError, match="WORKER_SOURCE_CUTOFF"):
        evidence.validate_supplement_sources({"field": field}, code, None, tmp_path / "data.json", b"{}")
    evidence.validate_supplement_sources({"field": "advice_ledger"}, code, None, tmp_path / "account.json", b"{}")


def test_merge_rejects_date_only_in_new_york_before_writing(quote, tmp_path, monkeypatch):
    from app.services import fund_daily_commander as commander
    from app.services.fund_materials_store import versioned_save
    from tests.test_fund_daily_commander import state

    source = quote()["documents"][0]
    current = state(["017437"])
    current["window"].update(generation_policy=POLICY, window_open_at=OPEN)
    current["checked_at"] = "2026-12-17T07:06:00+08:00"
    task = {"fund_code": "017437", "field": "CLOSE:NDX.US", "required_date": "2026-12-16",
            "information_cutoff": CUTOFF.isoformat()}
    versioned_save(tmp_path / "supplement-catalog.json",
                   {"job_id": "same-run", "window": current["window"], "tasks": [task]})
    versioned_save(tmp_path / "source-rechecks.json", {"job_id": "same-run", "items": []})
    row = {**task, "status": "NEW_VERIFIED", "summary": "已核原件", "next_source": "下一次收盘",
           "attempted_source": "公开报价", "attempted_at": current["checked_at"], "observations": PRICE,
           "evidence_ref": source["raw_path"], "evidence_sha256": source["raw_sha256"],
           "public_sources": [{"url": source["url"], "published_date": "2026-12-16"}]}
    package = {"identity": commander.identity(current), "fund_code": "017437", "reviewed_by": "test", "items": [row]}
    saved = []
    monkeypatch.setattr(commander, "publish_material_rows", lambda *args: saved.append(args[-1]))
    with pytest.raises(ValueError, match="NOT_VISIBLE"):
        commander.merge_worker_receipt(tmp_path, current, package, project=tmp_path)
    assert not saved
    row["public_sources"][0]["published_at"] = source["published_at"]
    row["observations"] = {**PRICE, "close": PRICE["close"] + 1}
    with pytest.raises(ValueError, match="MARKET_ORIGINAL_MISMATCH"):
        commander.merge_worker_receipt(tmp_path, current, package, project=tmp_path)
    assert not saved
    row["observations"] = PRICE
    commander.merge_worker_receipt(tmp_path, current, package, project=tmp_path)
    assert saved == [[row]]


@pytest.mark.parametrize("code", ["002112", "008888"])
def test_publication_rejects_relaxed_cutoff_and_untraceable_fact(code):
    packet, data, review = sample()
    packet.update(fund_code=code, captured_at="2026-12-17T01:05:00+08:00", source_cutoff="2026-12-17T01:00:00+08:00")
    data.update(fund_code=code, forecast_calendar_verified=True, information_cutoff="2026-12-17T00:30:00+08:00",
                window={"generation_policy": POLICY, "window_open_at": OPEN, "base_nav_date": "2026-12-17"})
    review.update(fund_code=code, packet_hash=digest(packet))
    doc = data["documents"][0]
    doc.update(codes=[code], body_scope="FULL_TEXT", body_hash=digest(doc["body"]), source_hash=digest(doc["body"]),
               url="https://example.org/report")
    for fact in data["facts"].values():
        fact["source_refs"] = ["own"]
    from app.commands.fund_daily_analysis import prepare

    with pytest.raises(ValueError, match="DAILY_FUND_ANALYSIS_REQUIRED"):
        validate_review_v2(packet, data, review)
    section = prepare(data, reviews=[review])["fund_analysis"]["T1"]
    for key, topic in section["topics"].items():
        topic.update(effect=f"对{key}专项暂缺的数据，需跟进当期证据再查。", refs=["down"])
    section["gap_cases"] = dict.fromkeys(section["gap_cases"], 0)
    review["fund_analysis"] = section
    assert validate_review_v2(packet, data, review).decision == "UP"
    data["facts"]["down"]["source_refs"] = []
    with pytest.raises(ValueError, match="FACT_SOURCE_REQUIRED"):
        validate_review_v2(packet, data, review)
    data["information_cutoff"] = "2026-12-17T00:45:00+08:00"
    with pytest.raises(ValueError, match="INFORMATION_CUTOFF_INVALID"):
        validate_review_v2(packet, data, review)
