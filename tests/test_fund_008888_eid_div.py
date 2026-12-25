"""008888 公告检索隔离样本，不联网、不写库。"""

import json
from datetime import date, datetime, timedelta

import pytest
from app.integrations import fund_008888_eid_div as div

DAY = date(2026, 12, 24)
SEEN = datetime(2026, 12, 24, 14, tzinfo=div.ZONE)
CONTROL = (div.PARENT, div.CONTROL)
PRIMARY = (div.PARENT, div.TEMP)


def _row(key, kind, title, sent, uploaded):
    return dict(fundCode="008887", fundId=7516, fundShortName="华夏国证半导体芯片ETF联接", organName="华夏",
                uploadInfoId=key, uploadInfoDetailId=key + 50, isShowInfo="1", reportCode=kind,
                reportName=title, reportDesp="临时公告", reportSendDate=sent, uploadDate=uploaded,
                correctionsNum=0, unusedBody="不应带出原文")


def _pages():
    rows = {search: [] for search in div.SEARCHES}
    rows[CONTROL] = [_row(1496357, "FA010080", "008887_008888_（华夏国证半导体芯片ETF联接C）基金产品资料概要更新",
                          "2026-05-29", "2026-05-28"),
                     _row(1496398, "FA010080", "008887_008887_（华夏国证半导体芯片ETF联接A）基金产品资料概要更新",
                          "2026-05-29", "2026-05-28")]
    rows[PRIMARY] = [_row(528781, "FC200030", "新增代销机构", "2021-01-21", "2021-01-20"),
                     _row(293848, "FC190090", "开放日常申购", "2020-06-06", "2020-06-05")]
    return rows


def _payload(rows):
    return dict(aaData=rows, sEcho=1, iTotalRecords=len(rows), iTotalDisplayRecords=len(rows))


def _raw(doc):
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()


def _collect(pages, calls=None):
    def get(args):
        code, category, start, end = div.validate_params(args)
        if calls is not None:
            calls.append((code, category, start, end))
        return _raw(_payload(pages[code, category])), SEEN

    return div.collect(DAY, get)


def test_scope_dates_controls_and_no_zero_watermark():
    calls = []
    result = _collect(_pages(), calls)
    assert calls[0] == ("008887", "FA010080", date(2026, 5, 28), date(2026, 5, 29))
    assert len(calls) == 6 and set(calls[1:]) == {
        (code, report, date(2020, 6, 2), DAY) for code, report in
        [("008887", "FC"), ("008887", "FC130050"), ("008887", "FC000"), ("008888", "FC"), ("008888", "FC130050")]}
    assert result["status"] == "NO_MATCHING_NOTICE" and not result["flags"]
    assert not {"dividend_count", "dividends_verified_at", "cash", "published_at"} & result.keys()
    assert result["fund_code"] == "008888" and result["parent_code"] == "008887" and result["fund_id"] == 7516
    assert result["identity"]["announcement_id"] == 1496357
    assert result["notices"][0]["sent_on"] == "2021-01-21" and result["notices"][0]["uploaded_on"] == "2021-01-20"
    assert [r["count"] for r in result["queries"]] == [2, 2, 0, 0, 0, 0]
    assert all(len(r["sha256"]) == 64 and r["received_at"] == SEEN.isoformat() for r in result["queries"])
    assert "不应带出原文" not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize(("field", "value"), [
    ("fundCode", "008889"), ("reportType", "FB"), ("sEcho", True), ("iDisplayStart", 20),
    ("startUploadDate", "2026-06-02"), ("fundCompanyShortName", "华夏"), ("iDisplayLength", 200),
])
def test_reject_widened_or_narrowed_query(field, value):
    args = div.params(*PRIMARY, DAY)
    rows = json.loads(args["aoData"])
    next(r for r in rows if r["name"] == field)["value"] = value
    with pytest.raises(ValueError, match="EID_DIV_QUERY"):
        div.validate_params({"aoData": _raw(rows).decode()})


@pytest.mark.parametrize("mutate", [
    lambda args: args.update(fundCode="008887"),
    lambda args: args.update(aoData=args["aoData"][:-1] + ',{"name":"fundCode","value":"008887"}]'),
    lambda args: args.update(aoData=args["aoData"].replace('"name"', '"name":"fundCode","name"', 1)),
    lambda args: args.update(aoData="[]"),
])
def test_query_must_match_exactly(mutate):
    args = div.params(*PRIMARY, DAY)
    mutate(args)
    with pytest.raises(ValueError, match="EID_DIV_QUERY"):
        div.validate_params(args)


@pytest.mark.parametrize("mutate", [
    lambda rows: rows[CONTROL].clear(),
    lambda rows: rows[CONTROL].pop(0),
    lambda rows: rows[CONTROL][0].update(reportName=rows[CONTROL][1]["reportName"]),
    lambda rows: rows[CONTROL][0].update(correctionsNum=1),
    lambda rows: rows[PRIMARY].clear(),
    lambda rows: rows[PRIMARY].pop(),
    lambda rows: rows[PRIMARY][0].update(reportCode="FC130050"),
    lambda rows: rows[PRIMARY][0].update(reportSendDate="2021-01-20"),
    lambda rows: rows[PRIMARY][0].update(fundCode="008888"),
    lambda rows: rows[PRIMARY][0].update(fundShortName="其他基金"),
    lambda rows: rows[PRIMARY][0].update(fundId=7517),
    lambda rows: rows[PRIMARY][0].update(isShowInfo="0"),
    lambda rows: rows[PRIMARY][0].update(uploadInfoId=True),
    lambda rows: rows[PRIMARY][0].update(uploadDate="2026-12-25"),
    lambda rows: rows[PRIMARY][0].update(reportSendDate="2026-12-25"),
    lambda rows: rows[PRIMARY].append(rows[PRIMARY][0]),
    lambda rows: rows[div.PARENT, div.DIV].append(rows[PRIMARY][0]),
])
def test_empty_history_wrong_category_or_wrong_identity_is_not_a_negative(mutate):
    rows = _pages()
    mutate(rows)
    with pytest.raises(ValueError):
        _collect(rows)


@pytest.mark.parametrize("mutate", [
    lambda doc: doc.update(iTotalRecords=50, iTotalDisplayRecords=50),
    lambda doc: doc.update(iTotalDisplayRecords=1),
    lambda doc: doc.update(sEcho="1"),
    lambda doc: doc.update(sEcho=True),
    lambda doc: doc.update(success=False),
    lambda doc: doc.update(aaData=None),
])
def test_reject_partial_or_failed_page(mutate):
    doc = _payload(_pages()[CONTROL])
    mutate(doc)
    with pytest.raises(ValueError):
        div.collect(DAY, lambda _: (_raw(doc), SEEN))


@pytest.mark.parametrize("raw", [b"", b"{}", b'{"aaData":[],"aaData":[]}', b'{"sEcho":NaN}',
                                  b"<html>denied</html>", b"x" * (div.LIMIT + 1)],
                         ids=["empty", "missing", "duplicate", "invalid", "denied", "oversize"])
def test_reject_nonreply_duplicate_key_and_oversize(raw):
    with pytest.raises(ValueError):
        div.collect(DAY, lambda _: (raw, SEEN))


@pytest.mark.parametrize(("code", "category", "kind", "title"), [
    ("008888", "FC130050", "FC130050", "关于收益分配的公告"),
    ("008887", "FC", "FC130050", "分红公告"),
    ("008888", "FC", "FC999990", "其他事项"),
    ("008887", "FC000", "FC000", "更正公告"),
])
def test_parent_and_child_hits_are_reviewed_even_if_other_queries_return_empty(code, category, kind, title):
    rows = _pages()
    row = _row(1234567, kind, title, "2026-12-24", "2026-12-23")
    row["fundCode"] = code
    rows[code, category].append(row)
    result = _collect(rows)
    assert result["status"] == "REVIEW_REQUIRED" and result["flags"] == [1234567]
    assert result["notices"][-1]["possible_dividend"] == (kind == "FC130050")


def test_duplicates_merge_if_identical_but_conflicts_fail():
    rows = _pages()
    item = _row(1234567, "FC130050", "分红公告", "2026-12-24", "2026-12-23")
    rows[PRIMARY].append(item)
    rows[div.PARENT, div.DIV].append(dict(item))
    assert len(_collect(rows)["notices"]) == 3
    item["reportName"] = "旧版公告"
    with pytest.raises(ValueError, match="EID_DIV_CONFLICT"):
        _collect(rows)


def test_clock_cannot_go_back_or_deliver_future_query():
    control = _raw(_payload(_pages()[CONTROL]))
    fc = _raw(_payload(_pages()[PRIMARY]))
    with pytest.raises(ValueError, match="EID_DIV_CLOCK"):
        div.collect(DAY, lambda _: (control, SEEN.replace(tzinfo=None)))
    pages = iter(((control, SEEN), (fc, SEEN - timedelta(seconds=1))))
    with pytest.raises(ValueError, match="EID_DIV_CLOCK"):
        div.collect(DAY, lambda _: next(pages))
    pages = iter(((control, SEEN), (fc, SEEN)))
    with pytest.raises(ValueError, match="EID_DIV_DATES"):
        div.collect(DAY + timedelta(days=1), lambda _: next(pages))
