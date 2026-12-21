"""小样本只验证来源交接，不访问个人运行目录。"""

import pytest
from app.commands import fund_daily_f01_review as review


def fixtures():
    api = {"live": True, "sample_day": "20261215", "checks": [
        {"api": "index_daily", "subject": "000171.SH", "status": "EMPTY"},
        {"api": "fund_nav", "subject": "017437.OF", "status": "SAMPLE", "dates": ["2026-12-14"]},
    ]}
    web = {"live": True, "nav_checks": [{"fund_code": "008888", "day": "2026-12-15", "vendor_hash": "vendor"}],
           "public": {"000171.SH": {"status": "SAMPLE", "published_at": None,
                                    "sample": {"symbol": "000171.SH", "trade_date": "2026-12-15"}},
                      "008888": {"status": "NEEDS_REVIEW"}, "017437": {"sample": {"nav_date": "2026-12-15"}}}}
    retry = {"retry_of": review.FILES[6] + ".json", "comparison": "MATCH", "vendor_hash": "vendor",
             "public": {"sample": {"fund_code": "008888", "nav_date": "2026-12-15"}}}
    return api, web, retry


def test_fallback_preserves_status():
    result = review._source_samples(*fixtures())
    assert result["000171.SH"] == "VENDOR_EMPTY_PUBLISHER_SAMPLE"
    assert result["017437"] == "DIFFERENT_LATEST_DATES"
    assert result["008888"] == "RECHECK_MATCH"


@pytest.mark.parametrize("wrong", ["code", "version", "day", "attempt", "same_date"])
def test_no_cross_sample_promotion(wrong):
    api, web, retry = fixtures()
    if wrong == "code":
        web["public"]["000171.SH"]["sample"]["symbol"] = "980017.SZ"
    elif wrong == "version":
        retry["vendor_hash"] = "new"
    elif wrong == "day":
        retry["public"]["sample"]["nav_date"] = "2026-12-14"
    elif wrong == "attempt":
        api["live"] = False
    else:
        api["checks"][1]["dates"].append("2026-12-15")
    with pytest.raises(ValueError):
        review._source_samples(api, web, retry)
