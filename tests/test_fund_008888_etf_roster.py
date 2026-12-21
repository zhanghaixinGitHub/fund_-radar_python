"""场内基金身份、报告期间与登记收据分开核验。测试不访问数据库或网络。"""

import json
from datetime import date, datetime
from hashlib import sha256

import pytest
from app.services import fund_008888_etf_roster as etf
from app.services import fund_008888_rolling_source as source

AT = datetime.fromisoformat("2026-12-19T18:30:00+08:00")
START, END = date(2026, 12, 11), date(2026, 12, 18)
SYMBOL = "159801.SZ"
TITLE = "广发国证半导体芯片交易型开放式指数证券投资基金"
MANAGER = "广发基金管理有限公司"
STAMP = "2026-12-19T18:00:00+08:00"


def _evidence():
    return dict(fund=TITLE, manager=MANAGER, listed_on="2020-02-18", founded_on="2020-01-20",
                start="2026-07-01", end="2026-09-30")


@pytest.fixture
def basics(monkeypatch):
    monkeypatch.setattr(etf, "LINKS", {SYMBOL: "012630"})
    monkeypatch.setattr(etf, "_review", lambda at: ({}, {"version": "mock"}))
    monkeypatch.setattr(etf, "_catalog", lambda *a: dict(verified_at="2026-12-16T13:00:00+08:00", retention_days=365))
    monkeypatch.setattr(etf, "_archived", lambda *a: _evidence())
    row = dict(ts_code=SYMBOL, name="广发国证半导体芯片ETF", benchmark=etf.BENCHMARK + "×100%",
               market="E", status="L", invest_type="被动指数型", type="股票型", management=MANAGER,
               list_date="20200218", found_date="20200120", delist_date=None)
    ref = dict(sha256="b" * 64, received_at=STAMP)
    monkeypatch.setattr(source, "receipt", lambda key: ref)
    monkeypatch.setattr(source, "original", lambda *a: row)
    return {SYMBOL: dict(row, **ref, receipt="a" * 64, checked_at=STAMP)}


def test_current_snapshot_is_not_an_interval_or_all_etfs(basics):
    output = etf.roster(START, END, AT, basics)
    assert output["current_matches"] == output["candidates"] == [SYMBOL]
    assert output["eligible"] == [] and output["complete_universe"] is False
    assert output["details"][SYMBOL]["report_unit"] == "份"
    assert output["sources"][SYMBOL]["fund_basic"]["received_at"] == STAMP
    assert "持续跟踪" in output["gaps"][0]
    json.dumps(output, allow_nan=False)
    earlier = etf.roster(date(2026, 9, 14), date(2026, 9, 18), AT, basics)
    assert earlier["eligible"] == [SYMBOL]
    assert etf.roster(date(2026, 9, 30), date(2026, 10, 9), AT, basics)["eligible"] == []


def test_no_receipt_or_registry_or_updated_report_means_candidates_only(monkeypatch, basics):
    assert not etf.roster(START, END, AT)["current_matches"]
    future = datetime.fromisoformat("2027-01-10T00:30:00+08:00")
    crossed = etf.roster(date(2027, 1, 4), date(2027, 1, 8), future, basics)
    assert not crossed["current_matches"] and "跨季" in crossed["gaps"][0]
    monkeypatch.setattr(etf, "_catalog", lambda *a: etf._check(False))
    result = etf.roster(START, END, AT, basics)
    assert result["candidates"] == [SYMBOL] and not result["current_matches"] and not result["eligible"]
    assert "授权" in result["gaps"][0]


@pytest.mark.parametrize(("field", "value"), [
    ("market", "O"), ("ts_code", "159813.SZ"), ("status", "D"), ("name", "广发国证半导体芯片ETF联接C"),
    ("benchmark", etf.BENCHMARK + "×95%+活期存款利率×5%"), ("benchmark", "中证芯片产业指数收益率"),
    ("delist_date", "20261217"), ("list_date", "20261218"), ("found_date", "20201231"),
    ("invest_type", "增强指数型"), ("type", "混合型"), ("management", "鹏华基金管理有限公司"),
    ("received_at", "2026-12-19T19:00:00+08:00"), ("received_at", "2026-12-17T12:00:00+08:00"),
])
def test_even_verified_basic_must_match_exact_benchmark_and_legal_product(monkeypatch, basics, field, value):
    monkeypatch.setattr(etf, "_registered", lambda *a: None)
    basics[SYMBOL][field] = value
    assert not etf.roster(START, END, AT, basics)["current_matches"]


@pytest.mark.parametrize(("field", "value"), [
    ("sha256", "a" * 64), ("received_at", "2026-12-19T17:59:59+08:00"),
    ("benchmark", etf.BENCHMARK), ("checked_at", "2026-12-19T18:31:00+08:00"),
])
def test_forged_or_late_receipt_is_rejected(basics, field, value):
    basics[SYMBOL][field] = value
    output = etf.roster(START, END, AT, basics)
    assert output["current_matches"] == [] and "fund_basic" not in output["sources"][SYMBOL]


def _notice():
    title = TITLE + "2026年中期报告"
    body = (title + "2026年6月30日本报告期自2026年1月1日起至6月30日止。"
            "基金主代码159801基金运作方式交易型开放式基金合同生效日2020年1月20日"
            "基金管理人广发基金管理有限公司报告期末基金份额总额123,456.00份"
            "基金份额上市的证券交易所深圳证券交易所上市日期2020-02-18"
            "紧密跟踪标的指数。业绩比较基准国证半导体芯片指数收益率本基金为股票型基金。")
    return dict(notice_title=title, notice_content=body, notice_date="2026-08-31", art_code="AN123456",
                security=[dict(stock="159801", market_uni="0", short_name="广发国证半导体芯片ETF")])


def test_read_binds_actual_article_date_hash_and_byte_count(tmp_path):
    data = _notice()
    raw = json.dumps(dict(success=1, data=data)).encode()
    key = sha256(raw).hexdigest()
    path = tmp_path / f"{key}.json"
    path.write_bytes(raw)
    ref = dict(bytes=len(raw), sha256=key, url=etf.BODY_URL, http_status=200,
               params=etf.announcement_params("AN123456"),
               acquired_at="2026-10-10T12:00:00+08:00", published_on="2026-08-31")
    doc, src = etf._notice(path, key, ref, AT)
    assert etf._report(doc, src, SYMBOL)["listed_on"] == "2020-02-18"
    for bad in (dict(bytes=1), dict(published_on="2026-08-30"), dict(params=etf.announcement_params("AN99999")),
                dict(acquired_at="2026-12-19T19:00:00+08:00")):
        with pytest.raises(ValueError):
            etf._notice(path, key, {**ref, **bad}, AT)
    path.write_bytes(raw + b" ")
    with pytest.raises(ValueError):
        etf._notice(path, key, ref, AT)


@pytest.mark.parametrize(("old", "new"), [
    ("基金主代码159801", "基金主代码159813"),
    ("深圳证券交易所", "上海证券交易所"),
    ("123,456.00份", "123,456.00万份"),
    ("紧密跟踪标的指数", "主动投资"),
    ("业绩比较基准国证半导体芯片指数收益率", "业绩比较基准国证半导体芯片指数收益率×95%"),
    ("本基金为股票型基金", "本基金已变更标的指数"),
])
def test_wrong_original_cannot_be_rescued_by_title_or_ticker(old, new):
    data = _notice()
    data["notice_content"] = data["notice_content"].replace(old, new)
    with pytest.raises(ValueError):
        etf._report(data, {"published_on": "2026-08-31"}, SYMBOL)


def test_mismatched_version_disqualifies_only_affected_member(monkeypatch, basics):
    monkeypatch.setattr(etf, "LINKS", {SYMBOL: "012630", "159813.SZ": "012970"})

    def reports(data, symbol, at, link=None):
        item = _evidence()
        if link == "012970":
            item["listed_on"] = "2020-05-25"
        return item

    monkeypatch.setattr(etf, "_archived", reports)
    result = etf.roster(START, END, AT, basics)
    assert result["current_matches"] == [SYMBOL] and "159813.SZ" not in result["details"]
    assert any("159813.SZ" in gap and "版本" in gap for gap in result["gaps"])


def test_newer_broken_review_never_falls_back_to_old_month(tmp_path, monkeypatch):
    root = tmp_path / "pipeline/monthly-input-reviews"
    for month in ("2026-10", "2026-11"):
        (root / month).mkdir(parents=True)
        (root / month / "008888.json").write_bytes(b"{}")
    monkeypatch.setattr(etf, "archive_root", lambda: tmp_path)
    calls = []

    def broken(path):
        calls.append(path.parent.name)
        raise ValueError("changed")

    monkeypatch.setattr(etf, "read", broken)
    with pytest.raises(ValueError):
        etf._review(AT)
    assert calls == ["2026-11"]


def test_invalid_date_or_naive_timestamp_is_rejected():
    for start, end, at in [(END, START, AT), (START, END, AT.replace(tzinfo=None)), (START, date(2026, 12, 20), AT)]:
        with pytest.raises(ValueError):
            etf.roster(start, end, at)
