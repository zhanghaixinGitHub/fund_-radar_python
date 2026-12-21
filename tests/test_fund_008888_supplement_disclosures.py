"""只使用隔离样本，测试持仓线索不能直接替代原文及交易条款。"""

from datetime import datetime
from hashlib import sha256

import pytest
from app.services import fund_008888_supplement_disclosures as check

AT = datetime.fromisoformat("2026-12-21T00:30:00+08:00")
DAY = "2026-12-18"
BEFORE = "2026-12-19T00:35:00+08:00"
AFTER = "2026-12-21T00:31:00+08:00"
REPORT = """下属分级基金的交易代码 008887 008888
报告期期初基金份额总额 8.00 50.00
报告期期间基金总申购份额 5.00 12.00
减：报告期期间基金总赎回份额 3.00 2.00
报告期期间基金拆分变动份额 - -
报告期期末基金份额总额 10.00 60.00
期末基金资产净值 12.00 72.60
5.期末基金份额净值 1.2000 1.2100"""
TERMS = """华夏国证半导体芯片联接基金。主要人员情况截止日为2026年12月17日。
2、本基金基金经理张三先生，硕士。投资者在申购C类基金份额时不收取申购费。
A类、C类基金份额赎回费率如下：持有期限 赎回费率 持有期限<7天 1.50% 持有期限≥7天 0.00%
C类基金份额的销售服务费按前一日C类基金资产净值的0.30%年费率计提。
投资者通过直销机构或华夏财富办理本基金A类、C类基金份额的申购及赎回业务时，
各类基金份额每次最低申购金额均为1.00元（含申购费），每次赎回申请均不得低于1.00份基金份额。
基金份额持有人赎回时或赎回后在直销机构或华夏财富保留的A类或C类基金份额余额不足1.00份的，
在赎回时需一次全部赎回。
投资者通过其他代销机构办理本基金A类、C类基金份额的申购及赎回业务时，每次最低申购金额、
每次最低赎回份额、赎回时或赎回后在该代销机构（网点）保留的最低基金份额余额，以各代销机构的规定为准。
投资者赎回申请生效后，基金管理人将在T＋7日(包括该日)内将赎回款项划往基金份额持有人账户。
遇证券交易所数据传输延迟，赎回款项顺延至下一个工作日划出。
在发生巨额赎回或基金合同载明的其他暂停赎回或延缓支付赎回款项的情形时，款项的支付办法参照基金合同有关条款处理。"""
SOURCE = dict(article_id="a", published_date=DAY, title="招募说明书", raw_sha256="x", available_at=BEFORE)
ROW = dict(article_id="a", published_date=DAY, title_hint="招募说明书", category="1")


def test_both_classes_are_reconciled_separately():
    facts = dict(units="60.00", net_assets_cny="72.60")
    result = check.reconcile(REPORT, facts)
    assert result["008888"]["net_subscriptions"] == "10.00"
    assert result["008888"]["split_change"] is None and result["008888"]["split_marker"] == "-"
    for left, right in [("5.00 12.00", "4.00 12.00"), ("1.2100", "1.2099"), ("008887 008888", "008888 008887"),
                        ("- -", "- 1.00"), ("50.00", "49.99")]:
        with pytest.raises(ValueError):
            check.reconcile(REPORT.replace(left, right), facts)


def test_interim_holders_must_match_next_quarter_and_correct_share_class():
    body = """8.1 期末基金份额持有人户数及持有人结构
机构投资者 个人投资者
华夏国证半导体芯片ETF联 2 4.00 2.00 25.00% 6.00 75.00% 接 A
华夏国证半导体芯片ETF联 10 5.00 1.00 2.00% 49.00 98.00% 接 C
注：未予以合并剔重。
8.2 期末基金管理人"""
    movements = check.reconcile(REPORT, dict(units="60.00", net_assets_cny="72.60"))
    result = check._holder_table(body, movements)
    assert result["008888"]["holders"] == 10 and result["008888"]["retail_pct"] == "98.00"
    for left, right in [("接 A", "接 C"), ("49.00", "48.00"), ("98.00%", "97.00%"), ("5.00 ", "7.00 ")]:
        with pytest.raises(ValueError):
            check._holder_table(body.replace(left, right), movements)


def test_prospectus_checks_scope_timing_and_channels():
    facts, src = check.terms({"a": (SOURCE, TERMS, "SECURITY_LIST")}, [ROW], AT)
    assert src == SOURCE and facts["personnel_as_of"] == "2026-12-17"
    assert facts["direct_channels"] == ["直销机构", "华夏财富"] and facts["other_channels_set_limits"]
    assert facts["direct_min_cny"] == facts["direct_min_redeem_units"] == facts["direct_min_remaining_units"] == "1.00"
    assert facts["transfer_by_t_plus"] == 7 and not facts["transfer_is_arrival"] and facts["exceptions_apply"]
    assert facts["redemption_lt7_pct"] == "1.50" and facts["redemption_ge7_pct"] == "0.00"
    for left, right in [("C类基金份额的销售服务费", "T类基金份额的销售服务费"), ("以各代销机构", "以直销"),
                        ("T＋7", "暂定T＋7"), ("12月17日", "12月22日"), ("顺延", "并不顺延")]:
        with pytest.raises(ValueError):
            check.terms({"a": (SOURCE, TERMS.replace(left, right), "SECURITY_LIST")}, [ROW], AT)
    with pytest.raises(ValueError):
        check.terms({"a": (SOURCE, TERMS, "SECURITY_LIST")}, [dict(ROW, title_hint="费率变更"), ROW], AT)


def test_never_use_a_timestamp_alone_or_discard_version_conflicts():
    index, blocked = {}, set()
    check._register(index, blocked, "one", {"title": "同日甲"})
    check._register(index, blocked, "one", {"title": "同日乙"})
    check._register(index, blocked, "one", {"title": "同日甲"})
    assert not index and blocked == {"one"}
    fact = dict(listed=DAY)
    records = {("100001", k): (DAY, BEFORE, title) for k, title in (("a", "同日甲"), ("b", "同日乙"))}
    check._link("100001", "", fact, dict(title="同日丙"), records)
    assert "directory_id" not in fact
    check._link("100001", "", fact, dict(title="同日甲"), records)
    assert fact["directory_id"] == "a" and fact["directory_public_time_hint"] == BEFORE


def test_local_receipt_time_issuer_and_stage_are_independent(monkeypatch):
    key = "10001001"
    url = f"{check.company.CNINFO}finalpage/{DAY}/{key}.PDF"
    stock = {"100001": dict(name="甲科技")}
    row = dict(day=DAY, url=url, symbol="100001", title="进展")
    raw = b"test-pdf"
    ref = dict(received_at=BEFORE, sha256=sha256(raw).hexdigest(), byte_count=len(raw),
               request_hash=check.company._identities(url, "pdf", None, key)[1])
    monkeypatch.setattr(check, "lookup_original", lambda *a, **kw: (raw, ref))
    monkeypatch.setattr(check.company, "native_pdf_pages", lambda *a, **kw: [
        "证券代码：100001证券简称：甲科技。产品“新芯片”。目前处于客户送样及生态适配阶段。该产品尚未形成规模化销售收入。"])
    _, _, fact = check._read_original(key, row, stock, AT)
    assert fact["stages"] == ["sample"] and "amount_ex_tax_cny" not in fact
    with pytest.raises(ValueError):
        check._read_original(key, dict(row, symbol="100002"), stock, AT)
    ref["received_at"] = AFTER
    with pytest.raises(ValueError):
        check._read_original(key, row, stock, AT)
    ref.update(received_at=BEFORE, sha256="0" * 64)
    with pytest.raises(ValueError):
        check._read_original(key, row, stock, AT)


def test_shared_announcement_not_automatically_applicable_to_target():
    catalogs = {k: ([ROW], {}) for k in (check.CODE, check.TARGET)}
    evidence = {"a": (SOURCE, "正文", "MANAGER_SERVICE")}
    result = check.fund_notices(catalogs, evidence, AT, lambda _: pytest.fail("重复取件"), lambda: None)
    assert result["checked"] == result["shared_scope_pending"] == 1
    assert result["originals"]["a"]["target_scope"] == "REVIEW_REQUIRED"
    catalogs[check.TARGET] = ([dict(ROW, title_hint="更正")], {})
    result = check.fund_notices(catalogs, evidence, AT, lambda _: None, lambda: None)
    assert result["missing"] == [[check.TARGET, "a"]] and not result["shared_scope_pending"]


def test_current_guard_stops_before_history_read(tmp_path, monkeypatch):
    monkeypatch.setattr(check.company, "ROOT", tmp_path / "exposure")
    directory = tmp_path / "daily-prediction-20261219-fund-008888/worker-evidence/008888/derived"
    directory.mkdir(parents=True)
    (directory / "checked-events.json").write_text("{}", encoding="utf-8")

    def stop():
        raise TimeoutError("到点停止")

    with pytest.raises(TimeoutError):
        check._history(tmp_path, {}, {}, AT, stop)


def test_disclosed_weight_priorities_and_duplicate_bodies_do_not_overstate_coverage(tmp_path, monkeypatch):
    book = {"top10": [dict(code=f"10000{i}.SZ", combined_pct="2.50", name="模拟" + str(i)) for i in range(10)]}
    doc = dict(identity={}, details={"summary": {"missing_company_channels": {}}})
    rows = {("100001", "a"): (DAY, BEFORE, "新产品发布"), ("100002", "b"): (DAY, BEFORE, "业绩预告更正")}
    monkeypatch.setattr(check, "_query_index", lambda *a: (rows, [], {}))
    monkeypatch.setattr(check, "_previous", lambda *a: None)
    index = {"one": dict(title="新产品发布"), "two": dict(title="新产品发布")}
    monkeypatch.setattr(check, "_history", lambda *a: (index, set(), [], []))
    monkeypatch.setattr(check, "_leads", lambda root, doc, stocks, at, kind: {s: {"count": 0} for s in stocks})
    monkeypatch.setattr(check, "_read_original", lambda *a: ("100001", "", dict(listed=DAY)))
    result = check.companies(tmp_path, doc, book, AT, lambda: None)
    assert result["checked_companies"] == 1 and result["checked_weight_pct"] == "2.50"
    assert result["matched"] == 0 and result["pending"] == 2 and result["conflicts"] == ["a"]
    assert "b" in result["companies"]["100002"]["priority_leads"]
    assert not result["adopted_in_predictions"] and not result["evidence_eligible"]
    del index["two"]
    result = check.companies(tmp_path, doc, book, AT, lambda: None)
    assert result["matched"] == 1 and result["pending"] == 1


def test_sample_comparison_distinguishes_title_change_from_new_and_off_page(tmp_path, monkeypatch):
    path = tmp_path / "daily-prediction-20261219-fund-008888/worker-evidence/008888/observations/discovery.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    prior = datetime.fromisoformat(BEFORE)
    stocks = {"100001": {}}
    monkeypatch.setattr(check.watch, "_batch", lambda *a: ({}, prior))
    monkeypatch.setattr(check.watch, "_discovery", lambda *a: ({}, list(stocks), prior))
    old = {("100001", k): (DAY, BEFORE, k) for k in ("a", "b", "c")}
    current = dict(old)
    del current["100001", "a"]
    current["100001", "b"] = (DAY, BEFORE, "修订")
    current["100001", "d"] = (DAY, BEFORE, "新")
    monkeypatch.setattr(check, "_query_index", lambda *a: (old, [], {"source": "sample"}))
    stats = check._previous(tmp_path, {}, {}, stocks, AT, current, lambda: None)
    assert stats["added"] == ["d"] and stats["unchanged"] == 1 and stats["changed"] == ["b"]
    assert stats["outside_sample"] == ["a"]


def test_plan_sample_keeps_no_public_date_and_cannot_substitute_query(monkeypatch, tmp_path):
    stocks = {"100001": {}}
    raw = dict(stage="SCHEDULE_ONLY", event_date="2026-12-22", symbol="100001")
    saved = dict(rows=[raw], response_sha256="a" * 64, observed_at=AFTER, status="SAMPLE",
                 url=check.table_url("calendar", list(stocks), AT))
    sample = {**saved, "rows": [dict(raw, timing="PLAN_TIME_PENDING")], "group": "companies", "excluded_late": 0}
    doc = dict(observed_at=AFTER, details=dict(samples=dict(calendar=sample)))
    monkeypatch.setattr(check.watch, "_read", lambda *a: saved)
    assert check._leads(tmp_path, doc, stocks, AT, "calendar")["100001"] == {"count": 1, "latest": None}
    sample["rows"][0]["timing"] = "CANDIDATE"
    with pytest.raises(ValueError):
        check._leads(tmp_path, doc, stocks, AT, "calendar")
    sample["rows"][0]["timing"] = "PLAN_TIME_PENDING"
    saved["url"] = sample["url"] = "https://example.invalid"
    with pytest.raises(ValueError):
        check._leads(tmp_path, doc, stocks, AT, "calendar")


def test_later_update_cannot_be_backdated_to_original_announcement(monkeypatch, tmp_path):
    stocks = {"100001": {}}
    raw = dict(symbol="100001", notice_date="2026-12-07", UPDATE_DATE=DAY + " 00:00:00", published_date=DAY)
    saved = dict(rows=[raw], response_sha256="a" * 64, observed_at=AFTER, status="SAMPLE",
                 url=check.table_url("earnings", list(stocks), AT))
    sample = {**saved, "rows": [dict(raw, timing="CANDIDATE")], "group": "companies", "excluded_late": 0}
    doc = dict(observed_at=AFTER, details=dict(samples=dict(earnings=sample)))
    monkeypatch.setattr(check.watch, "_read", lambda *a: saved)
    lead = check._leads(tmp_path, doc, stocks, AT, "earnings")["100001"]
    assert lead == dict(count=1, latest=DAY, latest_notice="2026-12-07")
    raw["published_date"] = sample["rows"][0]["published_date"] = raw["notice_date"]
    with pytest.raises(ValueError):
        check._leads(tmp_path, doc, stocks, AT, "earnings")
