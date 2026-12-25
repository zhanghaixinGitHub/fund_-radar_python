"""所有请求均由 MockTransport 处理。不给目录解析器连接真实来源或下载正文的机会。"""

import json
from hashlib import sha256
from time import monotonic

import httpx
import pytest
from app.services import fund_008888_document_catalog as catalog

FUND = "EASTMONEY_FUND:008888"
STOCK = "EASTMONEY_STOCK:688498.SH"
GOV = "GOV:gov"
BIS = "BIS:bis"
SYMBOLS = ["688498.SH", "300308.SZ"]


def _article(index):
    return "AN" + str(index).zfill(18)


def _fund(page=1, indexes=(1,), *, total=None, code="008888", title="华夏2026年第4季度报告（修订版）"):
    entries = [dict(ID=_article(i), FUNDCODE=code, TITLE=title, NEWCATEGORY="3", PUBLISHDATEDesc="2027-01-22",
                    VERSION=2) for i in indexes]
    return dict(ErrCode=0, Data=entries, PageIndex=page, TotalCount=len(entries) if total is None else total)


def _stock(code="688498"):
    return dict(success=1, data=dict(page_index=1, page_size=100, total_hits=1, list=[
        dict(art_code=_article(7), codes=[{"stock_code": code}], title="关于中标合同验收的更正公告",
             notice_date="2026-12-22", display_time="2026-12-21 19:10:00:000")]))


def _bis():
    return dict(count=1, results=[dict(
        document_number="2026-25903", publication_date="2026-12-21", type="Rule",
        html_url="https://www.federalregister.gov/documents/2026/12/21/2026-25903/report-correction",
        title="Export Regulations; Correction", agencies=[dict(slug="industry-and-security-bureau")])])


def _run(handler, *, only=(FUND,), guard=lambda: None, deadline=None, **kwargs):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        pages = list(catalog.discover(SYMBOLS, client=client, guard=guard, only=only,
                                      deadline=monotonic() + 60 if deadline is None else deadline, **kwargs))
        assert not client.is_closed
        return pages


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    calls = []
    monkeypatch.setattr(catalog, "sleep", calls.append)
    return calls


def test_all_groups_only_use_public_catalogs_and_do_not_request_body(waits):
    requests = []

    def handler(request):
        requests.append(request)
        url = request.url
        assert request.method == "GET" and max(request.extensions["timeout"].values()) <= 4
        if url.path == "/f10/JJGG":
            assert request.headers["Referer"] == "https://fundf10.eastmoney.com/"
            return httpx.Response(200, json=_fund(code=url.params["fundcode"]))
        if url.path == "/api/security/ann":
            return httpx.Response(200, json=_stock(url.params["stock_list"]))
        if url.host == "www.gov.cn":
            return httpx.Response(200, json=[
                dict(URL="/zhengce/202612/index.htm", TITLE="列表", DOCRELPUBTIME="2026-12-21"),
                dict(URL="/zhengce/content/202612/content_12.htm?utm=ad", TITLE="政策", DOCRELPUBTIME="2026-12-21")])
        if url.host == "www.ndrc.gov.cn":
            html = """<title>新闻发布-国家发展和改革委员会</title>
               <li><a href="./202612/t20261219_341.html">通知</a><span>2026/12/19</span></li>"""
            return httpx.Response(200, text=html)
        if url.path == "/api/v1/documents.json":
            return httpx.Response(200, json=_bis())
        pytest.fail("不是公开索引")

    pages = _run(handler, only=None)
    assert len(requests) == len(pages) == 8
    assert tuple(p["group"] for p in pages) == catalog.groups(SYMBOLS)
    assert all(0 < wait <= .351 for wait in waits) and len(waits) == 3
    assert all(len(p["response_sha256"]) == 64 and not p["evidence_eligible"] for p in pages)
    rows = {p["group"]: p["rows"][0] for p in pages}
    assert all(not row["evidence_eligible"] for row in rows.values())
    assert rows[FUND]["entity"] == "008888" and rows[FUND]["period"] == "2026-12-31"
    assert rows[FUND]["version"] == "2" and rows[FUND]["kind"] == "FUND_REPORT" and rows[FUND]["revision"]
    assert rows["EASTMONEY_FUND:159995"]["url"] == f"https://fund.eastmoney.com/gonggao/159995,{_article(1)}.html"
    stock = rows[STOCK]
    assert stock["entity"] == SYMBOLS[0] and stock["kind"] == "ORDER" and stock["revision"]
    assert stock["published_on"] == "2026-12-22" and stock["published_at"] == "2026-12-21T19:10:00+08:00"
    assert stock["url"] == f"https://data.eastmoney.com/notices/detail/688498/{_article(7)}.html"
    assert rows[GOV]["doc_id"] == "content_12" and "?" not in rows[GOV]["url"]
    assert rows["NDRC:ndrc"]["doc_id"] == "t20261219_341" and rows["NDRC:implementation"]["section"] == "implementation"
    assert rows[BIS]["entity"] == "POLICY" and rows[BIS]["doc_id"] == "2026-25903" and rows[BIS]["revision"]
    assert all(r["version"] is None for r in rows.values() if r["kind"] != "FUND_REPORT")


@pytest.mark.parametrize(("title", "kind", "day"), [
    ("2026年第三季度报告更正公告", "COMPANY_REPORT", "2026-09-30"),
    ("2026年半年度报告", "COMPANY_REPORT", "2026-06-30"),
    ("2026年第一季度报告和2026年第三季度报告更正公告", "COMPANY_REPORT", None),
    ("2026年年度报告提示性公告", "NOTICE", None),
    ("兆易创新:兆易创新关于统一采用中国企业会计准则编制财务报告及境外审计机构辞任的公告", "NOTICE", None),
    ("关于采用企业会计准则编制财务报告的公告", "NOTICE", None),
    ("关于采用企业会计准则编制财务报告的更正公告", "COMPANY_REPORT", None),
    ("关于执行企业会计准则编制财务报告及前期会计差错追溯调整的公告", "COMPANY_REPORT", None),
    ("2026年第三季度财务报告更正公告", "COMPANY_REPORT", None),
    ("2026年三季报", "COMPANY_REPORT", "2026-09-30"),
    ("2025年年度报告摘要", "NOTICE", None),
    ("销售合同履行进展", "ORDER", None),
])
def test_period_uses_report_title_not_publication_day(title, kind, day):
    assert catalog._classify("EASTMONEY_STOCK", title) == (kind, day)
    assert catalog._classify("EASTMONEY_FUND", "2026年招募说明书（更新）") == ("TERMS", None)


def test_holiday_gap_reads_entire_pages_with_matching_original_hash_and_revised_metadata():
    originals = {}

    def handler(request):
        page = int(request.url.params["pageIndex"])
        rows = _fund(page, (11, 10, 9) if page == 1 else (8, 7, 6), total=10)
        originals[page] = json.dumps(rows, ensure_ascii=False).encode()
        return httpx.Response(200, content=originals[page])

    first, second = _run(handler, anchors={FUND: [_article(n) for n in (9, 8, 7)]})
    assert first["status"] == "PARTIAL" and first["more"] and not first["anchor_found"]
    assert second["status"] == "OK" and not second["more"] and second["coverage"] == "ANCHOR_FOUND"
    assert second["rows"][-1]["doc_id"] == _article(6) and second["rows"][0]["revision"]
    assert second["response_sha256"] == sha256(originals[2]).hexdigest()


def test_initial_sample_reorder_missing_anchor_count_drift_and_duplicate_page_are_not_complete():
    def fetch(doc):
        return _run(lambda req: httpx.Response(200, json=doc))

    one, = fetch(_fund(total=2))
    assert one["coverage"] == "INITIAL_SAMPLE" and not one["more"]
    one, = _run(lambda req: httpx.Response(200, json=_fund(indexes=(2, 1, 3))), anchors={
        FUND: [_article(1), _article(2), _article(3)]})
    assert one["status"] == "PARTIAL" and one["reason"] == "ANCHOR_REORDERED" and len(one["rows"]) == 3
    for next_page in (_fund(2, (3,), total=3), _fund(2, (2,), total=4)):
        docs = iter([_fund(indexes=(3,), total=3), next_page])
        _, last = _run(lambda req, items=docs: httpx.Response(200, json=next(items)), anchors={FUND: [_article(2)]})
        assert last["status"] == "PARTIAL" and not last["more"] and not last["rows"]
    docs = iter(_fund(i, (i,), total=4) for i in range(1, 4))
    pages = _run(lambda req: httpx.Response(200, json=next(docs)), anchors={FUND: _article(4)})
    assert len(pages) == 3 and pages[-1]["reason"] == "ANCHOR_MISSING" and not pages[-1]["more"]


def test_policy_preserves_long_titles_and_rejects_one_id_with_two_versions():
    record = dict(URL="/zhengce/202612/content_1.htm", TITLE="政策" * 80 + "修订", DOCRELPUBTIME="2026-12-21")
    page, = _run(lambda req: httpx.Response(200, json=[record]), only=[GOV], anchors={GOV: ["content_1"]})
    assert page["anchor_found"] and page["rows"][0]["title"] == record["TITLE"] and page["rows"][0]["revision"]
    page, = _run(lambda req: httpx.Response(200, json=[record, dict(record, TITLE="冲突标题")]), only=[GOV])
    assert page["status"] == "ERROR" and not page["rows"]


def test_reordering_is_not_an_excuse_to_skip_later_pages():
    docs = iter([_fund(1, (3, 2), total=4), _fund(2, (1, 4), total=4)])
    first, last = _run(lambda req: httpx.Response(200, json=next(docs)), anchors={
        FUND: [_article(i) for i in (1, 2, 3)]})
    assert first["more"] and last["reason"] == "ANCHOR_REORDERED" and not last["anchor_found"]
    assert last["rows"][-1]["doc_id"] == _article(4)


def test_time_budget_expires_between_requests_without_an_extra_sleep_or_request(waits, monkeypatch):
    now = monotonic()
    monkeypatch.setattr(catalog, "monotonic", lambda: now)
    requests = []

    def handler(request):
        requests.append(request.url)
        return httpx.Response(200, json=_fund(total=3))

    first, last = _run(handler, deadline=now + .3, anchors={FUND: [_article(3)]})
    assert first["more"] and last["reason"] == "TIME_BUDGET" and not last["more"] and not waits
    assert len(requests) == 1


@pytest.mark.parametrize("status", [401, 403, 429])
def test_host_refusal_not_retried_other_hosts_can_continue(status):
    requests = []

    def handler(request):
        requests.append(request.url.host)
        if request.url.host == "www.federalregister.gov":
            return httpx.Response(200, json=_bis())
        return httpx.Response(status)

    pages = _run(handler, only=[FUND, "EASTMONEY_FUND:159995", BIS])
    assert len(requests) == 2 and [p["status"] for p in pages] == ["RESTRICTED", "RESTRICTED", "OK"]
    assert pages[1]["reason"] == "ACCESS_STOPPED" and not pages[1]["more"]


def test_invalid_groups_codes_and_guard_stop_before_network():
    def reject():
        raise ValueError("guard stopped")

    with pytest.raises(ValueError, match="guard stopped"):
        _run(lambda req: pytest.fail(), guard=reject)
    with pytest.raises(ValueError, match="GROUP_OR_LIMIT"):
        _run(lambda req: pytest.fail(), only=["EASTMONEY_FUND:002112"])
    for scope in (["688498.SZ"], ["688498.SH", "688498.SH"], ["123456.SH&foo=1"]):
        with pytest.raises(ValueError, match="STOCK_SCOPE"):
            catalog.groups(scope)
    assert not _run(lambda req: pytest.fail(), only=[])
    expired, = _run(lambda req: pytest.fail(), deadline=monotonic() - 1)
    assert expired["status"] == "ERROR" and expired["reason"] == "TIME_BUDGET" and not expired["more"]


def test_second_page_network_failure_is_terminal_and_does_not_leak_exception():
    def handler(request):
        if request.url.params["pageIndex"] == "1":
            return httpx.Response(200, json=_fund(total=2))
        raise httpx.ReadTimeout("sensitive")

    first, last = _run(handler, anchors={FUND: _article(2)})
    assert first["more"] and last["status"] == "ERROR" and not last["more"]
    assert last["reason"] == "NETWORK_FAILURE" and "sensitive" not in str(last)


def test_mismatched_issuer_page_untrusted_detail_redirect_and_size_limit_are_rejected():
    invalid = _bis()
    invalid["results"][0]["html_url"] = "https://www.federalregister.gov/documents/2026/12/21/2026-25903/../other"
    for group, response in [(FUND, httpx.Response(200, json=_fund(code="159995"))),
                            (FUND, httpx.Response(200, json=_fund(2))),
                            (STOCK, httpx.Response(200, json=_stock("300308"))),
                            (BIS, httpx.Response(200, json=invalid)),
                            (BIS, httpx.Response(302, headers={"Location": "https://invalid.example/body"})),
                            (GOV, httpx.Response(200, content=b"x" * (catalog.directories.MAX_BYTES + 1)))]:
        result, = _run(lambda req, value=response: value, only=[group])
        assert result["status"] == "ERROR" and not result["rows"] and not result["more"]
