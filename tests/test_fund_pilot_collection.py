import json
from datetime import datetime

import httpx
import pytest
from app.integrations import fund_pilot_events as events
from app.integrations import fund_pilot_markets as markets
from app.integrations.fund_pilot_authorized import select_rows
from app.integrations.fund_pilot_profiles import fund_sections, fund_series, fund_tables
from app.integrations.fund_public_directories import fetch_sample
from app.services import fund_pilot_collection as collector
from app.services.fund_pilot_analysis import breadth, exposure, research_changes, summarize
from bs4 import BeautifulSoup

CUT = datetime.fromisoformat("2026-12-11T00:30:00+08:00")


def test_fund_announcement_page_identity_and_calendar():
    item = {
        "FUNDCODE": "017437",
        "ID": "AN202612101832536442",
        "NEWCATEGORY": "6",
        "PUBLISHDATEDesc": "2026-12-10",
        "TITLE": "关于2027年开放日的提示性公告",
    }
    doc = {"ErrCode": 0, "PageIndex": 1, "Data": [item], "TotalCount": 780}
    result = events.fund_announcements(raw(doc), "017437")
    assert result[0]["stage_hints"] == ["开放安排"] and result[0]["catalog_total"] == 780
    with pytest.raises(ValueError):
        events.fund_announcements(raw(doc), "008888")
    with pytest.raises(ValueError):
        events.fund_announcements(raw({**doc, "Data": [item, item]}), "017437")


def test_notice_merging_and_access_stop(tmp_path, monkeypatch):
    urls = []

    def reply(request):
        urls.append(str(request.url))
        if request.url.host == "api.fund.eastmoney.com":
            row = {
                "FUNDCODE": "017437",
                "ID": "AN202612101832536442",
                "NEWCATEGORY": "6",
                "PUBLISHDATEDesc": "2026-12-12",
                "TITLE": "未来公告",
            }
            return httpx.Response(200, json={"ErrCode": 0, "PageIndex": 1, "TotalCount": 1, "Data": [row]})
        return httpx.Response(429)

    monkeypatch.setattr(collector, "exposure", lambda *_: {"watch": []})
    monkeypatch.setattr(collector, "sleep", lambda *_: None)
    initial = {
        "017437": {
            "status": "SAMPLE",
            "url": "https://fund.eastmoney.com/017437.html",
            "observed_at": CUT.isoformat(),
            "response_sha256": "a" * 64,
            "sections": {
                "fund_notices": [{"article_id": "AN202612101832536442"}, {"article_id": "AN202612103951444594"}]
            },
        }
    }
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        result = collector.gather(client, "017437", CUT, initial, tmp_path, lambda: CUT, lambda: None)
    assert result["samples"]["notice_catalog_017437"]["status"] == "ONLY_LATE"
    assert [r["article_id"] for r in result["samples"]["fund_notices_017437"]["rows"]] == ["AN202612103951444594"]
    assert sum("fundf10.eastmoney.com" in u for u in urls) == 1
    assert not any("/gonggao/" in u for u in urls)


def raw(obj):
    return json.dumps(obj, ensure_ascii=False).encode()


def report(code, pct, stamp="2026-10-27", end="2026-09-30"):
    return {
        "id": "id-" + code,
        "sourceUrl": "https://example.org/report",
        "endDate": end,
        "publishedDate": stamp,
        "holdings": [{"stockCode": "688256.SH", "stockName": "寒武纪", "weightPct": pct}],
        "investmentGroups": [
            {
                "name": "基金持仓",
                "holdings": [
                    {"stockName": "华夏国证半导体芯片交易型开放式指数证券投资基金", "stockCode": "", "weightPct": 92.3}
                ],
            }
        ],
    }


def test_two_layer_uses_date_and_identity_not_latest_download():
    layers = {"008888": [report("008888", 2, "2026-12-11"), report("008888", 0.23)], "159995": [report("159995", 8.71)]}

    def get(code):
        return {"fundCode": code, "reports": layers[code]}

    data = exposure("008888", CUT, get)
    assert data["coverage_pct"] == 8.26933 and len(data["watch"]) == 1
    layers["159995"][0]["endDate"] = "2026-06-30"
    assert exposure("008888", CUT, get)["coverage_pct"] is None
    layers["159995"][0]["endDate"] = "2026-09-30"
    layers["008888"][1]["investmentGroups"][0]["holdings"][0]["stockName"] = "其他基金"
    assert exposure("008888", CUT, get)["target_fund_pct"] is None
    assert not exposure("002112", CUT, lambda code: get("008888"))["watch"]


def test_profile_excludes_script_and_unrelated_posts():
    doc = """<a href="http://fund.eastmoney.com/gonggao/008888,AN202612103951444594.html">公告</a>
    <a href="http://fund.eastmoney.com/gonggao/002112,AN202612103951444594.html">其他公告</a>
    <a href="https://guba.eastmoney.com/news,of008888,123.html">芯片涨跌</a>
    <a href="https://guba.eastmoney.com/news,of008888,123.html">芯片涨跌</a>
    <a href="https://guba.eastmoney.com/news,of008888,124.html">芯片领券</a>
    <a href="https://guba.eastmoney.com/news,of017437,125.html">芯片持仓</a>
    <a href="https://caifuhao.eastmoney.com/news/234">芯片行业</a><span>某用户私人名字</span>"""
    result = fund_sections("008888", BeautifulSoup(doc, "html.parser"))
    assert len(result["fund_notices"]) == 1
    assert result["community"][0]["counts"] == {"基金吧": 1, "财富号": 1}
    assert "私人名字" not in str(result) and "涨跌" not in str(result)
    data = b'var fS_code="008888";var Data_netWorthTrend=[{"x":1796832000000,"y":1.2}];alert(1)'
    assert fund_series(data, "008888", CUT)[0]["unit_nav"] == 1.2
    with pytest.raises(ValueError):
        fund_series(data, "017437", CUT)
    with pytest.raises(ValueError):
        fund_series(b'var fS_code=alert("x");', "008888", CUT)
    with pytest.raises(ValueError):
        fund_tables(b"<title>(002112)</title>", "008888", "jjjl")


def test_notices_time_correction_and_stock_filter():
    doc = {
        "art_code": "AN202612103951444594",
        "codes": [{"stock_code": "300308"}, {"stock_code": "688256"}],
        "title": "回购计划更正公告",
        "notice_date": "2026-12-11",
        "display_time": "2026-12-10 19:00:00:123",
    }
    rows = events.announcements(raw({"success": 1, "data": {"list": [doc, doc]}}), ["300308"])
    assert len(rows) == 1 and rows[0]["stage_hints"] == ["更正", "计划", "回购"]
    assert collector._timing(rows[0], CUT, False) == "CANDIDATE"
    assert collector._timing({"published_date": "2026-12-10"}, CUT, True) == "TIME_PENDING"
    assert collector._timing({"published_date": "2026-12-11"}, CUT, False) == "TIME_PENDING"
    assert collector._timing({"published_at": "2026-12-11T00:31:00+08:00"}, CUT, False) == "EXCLUDED_LATE"
    assert collector._timing({"stage": "SCHEDULE_ONLY"}, CUT, False) == "PLAN_TIME_PENDING"


def test_report_scopes_and_revisions():
    row = {"SECURITY_CODE": "688256", "NOTICE_DATE": "2026-10-10", "UPDATE_DATE": "2026-12-12", "BASIC_EPS": 2}
    data = raw({"success": True, "result": {"data": [row]}})
    with pytest.raises(ValueError):
        events.table_rows(data, "earnings", ["300308"], CUT)
    item = events.table_rows(data, "earnings", ["688256"], CUT)[0]
    assert collector._timing(item, CUT, False) == "EXCLUDED_LATE"
    new = {
        "stockCode": "688256",
        "orgCode": "org",
        "orgName": "机构",
        "title": "年度调整",
        "infoCode": "AP202601051234567890",
        "publishDate": "2026-01-05",
        "predictThisYearEps": "3.4",
    }
    old = {**new, "publishDate": "2025-12-30", "infoCode": "AP202512301234567890", "predictNextYearEps": "3.2"}
    rows = events.research(raw({"data": [new, old, old]}), "688256", False)
    assert len(rows) == 2
    changes = research_changes(rows)
    assert len(changes) == 1 and changes[0]["forecast_year"] == "2026" and changes[0]["previous"] == 3.2


@pytest.mark.parametrize("season", ["2026-07-10", "2026-12-10"])
def test_open_us_session_never_used(season):
    cutoff = datetime.fromisoformat(season + "T00:30:00+08:00")
    previous = season[:-2] + "08"
    quote = {
        "code": 0,
        "data": {"us.NDX": {"day": [[previous, 0, "25200", 0, 0, 2], [season[:-2] + "09", 0, "26000", 0, 0, 1]]}},
    }
    rows = markets.prices(raw(quote), "us.NDX", cutoff)
    assert [r["trade_date"] for r in rows] == [previous]
    assert not markets.rates(
        raw(
            {
                "head": {"rep_code": 200},
                "data": {"searchlist": ["USD/CNY"]},
                "records": [{"date": season, "values": ["7.12"]}],
            }
        ),
        cutoff,
    )
    with pytest.raises(ValueError):
        markets.rates(raw({"head": {"rep_code": 200}, "data": {"searchlist": ["EUR/CNY"]}}), cutoff)


def test_index_missing_weights_are_unknown_and_days_must_align():
    rows = [{"seccode": s, "dateStr": "2026-12-10", "weight": w} for s, w in (("688256", "8"), ("300308", "--"))]

    def read_members():
        return markets.constituents(raw({"data": {"rows": rows, "total": 2}}), CUT)

    members = read_members()
    assert members[1]["weight_pct"] is None
    observed = [{"symbol": "688256", "trade_date": "2026-12-09", "CHANGE_RATE": -3}]
    assert breadth(observed, ["688256", "300308"])[0]["missing"] == ["300308"]
    summary = summarize(
        "008888", {"watch": []}, {"valuation": {"rows": observed}, "constituents": {"rows": members}}, CUT
    )
    assert not summary["index_breadth"]
    rows[0]["dateStr"] = "2026-12-11"
    with pytest.raises(ValueError):
        read_members()
    rows[1]["dateStr"] = rows[0]["dateStr"]
    assert not read_members()


def test_watch_only_market_amounts_and_no_truncation():
    rows = [{"ts_code": "300308.SZ", "trade_date": "20261210", "pct_chg": -1, "amount": 100, "vol": 12}]
    assert not select_rows("daily", rows, {"300502.SZ"}, "2026-12-10")
    assert select_rows("daily", rows, {"300308.SZ"}, "2026-12-10")[0]["amount_1000_cny"] == 100
    for invalid in (rows * 2, rows * 6000):
        with pytest.raises(ValueError):
            select_rows("daily", invalid, {"300308.SZ"}, "2026-12-10")


def test_xml_rejects_external_entities_and_late_updates():
    entry = """<feed><entry><id>daily_treasury_real_yield_curve</id><updated>2026-12-10T19:00:00Z</updated>
        <NEW_DATE>2026-12-09</NEW_DATE><TC_10YEAR>1.2</TC_10YEAR></entry></feed>"""
    assert not markets.real_yield(entry.encode(), CUT)
    assert markets.real_yield(entry.replace("19:00", "11:00").encode(), CUT)[0]["real_10y_pct"] == 1.2
    with pytest.raises(ValueError):
        markets.real_yield(b"<!DOCTYPE root>", CUT)


def test_malformed_data_isolated_at_fetch():
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"{}"))) as client:
        assert (
            fetch_sample(client, markets.FX, float("inf"), lambda b: markets.rates(b, CUT))["status"]
            == "FORMAT_CHANGED"
        )
        assert (
            fetch_sample(client, markets.FX, float("inf"), lambda b: [{"v": float("nan")}])["status"]
            == "FORMAT_CHANGED"
        )
