import json
from datetime import datetime, timedelta
from hashlib import sha256
from time import monotonic
from unittest.mock import Mock

import pytest
from app.services import fund_008888_document_content as content
from app.services.direction_1d_protocol import ZONE, digest

AT = datetime(2026, 12, 22, 17, 5, tzinfo=ZONE)
KEY = "AN202612210000000001"
CODE = "688498.SH"
ORDER = dict(source=content.STOCK, entity=CODE, doc_id=KEY, kind="ORDER", title="公司收到采购订单的公告",
             url=f"https://data.eastmoney.com/notices/detail/{CODE[:6]}/{KEY}.html",
             published_on="2026-12-21", published_at="2026-12-20T21:00:00+08:00", revision=False,
             version=None, period=None)
ORDER_BODY = ("证券代码：688498。公司近日收到某客户关于设备的采购订单，订单总金额约为17.80亿元人民币（不含税）。"
              "本批订单已完成交付。预计本批订单已通过客户验收。公司尚未收到本批订单全部货款。")
COMPANY = dict(ORDER, kind="COMPANY_REPORT", title="测试公司2026年第三季度报告", period="2026-09-30")
COMPANY_BODY = """证券代码：688498。测试公司2026年第三季度报告
合并资产负债表
单位：元 币种：人民币 2026年9月30日 2025年12月31日
应收账款 1,000.00 900.00
存货 2,000.00 900.00
合同负债 10.00
合并年初到报告期末利润表
单位：元 币种：人民币 本期发生额 上期发生额
营业总收入 1,000.00 500.00
五、净利润 200.00 100.00
归属于母公司股东的净利润 190.00 95.00
合并年初到报告期末现金流量表
单位：元 币种：人民币 本期发生额 上期发生额
销售商品、提供劳务收到的现金 800.00 400.00
经营活动产生的现金流量净额 100.00 70.00
"""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(content.store, "ROOT", tmp_path)
    monkeypatch.setattr(content, "_registered_root", lambda code: tmp_path / "registered" / code)
    monkeypatch.setattr(content.store, "now", lambda: AT)
    monkeypatch.setattr(content.reports, "existing_announcement", lambda *_: None)
    monkeypatch.setattr(content, "_get", lambda *_: pytest.fail("unexpected real download"))


def _grant(row):
    return digest(row["source"])


def _raw(row, body, **extra):
    name = "芯片联接C" if row["entity"] == "008888" else "测试主体"
    data = dict(notice_content=body, art_code=row["doc_id"], notice_title=row["title"], notice_date=row["published_on"],
                security=[dict(stock=row["entity"][:6], short_name=name)])
    return json.dumps(dict(success=1, data=dict(data, **extra)), ensure_ascii=False).encode()


def _process(row=ORDER, raw=None, **kwargs):
    options = dict(deadline=monotonic() + 15, guard=lambda: None, authorize=_grant)
    if raw is not None:
        options["download"] = lambda *_: raw
    return content.process(row, **dict(options, **kwargs))


def test_order_exact_completion_once_and_read_only_recheck(tmp_path, monkeypatch):
    fetch = Mock(return_value=_raw(ORDER, ORDER_BODY))
    result = _process(download=fetch)
    assert result["status"] == "VERIFIED" and result["evidence_eligible"] is False
    progress = result["facts"]["stages"]
    assert progress["delivery"] == "本批订单已完成交付" and progress["amount_ex_tax_cny"] == "1780000000.00"
    assert not {"acceptance", "revenue", "collection"} & progress.keys()
    assert _process(download=fetch) == result and fetch.call_count == 1
    assert fetch.call_args.args[:3] == (content.library.STOCK_URL,
                                         dict(art_code=KEY, client_source="web", show_all=1), 20_000_000)
    monkeypatch.setattr(content, "fetch_original", lambda *_: pytest.fail("wrote during verify"))
    assert content.verify_saved(ORDER, result, authorize=_grant)
    assert not content.verify_saved(ORDER, dict(result, facts={}), authorize=_grant)
    assert not content.verify_saved(ORDER, result, authorize=lambda _: digest("different"))
    assert not content.verify_saved(ORDER, result, authorize=None)
    assert not content.verify_saved(dict(ORDER, version="2"), result, authorize=_grant)
    assert not content.verify_saved(ORDER, result, authorize=_grant, cutoff=AT - timedelta(seconds=1))
    path = tmp_path / result["receipt"]["file"]
    path.write_bytes(b"changed")
    assert not content.verify_saved(ORDER, result, authorize=_grant)


def test_rejected_before_lookup_without_permission_or_invalid_identity(monkeypatch):
    monkeypatch.setattr(content, "lookup_original", lambda *_: pytest.fail("accessed before authorization"))
    assert _process(authorize=None)["status"] == "RESTRICTED"
    assert _process(dict(ORDER, entity="688499.SH"))["status"] == "REVIEW"
    assert _process(dict(ORDER, url=ORDER["url"] + "?other=1"))["status"] == "REVIEW"
    assert _process(dict(ORDER, published_at=(AT + timedelta(seconds=1)).isoformat()))["status"] == "REVIEW"


def test_explicit_scope_retention_and_one_registration_read():
    session = Mock()
    owner = digest("test-owner")
    scope = dict(owner_hash=owner, use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True,
                 permissions=[content._rule(ORDER)], valid_from=(AT - timedelta(days=2)).isoformat(),
                 expires_at=(AT + timedelta(days=2)).isoformat(), period_from="2026-01-01", period_through="2026-12-31")
    source = dict(source_id="test", source_code=content.STOCK, authorization_verified_at=AT - timedelta(days=3),
                  enabled=True, authorized_api_names=["NOTICE_BODY"], rate_limit_per_minute=60, retention_days=2,
                  license_scope=json.dumps(scope))
    session.execute.return_value.mappings.return_value = [source]
    permits = content.bind_permissions(session, owner)
    assert _process(authorize=permits)["status"] == "RESTRICTED"
    assert permits(dict(ORDER, entity="688499.SH")) is None
    assert permits(ORDER, received=AT - timedelta(days=2)) is None
    assert session.execute.call_count == 1
    source["license_scope"] = json.dumps(dict(scope, auto_collect=True))
    live = content.bind_permissions(session, owner)
    assert content.license_version(permits) != content.license_version(live)
    result = _process(raw=_raw(ORDER, ORDER_BODY), authorize=live)
    assert result["status"] == "VERIFIED"
    assert content.verify_saved(ORDER, result, authorize=live)
    assert not content.verify_saved(ORDER, result, authorize=content.bind_permissions(session, digest("other")))
    assert not content.verify_saved(ORDER, result, authorize=permits)


@pytest.mark.parametrize("extra", [
    {"security": [{"stock": "688499"}]}, {"notice_date": "2026-12-22"}, {"art_code": "AN202612210000000002"},
    {"notice_title": "其他公告"}, {"page_size": 2}, {"display_time": "2026-12-20 22:00:00"},
])
def test_wrong_original_not_registered(tmp_path, extra):
    assert _process(raw=_raw(ORDER, ORDER_BODY, **extra))["status"] == "REVIEW"
    assert not (tmp_path / "raw").exists()


def test_stop_inside_retrieval_and_timeout_propagate(tmp_path):
    stopped = ValueError("stop-now")
    guard = Mock(side_effect=[None, None, None, stopped])
    with pytest.raises(ValueError, match="stop-now") as raised:
        _process(raw=_raw(ORDER, ORDER_BODY), guard=guard)
    assert raised.value is stopped and not (tmp_path / "raw").exists()
    with pytest.raises(TimeoutError):
        _process(deadline=monotonic() - 1)


def test_consolidated_pairs_and_missing_line_do_not_invent_numbers():
    result = _process(COMPANY, _raw(COMPANY, COMPANY_BODY))
    assert result["status"] == "VERIFIED"
    facts = result["facts"]
    assert facts["balance"]["contractLiabilities"] is None
    assert facts["flows"]["revenue"]["current_cny"] == "1000.00"
    assert facts["flows"]["salesCash"]["page"] is None
    assert float(facts["metrics"]["cash_to_profit"]) == 0.5
    assert content.verify_saved(COMPANY, result, authorize=_grant)


def test_explicit_annual_comparators_and_stock_code_in_profile():
    row = dict(COMPANY, title="测试公司2025年年度报告", period="2025-12-31")
    body = (COMPANY_BODY.replace("证券代码：688498。测试公司2026年第三季度报告",
                                 "测试公司2025年年度报告\n公司简介\n股票简称 测试公司 股票代码 688498")
            .replace("2026年9月30日 2025年12月31日", "2025年12月31日 2024年12月31日")
            .replace("年初到报告期末", "").replace("本期发生额 上期发生额", "项目 2025 年度 2024 年度"))
    assert _process(row, _raw(row, body))["facts"]["metrics"]["end"] == "2025-12-31"
    with pytest.raises(ValueError):
        content._facts(row, body.replace("2025 年度 2024 年度", "2024 年度 2025 年度"), {})


@pytest.mark.parametrize("bad", [
    COMPANY_BODY.replace("合并资产负债表", "母公司资产负债表"), COMPANY_BODY.replace("第三季度", "第一季度"),
    COMPANY_BODY.replace("币种：人民币", "币种：美元"), COMPANY_BODY.replace("688498", "688499"),
    COMPANY_BODY.replace("本期发生额 上期发生额", "上期发生额 本期发生额"),
    COMPANY_BODY.replace("经营活动产生的现金流量净额", "投资活动产生的现金流量净额"),
])
def test_wrong_company_scope_or_columns_never_create_facts(bad):
    result = _process(COMPANY, _raw(COMPANY, bad))
    assert result["status"] == "REVIEW" and "facts" not in result


def _quarter(code):
    title = content.TARGET + ("联接基金" if code == "008888" else "") + "2026年第3季度报告"
    row = dict(ORDER, source=content.FUND, entity=code, title=title, kind="FUND_REPORT", period="2026-09-30",
               published_at=None, url=f"https://fund.eastmoney.com/gonggao/{code},{KEY}.html")
    body = (title + "\n2026年9月30日\n报告送出日期：2026年12月21日\n基金主代码 159995\n基金份额代码 " + code
            + "\n" + "样本内容" * 380 + "\n")
    if code == "008888":
        body += ("5.2 报告期末投资目标基金明细\n基金名称 公允价值 净值比例\n"
                 "1 华夏国证半导体芯片交易型开放式指数证券投资基金                 9,000.00 90.00\n")
    body += ("5.3 报告期末按公允价值占基金资产净值比例大小排序的前十名股票投资明细\n"
             "序号 股票代码 股票名称 数量 公允价值 占基金资产净值比例\n")
    body += "".join(f"{rank} {688000 + rank} 测试{rank} 10 100.00 0.10\n" for rank in range(1, 11))
    return row, body + "5.4 报告期末债券投资组合\n"


@pytest.mark.parametrize("code", ["008888", "159995"])
def test_two_disclosed_reports_have_only_their_own_weights(code):
    row, body = _quarter(code)
    result = _process(row, _raw(row, body))
    assert result["status"] == "VERIFIED"
    facts = result["facts"]
    assert len(facts["holdings"]) == 10 and facts["full_disclosure"] is False
    assert facts["target_fund_pct"] == ("90.0" if code == "008888" else None)
    assert content.verify_saved(row, result, authorize=_grant)


@pytest.mark.parametrize("code", ["008888", "159995"])
def test_registered_holdings_reused_in_place_with_original_date(code, monkeypatch):
    row, body = _quarter(code)
    raw = _raw(row, body)
    version = sha256(raw).hexdigest()
    root = content._registered_root(code)
    path = root / "sources" / (version + ".json")
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    received = (AT - timedelta(days=1)).isoformat()
    ref = dict(article_id=KEY, sha256=version, file=f"sources/{version}.json", url=content.reports.BODY_URL,
               params=content.reports.announcement_params(KEY), published_on=row["published_on"],
               title=row["title"], received_at=received)
    entry = dict(id=KEY)
    data = dict(status="PUBLISHED", entry=entry, report_id=version, source=ref, issues=[], fingerprint=digest(entry))
    catalog = {"fund_code" if code == "008888" else "target_fund_code": code, "entries": {KEY: data}}
    dest = root / "funds" / (code + ".json")
    content.store.save(dest, catalog)
    monkeypatch.setattr(content, "fetch_original", lambda *a, **kw: pytest.fail("duplicate download"))
    result = _process(row)
    assert result["status"] == "VERIFIED" and result["receipt"]["received_at"] == received
    assert result["receipt"]["storage"] == "registered" and not (content.store.ROOT / "raw").exists()
    assert content.verify_saved(row, result, authorize=_grant)
    data["status"] = "EXISTING"
    content.store.save(dest, catalog, replace=True)
    assert _process(row)["status"] == "REVIEW"


def test_truncated_positions_cannot_change_quarter():
    row, body = _quarter("159995")
    result = _process(row, _raw(row, body.replace("10 688010", "9 688009")))
    assert result["status"] == "REVIEW" and "facts" not in result


def test_share_codes_on_same_line_and_wrapped_target_name():
    row, body = _quarter("008888")
    profile = "目标基金基本情况\n基金名称 " + content.TARGET + "\n基金主代码 159995"
    body = (body.replace("基金主代码 159995", profile).replace("基金份额代码 008888", "交易代码 008887 008888")
            .replace("1 " + content.TARGET + "                 9,000.00 90.00",
                     "  华夏国证      交易型\n1 半导体芯 股票型 开放式     9,000.00 90.00\n  片 ETF"))
    assert _process(row, _raw(row, body))["facts"]["target_fund_pct"] == "90.0"
    with pytest.raises(ValueError):
        content._facts(row, body.replace(profile, "基金主代码 159995"), {})


def test_time_precision_and_revision_do_not_pass():
    row = dict(ORDER, published_at=None, published_on=str(AT.date()))
    result = _process(row, _raw(row, ORDER_BODY))
    assert result["reason"] == "PUBLICATION_TIME_PENDING" and "facts" not in result
    revision = dict(ORDER, revision=True, version="2")
    assert _process(revision, _raw(revision, ORDER_BODY, version=2))["reason"] == "REVISION_REQUIRES_REVIEW"


def test_corrected_full_report_requires_explicit_version_and_reparsed_tables():
    corrected = dict(COMPANY, title=COMPANY["title"] + "（修订版）", revision=True, version="2")
    body = COMPANY_BODY.replace(COMPANY["title"], corrected["title"])
    assert _process(corrected, _raw(corrected, body, version=1))["status"] == "REVIEW"
    assert _process(corrected, _raw(corrected, body))["status"] == "REVIEW"
    result = _process(corrected, _raw(corrected, body, version=2))
    assert result["status"] == "VERIFIED" and result["facts"]["revision"] is True
    assert content.verify_saved(corrected, result, authorize=_grant)


def test_order_progress_has_no_inherited_amount():
    body = "证券代码：688498。关于此前披露的采购订单进展公告。本批订单已通过客户验收。后续付款仍按条款办理。"
    assert _process(raw=_raw(ORDER, body))["facts"]["stages"] == {"acceptance": "本批订单已通过客户验收"}


def test_storage_failure_is_not_a_network_retry(monkeypatch):
    monkeypatch.setattr(content, "lookup_original", Mock(side_effect=OSError("storage failure")))
    with pytest.raises(OSError, match="storage failure"):
        _process()


def test_policy_body_gets_no_business_assumptions():
    row = dict(ORDER, source="GOV", section="gov", kind="POLICY", entity="POLICY", title="测试政策",
               published_at=None, doc_id="content_1234", url="https://www.gov.cn/zhengce/202612/content_1234.htm")
    raw = ("<h1>测试政策</h1><article>" + "样本正文" * 40 + "</article>").encode()
    result = _process(row, raw)
    assert result["status"] == "DOWNLOADED" and "facts" not in result
    assert content.verify_saved(row, result, authorize=_grant)
