"""三份历史分配证明的隔离核对。用极小的模拟页面验证定位和反例，不存报告副本。"""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.integrations import fund_008888_eid_reports as reports

CASES = {
    "866996": ("2020-06-02", "2022-12-31", [1, 2, 4, 9, 15, 45]),
    "1454356": ("2023-01-01", "2025-12-31", [1, 2, 4, 9, 16, 43]),
    "1565888": ("2026-01-01", "2026-06-30", [1, 2, 5, 18, 38]),
}


def fake_pdf(key, monkeypatch):
    spec = reports._SPECS[key]
    _, through, numbers = CASES[key]
    annual, year = len(numbers) == 6, through[:4]
    title, end, section, note = (("年度报告", "12月31日", "4.8", "7.4") if annual
                                 else ("中期报告", "6月30日", "4.7", "6.4"))
    pages = {
        1: (f"华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金\n{year}年{title}{year}年{end}"
            f"基金管理人：华夏基金管理有限公司\n基金托管人：中国建设银行股份有限公司\n送出日期：{spec.sent}"),
        2: f"本报告期自{year}年1月1日起至{end}止。",
        numbers[2]: ("华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金"
                     "基金简称 华夏国证半导体芯片ETF联接 基金主代码 008887 交易代码008887"
                     "基金合同生效日2020年6月2日 华夏国证半导体芯片ETF联接A 华夏国证半导体芯片ETF联接C"
                     "下属分级基金的交易代码 008887 008888 报告期末"),
        numbers[-2]: (f"{section}管理人对报告期内基金利润分配情况的说明\n"
                      "本基金本报告期未进行利润分配，符合相关法规及基金合同的规定。"),
        numbers[-1]: f"{note}.11利润分配情况 本基金本报告期无利润分配事项。{note}.12期末（{year}年{end}）",
    }
    if annual:
        scope = "自基金合同生效以来" if key == "866996" else "过去三年"
        pages[9] = f"3.3过去三年基金的利润分配情况本基金{scope}无利润分配事项。§4管理人报告"
    seen = []

    class Document:
        def __len__(self):
            return spec.page_count

        def __getitem__(self, index):
            seen.append(index + 1)
            text = SimpleNamespace(get_text_bounded=lambda: pages[index + 1], close=lambda: None)
            return SimpleNamespace(get_textpage=lambda: text, close=lambda: None)

    data = b"%PDF-fixture-" + key.encode()
    monkeypatch.setitem(reports._SPECS, key, replace(spec, sha256=sha256(data).hexdigest()))
    monkeypatch.setattr(reports, "document_pdfium", lambda _: nullcontext(Document()))
    return data, pages, seen


def test_no_guess_beyond_june_and_no_full_text_in_result(monkeypatch):
    expected = date(2020, 6, 2)
    assert set(reports.REPORTS) == set(CASES)
    for key, (start, through, numbers) in CASES.items():
        assert reports.REPORTS[key] == "https://eid.csrc.gov.cn/fund/disclose/instance_show_pdf_id.do?instanceid=" + key
        data, _, seen = fake_pdf(key, monkeypatch)
        output = reports.parse(key, data)
        assert output["pages"] == numbers == seen
        assert output["report_id"] == key and output["sha256"] == sha256(data).hexdigest()
        assert output["status"] == "NO_DISTRIBUTION"
        assert output["fund_code"] == "008888" and output["parent_code"] == "008887"
        assert output["start"] == start and output["through"] == through and date.fromisoformat(start) == expected
        expected = date.fromisoformat(through) + timedelta(days=1)
        assert "报告" not in json.dumps(output, ensure_ascii=False)
    assert expected == date(2026, 7, 1)


@pytest.mark.parametrize(("key", "page", "before", "after"), [
    ("866996", 1, "2022年年度报告", "2021年年度报告"),
    ("1454356", 1, "华夏基金管理有限公司", "其他基金公司"),
    ("1454356", 4, "基金主代码 008887", "基金主代码 008888"),
    ("1454356", 4, "008887 008888", "008888 008887"),
    ("1565888", 5, "ETF联接C", "ETF联接T"),
    ("1565888", 2, "1月1日", "2月1日"),
    ("866996", 9, "自基金合同生效以来", "过去三年"),
    ("1454356", 9, "本基金过去三年", "本基金本年度"),
    ("1565888", 18, "未进行利润分配", "进行了利润分配"),
    ("1565888", 38, "无利润分配事项", "有利润分配事项"),
])
def test_cannot_borrow_another_share_period_or_ambiguous_statement(monkeypatch, key, page, before, after):
    data, pages, _ = fake_pdf(key, monkeypatch)
    assert before in pages[page]
    pages[page] = pages[page].replace(before, after)
    with pytest.raises(ValueError, match="EID_REPORT"):
        reports.parse(key, data)


def test_do_not_pass_replacement_or_untrusted_pdf_to_reader(monkeypatch):
    key = "866996"
    data, _, seen = fake_pdf(key, monkeypatch)
    for wrong_key, content in ((key, data + b"changed"), ("1454356", data), ("866996&x=y", data),
                               (866996, data), (key, b"<html>"), (key, b""), (key, None)):
        with pytest.raises(ValueError, match="EID_REPORT"):
            reports.parse(wrong_key, content)
    assert not seen
