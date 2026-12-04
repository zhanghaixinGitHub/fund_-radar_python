import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep

import pytest
from app.integrations import cninfo_exposure, public_fund_reports
from app.integrations.market_fund_reports import MarketReportClient, read_source
from app.services import fund_exposure_common as exposure
from app.services.fund_market_news import MarketNewsClient
from app.services.original_downloads import fetch_original, lookup_original
from scripts import fund_002112_data_completion_v1

URL = "https://public.example.org/fund/annual.pdf"
BODY = b"%PDF-initial"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(exposure, "ROOT", tmp_path)
    return tmp_path


def test_two_callers_download_once_and_receive_same_original(store):
    ready = Barrier(2, timeout=5)
    requests = []

    def download():
        requests.append(URL)
        sleep(0.05)
        return BODY

    def request():
        ready.wait()
        return fetch_original(URL, "pdf", 100, download)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: request(), range(2)))

    assert requests == [URL]
    assert first == second
    assert first[0] == BODY
    assert (store / first[1]["file"]).read_bytes() == BODY
    assert len(list((store / "raw").glob("*.pdf"))) == 1


def test_revised_version_and_mirror_share_content_without_replacing_first_copy(store):
    original, first = fetch_original(URL, "pdf", 100, lambda: BODY)
    correction = b"%PDF-corrected"
    revised, second = fetch_original(URL, "pdf", 100, lambda: correction, version="official correction")
    _, mirror = fetch_original("https://mirror.example.org/fund/annual.pdf", "pdf", 100, lambda: BODY)

    def no_network():
        pytest.fail("Same original version should be reused")

    assert fetch_original(URL, "pdf", 100, no_network) == (original, first)
    assert fetch_original(URL, "pdf", 100, no_network, version="official correction") == (revised, second)
    assert mirror["file"] == first["file"]
    assert (store / second["file"]).read_bytes() == correction
    assert len(list((store / "raw").glob("*.pdf"))) == 2


def test_unversioned_supplement_reuses_an_existing_identified_version(store):
    _, first = fetch_original(URL, "pdf", 100, lambda: BODY, version={"announcement": "A1"})

    def no_network():
        pytest.fail("The registered original must be checked before the network")

    raw, reused = fetch_original(URL, "pdf", 100, no_network)
    assert raw == BODY and reused["request_hash"] == first["request_hash"]
    assert reused["received_at"] == first["received_at"]
    assert reused["revision_check"] == "NO_NEW_VERSION_EVIDENCE"
    assert lookup_original(URL, "pdf", 100) == (raw, reused)
    assert len(list((store / "original-downloads").rglob("*.json"))) == 1

    corrected = b"%PDF-official-correction"
    fetch_original(URL, "pdf", 100, lambda: corrected, version={"announcement": "A2"})
    with pytest.raises(ValueError, match="ORIGINAL_DOWNLOAD_VERSION_REQUIRED"):
        fetch_original(URL, "pdf", 100, no_network)
    assert fetch_original(URL, "pdf", 100, no_network, version={"announcement": "A2"})[0] == corrected


def test_invalid_response_can_be_retried_but_registered_corruption_stops_reuse(store):
    with pytest.raises(ValueError, match="REPORT_RESPONSE_NOT_PDF"):
        fetch_original(URL, "pdf", 100, lambda: b"<html>upstream error</html>")

    assert not list((store / "original-downloads").rglob("*.json"))
    _, receipt = fetch_original(URL, "pdf", 100, lambda: BODY)
    (store / receipt["file"]).write_bytes(b"%PDF-changed")

    def no_network():
        pytest.fail("Corrupt evidence must not be silently replaced")

    with pytest.raises(ValueError, match="MATERIAL_SOURCE_VERSION_CHANGED"):
        fetch_original(URL, "pdf", 100, no_network)


def test_cninfo_profiles_share_pdf_but_check_catalog_separately(store, monkeypatch):
    url = "https://static.cninfo.com.cn/finalpage/2026-09-01/test.pdf"
    requests = []

    def download(self, target, params, limit):
        requests.append(target)
        return BODY if target == url else b'{"announcements":[]}'

    monkeypatch.setattr(cninfo_exposure.PublicClient, "_download", download)
    clients = [cninfo_exposure.PublicClient(cache_period=period) for period in ("first", "second")]
    seen = []
    try:
        for label, client in enumerate(clients):
            monkeypatch.setattr(cninfo_exposure, "SUPPLEMENT", store / f"module-{label}")
            seen.append(client.fetch(url, reuse=False))
            client.fetch(cninfo_exposure.QUERY, {"pageNum": 1}, reuse=False)
    finally:
        for client in clients:
            client.close()

    assert requests == [url, cninfo_exposure.QUERY, cninfo_exposure.QUERY]
    assert seen[0] == seen[1]
    assert len(list((store / "raw").glob("*.pdf"))) == 1


def test_market_report_news_and_peer_share_body_and_keep_revised_version(store, monkeypatch):
    article, code = "AN202403301629177879", "005187"
    entry = {"id": article, "title": "长安鑫兴2023年年度报告", "published": "2024-03-30"}
    monkeypatch.setattr(public_fund_reports, "ROOT", store)
    monkeypatch.setattr(public_fund_reports, "STORE", store / "peers")
    requests = []

    def response(title):
        return json.dumps({"success": 1, "data": {
            "art_code": article, "notice_title": title, "notice_date": entry["published"],
            "security": [{"stock": code}], "notice_content": "正文" * 800,
        }}).encode()

    original = response(entry["title"])
    correction = {**entry, "title": entry["title"] + "（更正）"}
    corrected = response(correction["title"])
    replies = iter((original, corrected))

    def download(*_args, **_kw):
        requests.append(1)
        return next(replies)

    market = MarketReportClient(store / "market")
    news = MarketNewsClient(store / "news")
    peer = public_fund_reports.ReportClient("test")
    monkeypatch.setattr(market, "_get", download)
    monkeypatch.setattr(news, "_get", download)
    monkeypatch.setattr(peer, "_download", download)
    try:
        first = market.body(code, entry)
        news_item = news.news_body(code, entry)
        params = public_fund_reports.announcement_params(article)
        version = public_fund_reports.announcement_body_version(entry["title"], entry["published"])
        _, peer_ref = peer.get(public_fund_reports.BODY_URL, params, version=version, fund_code=code)
        assert requests == [1]
        assert first["sha256"] == news_item["source"]["sha256"] == peer_ref["sha256"]
        assert first["received_at"] == news_item["received_at"] == peer_ref["received_at"]
        second = market.body(code, correction)
        assert requests == [1, 1]
        assert read_source(market.root, first) == original
        assert read_source(market.root, second) == corrected
        assert len(list((store / "raw").glob("*.json"))) == 2
    finally:
        for client in (market, news, peer):
            client.close()


def test_old_saved_attachment_is_registered_without_downloading_or_copying(store):
    from os.path import samefile

    old = store / "old-report.pdf"
    old.write_bytes(BODY)
    sha = exposure.content_digest(BODY)
    first_seen = "2026-09-30T11:00:00+08:00"
    raw, receipt = fetch_original(
        URL, "pdf", 100, lambda: pytest.fail("known original must not be downloaded"),
        existing=lambda: (old, sha, first_seen),
    )
    assert raw == BODY and receipt["received_at"] == first_seen
    assert samefile(old, store / receipt["file"])


def test_market_report_reuses_a_verified_legacy_peer_receipt(store, monkeypatch):
    from os.path import samefile

    article, code = "AN202403301629177879", "005187"
    entry = {"id": article, "title": "长安鑫兴2023年年度报告", "published": "2024-03-30"}
    params = public_fund_reports.announcement_params(article)
    monkeypatch.setattr(public_fund_reports, "ROOT", store)
    monkeypatch.setattr(public_fund_reports, "STORE", store / "peers")
    original = json.dumps({"success": 1, "data": {
        "art_code": article, "notice_title": entry["title"], "notice_date": entry["published"],
        "security": [{"stock": code}], "notice_content": "正文" * 800,
    }}).encode()
    old = store / "legacy-body.json"
    old.write_bytes(original)
    first_seen = "2026-09-30T11:00:00+08:00"
    exposure.save(public_fund_reports.peer_body_receipt(params), {
        "url": public_fund_reports.BODY_URL, "params": params, "file": old.name,
        "sha256": exposure.content_digest(original), "received_at": first_seen,
    })
    market = MarketReportClient(store / "market")
    monkeypatch.setattr(market, "_get", lambda *_: pytest.fail("known legacy body must be reused"))
    try:
        receipt = market.body(code, entry)
        assert receipt["received_at"] == first_seen
        assert samefile(old, receipt["file"])
        assert read_source(market.root, receipt) == original
    finally:
        market.close()


def test_manual_supplement_reuses_registered_exchange_attachment(store, monkeypatch):
    url = "https://disc.static.szse.cn/download/report.pdf"
    _, proof = fetch_original(url, "pdf", 100, lambda: BODY)
    output = store / "manual"
    output.mkdir()
    monkeypatch.setattr(fund_002112_data_completion_v1, "OUT", output)
    fund_002112_data_completion_v1.save(
        output / "collection-contract.json",
        {"incremental_limits": {"historical": 0}, "max_total_new_bytes": 100, "interval_seconds": 0},
    )
    result = fund_002112_data_completion_v1.fetch(url, "historical", 100)
    assert result["ok"] and not result["shared_download"]
    assert result["path"] == str(store / proof["file"])
    assert result["received_at"] == proof["received_at"]
    assert not (output / "requests").exists()


def test_truncated_report_does_not_register_as_a_complete_original(store, monkeypatch):
    monkeypatch.setattr(public_fund_reports, "ROOT", store)
    monkeypatch.setattr(public_fund_reports, "STORE", store / "peers")
    article, code = "AN202403301629177879", "005187"
    params = public_fund_reports.announcement_params(article)
    replies = iter(("truncated", "full text " * 200))
    requests = []

    def download(*_args, **_kw):
        requests.append(1)
        return json.dumps({"success": 1, "data": {"art_code": article, "notice_content": next(replies)}}).encode()

    client = public_fund_reports.ReportClient("retry")
    monkeypatch.setattr(client, "_download", download)
    try:
        with pytest.raises(ValueError, match="REPORT_BODY_EMPTY_OR_TRUNCATED"):
            client.get(public_fund_reports.BODY_URL, params, version="published", fund_code=code)
        assert not list((store / "original-downloads").rglob("*.json"))
        assert client.get(public_fund_reports.BODY_URL, params, version="published", fund_code=code)[0]["success"] == 1
        assert requests == [1, 1]
    finally:
        client.close()
