"""核对应收账龄表的单位、列顺序、一年以上差额及减值后净额。"""

import pytest
from app.services.fund_008888_sandbox_aging import _compare

PAGE = ("5、应收账款(1)按账龄披露√适用□不适用单位：元币种：人民币账龄期末账面余额期初账面余额"
        "1年以内（含1年）814,644,513.391,028,834,360.33合计1,294,766,738.831,498,337,702.22"
        "(2)按坏账计提方法分类披露账面余额坏账准备账面价值1,294,766,738.83100.00107,610,950.408.311,187,155,788.43")


def test_gross_age_uses_both_columns_and_reconciles_net():
    assert _compare(PAGE, "1187155788.43") == [["4.8012", "37.082"], ["4.6950", "31.335"]]


@pytest.mark.parametrize("before,after", [
    ("单位：元", "单位：万元"), ("账龄期末", "账龄期初"), ("合计", "小计"),
    ("107,610,950.40", "107,610,950.44"), ("814,644,513.39", "1,814,644,513.39"),
])
def test_wrong_units_totals_or_allowance_are_not_accepted(before, after):
    with pytest.raises(ValueError, match="FRESH_AGING"):
        _compare(PAGE.replace(before, after), "1187155788.43")
