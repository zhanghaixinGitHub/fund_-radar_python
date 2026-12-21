"""中债和跨市规则的隔离样本，不读生产数据。"""

from datetime import datetime

import pytest
from app.commands import fund_daily_f01_bond_calendar as audit


def _series():
    return dict(status=200, url=audit.CHINABOND + "singleIndexQueryResult", received_at="2026-12-10T11:00:00+08:00",
                params=dict(indexid=audit.MONTHLY_ID, zslxt="QJZS", zslxt1="QJZS", qxlxt="00", ltcslx="00"),
                response=dict(name="", dqcList=["00"], dqcName={"00": "总值"},
                              QJZS_00={"1796659200000": 101, "1796745600000": 102}))


def test_earlier_pair_is_never_accepted_or_exported_as_target():
    result = audit._sample(_series())
    assert result["positive_samples"] == ["2026-12-08", "2026-12-09"]
    assert not result["old_quote_accepted"] and not result["required_date_present"]
    assert "QJZS_00" not in result and result["returned_name"] is None


@pytest.mark.parametrize(("key", "value"), [("indexid", audit.DISCLOSURE_ID), ("zslxt", "CFZS"),
                                            ("qxlxt", "01"), ("ltcslx", "01")])
def test_wrong_index_price_basis_or_segment_rejected(key, value):
    source = _series()
    source["params"][key] = value
    with pytest.raises(ValueError, match="SERIES_IDENTITY"):
        audit._sample(source)


def test_empty_or_later_point_cannot_change_the_historical_claim():
    source = _series()
    source["response"]["QJZS_00"]["1796745600000"] = None
    with pytest.raises(ValueError, match="POINT_MISSING"):
        audit._sample(source)
    source["response"]["QJZS_00"]["1797264000000"] = 99
    with pytest.raises(ValueError, match="RANGE_CHANGED"):
        audit._sample(source)


def test_product_summary_must_be_the_specific_share_and_weight():
    name = "中国战略新兴产业成份指数收益率*85%+中债-综合全价(总值)指数收益率*15%"
    profile = dict(benchmark=name, market_references={"CBA00203": audit.CHINABOND + "single_index_query"})
    page = "下属基金简称德邦鑫星价值C下属基金交易代码002112送出日期：2026年11月30日业绩比较基准" + name
    audit._benchmark(page, profile)
    for changed in (page.replace("002112", "001412"), page.replace("15%", "20%"), page.replace("全价", "净价")):
        with pytest.raises(ValueError, match="BENCHMARK_IDENTITY"):
            audit._benchmark(changed, profile)


def test_wrong_url_cannot_be_treated_as_original(tmp_path):
    with pytest.raises(ValueError, match="SOURCE_CHANGED"):
        audit._original(tmp_path, audit.MIRROR.format("5766826"), "html",
                        datetime.fromisoformat("2026-12-16T00:30:00+08:00"), "different")


def test_announcement_dates_remain_separate_from_c_share_valuation():
    profile = dict(valuation_clause="本基金的估值日为本基金相关的证券交易场所的交易日", fx_clause="人民币汇率中间价")
    prospectus = ("流水号5735902基金代码017437公告日期2026-12-02" + audit.FUND + "招募说明书（更新）C类基金份额"
                  "本基金投资的主要境外市场同时开放交易的工作日为本基金的开放日"
                  + profile["valuation_clause"] + profile["fx_clause"])
    notice = ("流水号5766826基金代码017436公告日期2026-12-10" + audit.FUND + "2027年开放日的提示性公告"
              "美国纳斯达克证券交易所与上海证券交易所、深圳证券交易所休市日一起构成非开放日"
              + "".join(f"2027-{month:02}-18*" for month in range(1, 10)))
    assert audit._clauses(prospectus, notice, profile)[0] == "2027-01-18"
    with pytest.raises(ValueError, match="C_PROSPECTUS"):
        audit._clauses(prospectus.replace("017437", "017436"), notice, profile)
    with pytest.raises(ValueError, match="OPEN_NOTICE"):
        audit._clauses(prospectus, notice.replace("017436", "017437"), profile)
    with pytest.raises(ValueError, match="NOTICE_DATES"):
        audit._clauses(prospectus, notice.replace("2027-01-18*", ""), profile)
