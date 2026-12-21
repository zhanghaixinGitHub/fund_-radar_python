"""隔离核对官网公告、同一基金的 C 类概要与转载差异。"""

import pytest
from app.commands import fund_daily_f01_huabo_notice as check

OFFICIAL = (check.NOTICE + "上海证券交易所、深圳证券交易所美国市场同时开放交易的工作日申购和赎回非开放日临时休市"
            + "".join(f"2027-{month:02}-18*" for month in range(1, 10)) + "华宝基金管理有限公司2026年12月10日")
SUMMARY = (check.FUND + "（C类份额）基金产品资料概要（更新）基金主代码017436下属基金代码017437"
           "送出日期：2026年12月02日基金管理人华宝基金管理有限公司开放频率每个开放日")
MIRROR = "流水号5766826基金代码017436公告日期2026-12-10信息全文" + OFFICIAL + "基金信息类型提示"


def test_class_scope_needs_official_summary():
    result = check._compare(OFFICIAL, SUMMARY, MIRROR)
    assert not result["c_code_printed"] and result["normalized_body_matches"]
    assert len(result["notice_non_open_dates"]) == 9
    with pytest.raises(ValueError, match="SHARE_CHANGED"):
        check._compare(OFFICIAL, SUMMARY.replace("017437", "017436"), MIRROR)


def test_mismatch_is_visible_without_changing_the_official_dates():
    result = check._compare(OFFICIAL, SUMMARY, MIRROR.replace("2027-01-18", "2027-01-15"))
    assert not result["normalized_body_matches"] and result["notice_non_open_dates"][0] == "2027-01-18"


def test_missing_date_rejected():
    with pytest.raises(ValueError, match="DATES_CHANGED"):
        check._compare(OFFICIAL.replace("2027-01-18*", ""), SUMMARY, MIRROR)


def test_miss_is_offline(monkeypatch):
    monkeypatch.setattr(check, "lookup_original", lambda *args: None)
    with pytest.raises(ValueError, match="CACHE_MISS"):
        check._cached("https://www.fsfund.com/missing.pdf", "pdf", None)
