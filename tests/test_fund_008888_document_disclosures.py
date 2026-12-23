"""模拟两份新报告在共用原件库里，正式签收另核本轮目录、正文、身份和预测授权。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from app.integrations.public_fund_reports import announcement_body_version
from app.services import fund_008888_auto_disclosures as auto
from app.services import fund_008888_document_content as content
from app.services import fund_008888_document_watch as watch
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import canonical, digest
from app.services.original_downloads import fetch_original
from tests.test_fund_008888_auto_disclosures import AT, CODE, ETF, _collect, _save
from tests.test_fund_008888_auto_disclosures import batch as batch


@pytest.fixture
def shared(batch, monkeypatch, tmp_path):
    root = tmp_path / ".local-runs"
    monkeypatch.setattr(auto.shared, "ROOT", root / "shared")
    owner = batch.doc["identity"]["owner_hash"]
    rules = []
    for code in (CODE, ETF):
        ref = batch.book["reports"][code]
        old = batch.material / auto.exposure.QUARTER[code][1] / "sources" / (ref["version"] + ".json")
        data = json.loads(old.read_bytes())
        title = "测试基金2026年第三季度报告"
        data["data"]["notice_title"] = title
        sample = batch.samples["notice_catalog_" + code]
        sample["rows"][-1]["title_hint"] = title
        key = digest([sample["url"], [AT.isoformat(), ""], "pilot-v3"])[:32]
        path = root / "daily-directory-samples/2026-12-21/0030" / (key + ".json")
        cached = auto.read(path)
        listed = cached["rows"][-1]
        listed["title_hint"] = title
        _save(path, cached)
        seen = datetime.fromisoformat(ref["received_at"])
        monkeypatch.setattr(auto.shared, "now", lambda seen=seen: seen)
        _, receipt = fetch_original(auto.BODY_URL, "json", 8_000_000, lambda data=data: canonical(data).encode(),
                                    params=auto.announcement_params(listed["article_id"]),
                                    version=announcement_body_version(title, ref["published_on"]))
        ref.update(url=listed["url"], version=receipt["sha256"])
        rule = content._rule(dict(source=content.FUND, entity=code, kind="FUND_REPORT"))
        rules.extend([rule, dict(rule, purpose="PREDICTION")])
    monkeypatch.setattr(auto.shared, "now", lambda: AT + timedelta(minutes=4))
    _save(batch.discovery, batch.doc)
    path = batch.folder / "fund-profiles.json"
    _save(path, {CODE: dict(auto.read(path)[CODE], market_portfolio=batch.book)})
    terms = dict(owner_hash=owner, use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True,
                 permissions=rules, auto_collect=True, valid_from="2026-10-01T00:00:00+08:00",
                 expires_at="2027-01-01T00:00:00+08:00", period_from="2026-09-30", period_through="2026-12-31")
    row = dict(source_id="test", source_code=content.FUND, enabled=True, authorized_api_names=["REPORT_BODY"],
               authorization_verified_at="2026-09-30T00:00:00+08:00", rate_limit_per_minute=60, retention_days=90)
    current = deepcopy(batch.book)
    monkeypatch.setattr(watch, "active_book", lambda at: current if at == AT else None)
    monkeypatch.setattr(watch, "_owner", lambda: owner)
    monkeypatch.setattr(watch, "_permits", lambda owner, at: content._Permissions(
        [dict(row, license_scope=json.dumps(terms))], owner, at))
    return terms


def test_same_day_originals_readback_and_grant_binding(batch, shared):
    rows = _collect(batch)
    for field in ("MATERIALS", "TARGET:159995", "prediction_exposure"):
        row = rows[field]
        assert row["status"] == "REUSED_VERIFIED", row
        assert all(s["access_version"] and s["raw_path"] == str(auto.shared.ROOT / "raw" / (s["raw_sha256"] + ".json"))
                   for s in row["public_sources"])
        if field != "prediction_exposure":
            assert row["observations"]["source"]["file"].startswith("raw/")
        evidence.validate_supplement_sources(dict(row, field=field), CODE, AT, batch.folder / "proof",
                                             canonical(row).encode())
    assert _collect(batch) == rows
    request = dict(source=content.FUND, kind="FUND_REPORT", entity=ETF, period=batch.book["as_of"])
    permit = watch._permits(shared["owner_hash"], AT)
    seen = datetime.fromisoformat(batch.book["reports"][ETF]["received_at"])
    assert permit(request, purpose="PREDICTION", received=seen) != permit(request, received=seen)
    assert not permit(request, purpose="PREDICTION", download=True, received=seen)
    assert not permit(request, purpose="PREDICTION")
    assert not permit(request, purpose="RATING", received=seen)


@pytest.mark.parametrize("cause", ["rolling_only", "expired", "other_owner", "wrong_period", "corrupt", "newer"])
def test_new_receipts_never_use_old_materials_as_fallback(batch, shared, cause, monkeypatch):
    if cause == "rolling_only":
        shared["permissions"] = [r for r in shared["permissions"]
                                 if r["purpose"] != "PREDICTION" or r["entity"] != "fund:" + ETF]
    elif cause == "expired":
        shared["expires_at"] = AT.isoformat()
    elif cause == "other_owner":
        monkeypatch.setattr(watch, "_owner", lambda: digest("different owner"))
    elif cause == "wrong_period":
        shared["period_from"] = "2026-10-01"
    elif cause == "corrupt":
        key = batch.book["reports"][ETF]["version"]
        (auto.shared.ROOT / "raw" / (key + ".json")).write_bytes(b"{}")
    else:
        original = auto._catalog

        def changed(doc, code, cutoff):
            items, proof = original(doc, code, cutoff)
            if code == ETF:
                items.insert(0, dict(items[0], article_id="AN" + "1" * 18, category="6", title_hint="更正三季度报告"))
            return items, proof

        monkeypatch.setattr(auto, "_catalog", changed)
    rows = _collect(batch)
    assert rows["TARGET:159995"]["status"] == rows["prediction_exposure"]["status"] == "REVIEW_REQUIRED"
    if cause in {"rolling_only", "corrupt", "newer"}:
        assert rows["MATERIALS"]["status"] == "REUSED_VERIFIED"
    if cause == "rolling_only":
        assert rows["TARGET:159995"]["observations"]["failures"]["report_" + ETF] == "DISCLOSURE_REPORT_ACCESS"
        assert "159995 定期报告尚未核准" in rows["prediction_exposure"]["summary"]
