"""合并公告正文的份额边界，只用内存样例。"""

import pytest
from app.commands import fund_daily_f01_notices as audit


def sample():
    name = "德邦鑫星价值灵活配置混合型证券投资基金"
    notice = dict(security=[dict(stock="009999")], notice_content=name + "德邦鑫星价值T031931"
                  "德邦鑫星价值T0.42%0.40%基金合同、托管协议自2027年1月1日起生效"
                  "T类基金份额开通申购等业务的时间另行公告")
    rules = dict(notice_title=name + "基金合同", security=[dict(stock="002112", short_name="德邦鑫星价值C")],
                 notice_content=name + "原有基金份额的申购赎回业务规则以及费率结构均保持不变,不适用本部分约定"
                 "C类基金份额的销售服务费年费率为0.5%")
    return notice, rules


def test_product_list_is_not_share_eligibility():
    result = audit.terms("002112", *sample())
    assert not result["c_in_notice_list"] and not result["t_terms_apply_to_c"]
    assert result["effective"] == "2027-01-01" and result["c_service_pct_in_revision"] != result["t_service_pct"]


@pytest.mark.parametrize("issue", ["share", "fee", "effective", "product", "code"])
def test_changed_terms_fail_closed(issue):
    notice, rules = sample()
    if issue == "share":
        rules["security"][0]["short_name"] = "德邦鑫星价值T"
    elif issue == "fee":
        rules["notice_content"] = rules["notice_content"].replace("C类", "T类")
    elif issue == "effective":
        notice["notice_content"] = notice["notice_content"].replace("2027年", "2028年")
    elif issue == "product":
        rules["notice_title"] = "其他产品基金合同"
    else:
        notice["notice_content"] = notice["notice_content"].replace("031931", "031930")
    with pytest.raises(ValueError, match="F01_NOTICE"):
        audit.terms("002112", notice, rules)


def test_revision_is_only_a_candidate_and_deduplicated():
    row = dict(article_id="A", published_date="2026-12-15", title_hint="基金合同更正公告")
    assert audit.corrections([row, row, dict(row, article_id="B", published_date="2026-12-17")],
                             "2026-12-14") == ["A"]


def test_wrong_fund_is_rejected_before_read():
    with pytest.raises(ValueError, match="CATALOG"):
        audit.source("008888", dict(article_id=audit.SAMPLES["002112"][0], published_date="2026-12-14"))
