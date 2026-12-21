import json

import httpx
import pytest
from app.commands import fund_daily_publisher_review as review
from app.integrations.fund_publisher_samples import csindex_000171, publisher_nav

CHINA = """<div id="nametext">华夏国证半导体芯片ETF联接C</div><div id="codetext">(008888)</div>
<div class="middle-cont"><div class="item"><div class="t1">1.2100</div>
<div class="t2">净值 （2026-12-15）</div></div></div>"""
HB = """<h2 id="product_title">纳斯达克精选C<em>017437</em></h2>
<dl><dd><strong>1.2300</strong></dd><dt>单位净值(2026-12-15)</dt></dl>
<dl><dd><strong>1.3400</strong></dd><dt>累计净值(2026-12-15)</dt></dl>"""
DAY = "2026-12-15"


def series():
    previous = {"indexCode": "000171", "indexNameCnAll": "中国战略新兴产业成份指数",
                "tradeDate": "20261214", "close": 100}
    current = previous | {"tradeDate": "20261215", "close": 101, "change": 1, "changePct": 1}
    return {"success": True, "code": "200", "data": [current, previous]}


def as_index(value):
    return csindex_000171(json.dumps(value).encode(), review.PREVIOUS, review.TARGET)


@pytest.mark.parametrize("encoding", ["gb18030", "utf-8"])
def test_008888_no_imputed_accumulated_nav(encoding):
    sample = publisher_nav(CHINA.encode(encoding), "008888")
    assert sample["nav_date"] == DAY
    assert sample["unit_nav"] == "1.2100"
    assert sample["accumulated_nav"] is None


def test_008888_disagreeing_tables():
    table = "<table><tr><td>2026-12-15</td><td>1.2990</td><td>1.3310</td></tr></table>"
    with pytest.raises(ValueError, match="NAV_CONFLICT"):
        publisher_nav((CHINA + table).encode(), "008888")


@pytest.mark.parametrize("doc,code", [
    (CHINA.replace("008888", "008887"), "008888"), (CHINA.replace("联接C", "联接A"), "008888"),
    (HB.replace("精选C", "精选A"), "017437"), (HB.replace("017437", "017436"), "017437"),
    (HB.replace("12-15", "12-14", 1), "017437"), (HB.replace("1.2300", "NaN"), "017437"),
    (HB + HB, "017437"), (HB, "002112"),
])
def test_fail_closed_on_wrong_class_date_or_layout(doc, code):
    with pytest.raises(ValueError):
        publisher_nav(doc.encode(), code)


def test_same_share_and_nav_day_are_mandatory():
    a = publisher_nav(HB.encode(), "017437")
    b = dict(a, unit_nav="1.23")
    assert review.compare("017437", DAY, a, b) == "MATCH"
    assert review.compare("017437", DAY, a, None) == "VENDOR_DATE_MISSING"
    assert review.compare("017437", DAY, a, dict(b, nav_date="2026-12-14")) == "WRONG_SHARE_OR_DAY"
    assert review.compare("017437", DAY, a, dict(b, fund_code="002112")) == "WRONG_SHARE_OR_DAY"
    assert review.compare("017437", DAY, a, dict(b, accumulated_nav=None)) == "UNIT_ONLY"
    assert review.compare("017437", DAY, a, dict(b, accumulated_nav="1.3300")) == "CONFLICT"
    assert review.compare("017437", DAY, a, dict(b, unit_nav="1.22")) == "CONFLICT"


def test_index_pair_order_irrelevant():
    a = series()
    quote = as_index(a)
    a["data"].reverse()
    assert quote == as_index(a)
    assert quote["pre_close"] == "100" and quote["trade_date"] == DAY


@pytest.mark.parametrize("wrong", [{"indexCode": "980017"}, {"indexNameCnAll": "全收益指数"},
                                  {"tradeDate": "20261214"}, {"tradeDate": "20261216"}, {"change": 0.1},
                                  {"close": "NaN"}, {"changePct": 2}])
def test_index_must_match(wrong):
    value = series()
    value["data"][0].update(wrong)
    with pytest.raises(ValueError):
        as_index(value)


def test_index_truncation():
    value = series()
    with pytest.raises(ValueError):
        as_index(value | {"hasMore": True})
    with pytest.raises(ValueError):
        as_index(value | {"data": value["data"][:1]})


@pytest.mark.parametrize(("response", "result"), [
    (httpx.Response(403), "DENIED"), (httpx.Response(302), "HTTP_FAILURE"),
    (httpx.Response(200, content=b"x" * (review.LIMIT + 1)), "RESPONSE_LIMIT"),
    (httpx.Response(200, text=HB.replace("12-15", "12-11")), "OTHER_NAV_DATE"),
    (httpx.Response(200, text=HB.replace("2026-12-15", "2099-01-01")), "FUTURE_NAV_DATE"),
    (httpx.Response(200, text="<html>login</html>"), "NEEDS_REVIEW"),
    (httpx.Response(200, text=HB), "SAMPLE"),
])
def test_live_status_is_never_historical_approval(response, result, monkeypatch):
    from datetime import datetime

    monkeypatch.setattr(review, "now", lambda: datetime.fromisoformat("2026-12-16T16:00:00+08:00"))
    with httpx.Client(transport=httpx.MockTransport(lambda req: response)) as http:
        report = review.inspect_public(http, "017437")
    assert report["status"] == result
    assert report["published_at"] is None
    assert ("sample" in report) == (result == "SAMPLE")
