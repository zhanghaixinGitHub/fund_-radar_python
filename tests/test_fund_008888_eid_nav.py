"""固定份额的证监会净值页面样本，不联网，不写库。"""

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from app.integrations import fund_008888_eid_nav as nav

START = date(2026, 11, 25)
END = date(2026, 12, 23)
SEEN = datetime(2026, 12, 23, 23, 45, tzinfo=nav.ZONE)
DAYS = [END - timedelta(days=i) for i in range(29) if (END - timedelta(days=i)).weekday() < 5]


def row(day):
    return dict(code="008888", shortName="华夏国证半导体芯片ETF联接C", fund=dict(idStr=7516, code=""),
                classification=dict(code="2030-1020"), idStr=day.toordinal(),
                uploadInfoDetail=dict(idStr=day.toordinal() + 1, createTime=None),
                valuationDate=str(day), shareNetValue="1.2345", totalNetValue="1.3012", memo="",
                reportSendDate="", uploadDate="", uploadDatetime="", importDatetime="", auditStatus=None,
                shareNetValueLast="", totalNetValueLast="", closedOrHolidayPeriodBegin="", closedOrHolidayPeriodEnd="")


def page(days, *, offset=0):
    return dict(iTotalRecords=len(days), iTotalDisplayRecords=len(days), sEcho=str(1 + offset // 20),
                aaData=[row(d) for d in days[offset:offset + 20]])


def raw(doc):
    return json.dumps(doc, ensure_ascii=False).encode()


def test_scope_and_pagination_roundtrip():
    for offset in (0, 20):
        args = nav.params(START, END, offset)
        assert nav.validate_params(args) == (START, END, offset)
        fields = {p["name"]: p["value"] for p in json.loads(args["aoData"])}
        assert fields["fundCode"] == "008888" and fields["iDisplayLength"] == "20"
        assert fields["iDisplayStart"] == str(offset)
    assert nav.URL == "https://eid.csrc.gov.cn/fund/disclose/getPublicFundJZInfoMore.do"


@pytest.mark.parametrize("bad", [
    lambda q: {**q, "fundCode": "008887"},
    lambda q: dict(aoData=q["aoData"].replace("008888", "008887")),
    lambda q: dict(aoData=q["aoData"].replace('"20"', '"999"')),
    lambda q: dict(aoData=q["aoData"].replace('"0"', '"-1"')),
    lambda q: dict(aoData=q["aoData"].replace('"0"', '"1"')),
    lambda q: dict(aoData=q["aoData"].replace('"name":"fundCode"', '"name":"fundCode","name":"fundCode"')),
    lambda q: dict(aoData=q["aoData"][:-1] + ',{"name":"fundCode","value":"008888"}]'),
    lambda q: dict(aoData="null"),
    lambda q: dict(aoData="[]" * 800),
])
def test_refuse_expanded_or_extra_query(bad):
    with pytest.raises(ValueError):
        nav.validate_params(bad(nav.params(START, END, 0)))


@pytest.mark.parametrize(("start", "end", "offset"), [
    (START, END, True), (START, END, -20), (START, END, 40), (END, START, 0),
    (END, END, 20), (END, END + timedelta(days=31), 0), (START, SEEN, 0),
])
def test_reject_pages_outside_local_window(start, end, offset):
    with pytest.raises(ValueError):
        nav.params(start, end, offset)


def test_empty_or_not_yet_disclosed_is_not_an_invented_value():
    assert nav.collect(END, END, lambda _: (raw(page([])), SEEN)) == ()
    with pytest.raises(ValueError, match="EID_NAV_DATES"):
        nav.parse(raw(page([])), END, END + timedelta(days=1), 0, SEEN)
    brief = [DAYS[1], DAYS[4]]
    records = nav.collect(START, END, lambda _: (raw(page(brief)), SEEN))
    assert [r.nav_date for r in records] == brief[::-1]
    first = records[0]
    assert first.fund_code == "008888" and first.ann_date is None
    assert first.unit_nav == Decimal("1.2345") and first.accumulated_nav == Decimal("1.3012")
    assert first.accumulated_dividend is None and first.adjusted_nav is None


def test_hash_binds_memo_without_projecting_dividends_or_publication_dates():
    doc = page([END])
    original = nav.parse(raw(doc), START, END, 0, SEEN)[0][0]
    again = nav.parse(raw(doc), START, END, 0, SEEN.astimezone(UTC) + timedelta(hours=1))[0][0]
    assert original == again
    doc["aaData"][0]["memo"] = "请核对分红公告"
    item = nav.parse(raw(doc), START, END, 0, SEEN)[0][0]
    assert item.content_hash != original.content_hash and len(item.content_hash) == 64
    assert item.accumulated_dividend is None and item.ann_date is None


@pytest.mark.parametrize("change", [
    dict(code="008887"), dict(shortName="华夏国证半导体芯片ETF联接A"),
    dict(fund=dict(idStr=123, code="")), dict(fund=dict(idStr=7516, code="008887")),
    dict(classification=dict(code="wrong")), dict(uploadInfoDetail=None), dict(idStr=True),
    dict(valuationDate="20261223"), dict(valuationDate="2026-12-24"), dict(valuationDate="2026-11-22"),
    dict(totalNetValue=None), dict(shareNetValue=""), dict(totalNetValue=1), dict(totalNetValue="NaN"),
    dict(shareNetValue=0), dict(shareNetValue="0.0000"), dict(shareNetValue="1.2E+3"), dict(totalNetValue="1.00001"),
    dict(shareNetValue="1234567890123.0000"), dict(totalNetValue="0.0000"),
    dict(uploadDatetime="2026-12-25 08:00:00"), dict(reportSendDate="2026-12-24"),
    dict(shareNetValueLast="1.2222"), dict(auditStatus="REJECTED"), dict(memo=None),
])
def test_wrong_share_structure_value_or_disclosure(change):
    doc = page([END])
    doc["aaData"][0].update(change)
    with pytest.raises(ValueError):
        nav.parse(raw(doc), START, END, 0, SEEN)


@pytest.mark.parametrize("seen", [SEEN.replace(tzinfo=None), SEEN - timedelta(days=1), SEEN.replace(hour=10), None])
def test_receipt_must_have_zone_and_cannot_precede_close(seen):
    with pytest.raises(ValueError):
        nav.parse(raw(page([END])), START, END, 0, seen)


@pytest.mark.parametrize("content", [
    b"", b"x" * (nav.LIMIT + 1), b'{"aaData":[],"aaData":[]}', b"NaN", b'{"html":403}', b"<html>",
    raw(page([END, END])), raw(page(DAYS[:2][::-1])), raw(dict(page([END]), iTotalRecords=True)),
    raw(dict(page([END]), iTotalDisplayRecords=2)), raw(dict(page([END]), sEcho="2")),
    raw(dict(page([END]), error="access restricted")), raw(dict(page([END]), aaData=[])),
], ids=["empty", "oversize", "duplicate_key", "nan", "wrong_response", "html", "duplicate", "ascending",
        "bool_total", "different_total", "echo", "error", "truncated"])
def test_invalid_or_partial_page(content):
    with pytest.raises(ValueError):
        nav.parse(content, START, END, 0, SEEN)


@pytest.mark.parametrize("issue", ["none", "repeated", "total", "clock", "page"])
def test_full_pagination_and_cross_page_failures(issue):
    calls = []

    def fetch(args):
        start, end, offset = nav.validate_params(args)
        assert (start, end) == (START, END)
        calls.append(offset)
        values = page(DAYS, offset=offset)
        seen = SEEN
        if offset:
            if issue == "repeated":
                values["aaData"][0] = row(DAYS[19])
            elif issue == "total":
                values = page([*DAYS, START], offset=offset)
            elif issue == "clock":
                seen -= timedelta(microseconds=1)
            elif issue == "page":
                values = page(DAYS)
        return raw(values), seen

    if issue == "none":
        result = nav.collect(START, END, fetch)
        assert [r.nav_date for r in result] == DAYS[::-1]
    else:
        with pytest.raises(ValueError):
            nav.collect(START, END, fetch)
    assert calls == [0, 20]
