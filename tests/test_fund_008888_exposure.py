"""008888 试跑前材料隔离核验。禁止依赖本地业务数据、外网或实际授权。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.services import fund_008888_exposure as chip
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope

AT = datetime.fromisoformat("2026-12-18T00:30:00+08:00")
OWNER = digest("test-only")
SCOPE = Scope(OWNER, "008888", "fixture", AT.isoformat())


def books():
    stocks = {f"{i:06d}.SZ": f"示例公司{i}" for i in range(1, 11)}
    direct = dict(code=chip.CODE, target=Decimal("92.30"), stocks=stocks, version=digest("direct"),
                  weights={code: Decimal("0.1") for code in stocks},
                  received_at="2026-11-01T00:00:00+08:00", published_on="2026-10-27")
    etf = dict(direct, code=chip.ETF, target=None, version=digest("target"),
               weights={code: Decimal("8.00") for code in stocks})
    return direct, etf


def permission():
    rules = [dict(fund_code=chip.CODE, purpose="RATING", resource="REPORT_BODY", entity="fund:" + code,
                  market="CN", field=field, basis="DISCLOSED_NAV_WEIGHT") for code in (chip.CODE, chip.ETF)
             for field in ("holdings", "report" if code == chip.CODE else "target_159995")]
    grant = dict(valid_from="2026-09-01T00:00:00+08:00", expires_at="2027-01-01T00:00:00+08:00",
                 owner_hash=OWNER, use="AUTHORIZED_RESEARCH_REPLAY", store_original=True, recheck=True,
                 period_from=chip.Q3, period_through=chip.Q3, permissions=rules)
    return dict(source_code="EASTMONEY_FUND", source_id="test-only", enabled=True, license_scope=json.dumps(grant),
                authorized_api_names=["REPORT_BODY"], authorization_verified_at="2026-08-31T00:00:00+08:00",
                retention_days=120, rate_limit_per_minute=5)


def test_weights_use_nav_denominator_and_keep_unknown_tail():
    got = chip._combine(*books())
    assert Decimal(got["covered_pct"]) == Decimal("74.84")
    assert Decimal(got["uncovered_pct"]) == Decimal("25.16")
    assert Decimal(got["top10"][0]["combined_pct"]) == Decimal("7.484")
    assert not got["full_portfolio"]


@pytest.mark.parametrize("failure", ["date", "share", "target", "id", "latest", "weight", "registered", "received"])
def test_current_snapshot_must_match_the_announcement_and_each_disclosed_row(monkeypatch, failure):
    code = chip.CODE
    article = "AN202610271830986930"
    key = digest("receipt")
    title = "示例联接基金2026年第3季度报告"
    source = dict(article_id=article, file=f"sources/{key}.json", received_at="2026-10-30T00:30:00+08:00",
                  params=chip.announcement_params(article), published_on="2026-10-27",
                  title=title, url=chip.BODY_URL, sha256=key)
    link = dict(stockCode="159995", stockName="华夏国证半导体芯片交易型开放式指数证券投资基金", weightPct="92.30")
    stocks = [dict(stockCode=f"{i:06d}.SZ", stockName=f"样例{i}", weightPct="0.10") for i in range(1, 11)]
    row = dict(sourceArticleId=article, publishedDate=source["published_on"], sourceUrl="https://example.invalid",
               endDate=chip.Q3, title=title, fullDisclosure=False, id=key, disclosedWeightPct="1.00", holdings=stocks,
               investmentGroups=[dict(name="基金持仓", holdings=[link])])
    snapshot = dict(fundCode=code, collectedAt="2026-12-01T12:12:12+08:00", reports=[row])
    rows = [f"{i} {i:06d} 样例{i} 1,000 1,100.00 0.10" for i in range(1, 11)]
    body = title + "2026年9月30日 基金主代码159995\n投资目标基金明细\n1 示例 2,000.00 92.30\n前十名股票投资明细\n"
    data = dict(art_code=article, notice_title=title, notice_date="2026-10-27", attach_url=row["sourceUrl"],
                security=[dict(stock=code, short_name="样例联接C")], notice_content=body + "\n".join(rows))
    monkeypatch.setattr(chip, "_raw", lambda *a: dict(data=data, success=1))
    monkeypatch.setattr(chip, "get_settings", lambda: SimpleNamespace(fund_material_directory="D:/fixture"))
    assert chip._quarter(code, snapshot, source, AT)["target"] == Decimal("92.30")
    if failure == "date":
        data["notice_date"] = "2026-10-28"
    elif failure == "share":
        data["security"][0]["stock"] = "008887"
    elif failure == "target":
        link["stockCode"] = "159801"
    elif failure == "id":
        source["sha256"] = digest("other")
    elif failure == "latest":
        snapshot["reports"].append(dict(row, endDate="2026-12-31"))
    elif failure == "weight":
        stocks[0]["weightPct"] = "1.00"
    elif failure == "registered":
        data["notice_content"] = data["notice_content"].replace("92.30", "91.30")
    elif failure == "received":
        source["received_at"] = "2026-12-18T00:31:00+08:00"
    with pytest.raises(ValueError):
        chip._quarter(code, snapshot, source, AT)


@pytest.mark.parametrize("failure", ["unknown", "missing", "wrong_target", "different_name", "negative", "too_much"])
def test_incomplete_layers_cannot_look_like_zero(failure):
    own, target = books()
    key = "000001.SZ"
    if failure == "unknown":
        target["weights"][key] = None
    elif failure == "missing":
        del own["weights"][key]
    elif failure == "wrong_target":
        target["code"] = "159801"
    elif failure == "different_name":
        target["stocks"] = {**target["stocks"], key: "另一个公司"}
    elif failure == "negative":
        own["weights"][key] = Decimal("-1")
    else:
        target["weights"][key] = Decimal("31")
    with pytest.raises(ValueError):
        chip._combine(own, target)


@pytest.mark.parametrize("failure", ["purpose", "expired", "too_late", "retention", "owner", "url", "disable",
                                     "recheck", "partial", "period", "api", "duplicate", "no_store", "revoked"])
def test_disclosures_never_borrow_history_or_permissions(failure):
    row = permission()
    grant = json.loads(row["license_scope"])
    exposure = chip._combine(*books())
    if failure == "purpose":
        grant["permissions"][0]["purpose"] = "PREDICTION"
    elif failure == "expired":
        grant["expires_at"] = AT.isoformat()
    elif failure == "too_late":
        grant["valid_from"] = AT.isoformat()
    elif failure == "retention":
        row["retention_days"] = 30
    elif failure == "owner":
        grant["owner_hash"] = digest("other")
    elif failure == "url":
        row["source_code"] = "TUSHARE_PRO_FUND"
    elif failure == "disable":
        row["enabled"] = False
    elif failure == "recheck":
        grant["recheck"] = False
    elif failure == "partial":
        grant["permissions"] = grant["permissions"][:2]
    elif failure == "period":
        grant["period_through"] = "2026-06-30"
    elif failure == "api":
        row["authorized_api_names"] = ["fund_daily"]
    elif failure == "no_store":
        grant["store_original"] = False
    elif failure == "revoked":
        row["authorization_verified_at"] = AT.isoformat()
    row["license_scope"] = json.dumps(grant)
    if failure == "duplicate":
        row["license_scope"] = '{"recheck":false,' + row["license_scope"][1:]
    assert not chip._permit(row, SCOPE, AT, AT, "holdings", exposure["reports"])


def test_monthly_rechecks_own_disclosure_without_certifying_unrelated_peers(monkeypatch):
    exposure = chip._combine(*books())
    grant = permission()
    monkeypatch.setattr(chip, "_permissions", lambda session: grant)
    monkeypatch.setattr(chip, "now", lambda: AT)
    monkeypatch.setattr(chip, "owner_id", lambda: "test-only")
    monkeypatch.setattr(chip, "_disclosed", lambda at: (exposure, []))
    monkeypatch.setattr(chip, "_monthly", lambda t, x: ({}, {"verified_at": "2026-12-03T09:00:00+08:00"}))
    monkeypatch.setattr(chip, "_peers", lambda *args: {})
    available = {"nav": [chip.END], "_rating_checks": {"cash_rate": {"status": "PENDING"}}}
    before = deepcopy(available)
    chip.apply_existing(None, SCOPE, AT, ["2026-10-30"], available)
    chip.apply_existing(None, SCOPE, AT - timedelta(days=1), [chip.END], available)
    assert available == before
    chip.apply_existing(None, SCOPE, AT, [chip.END], available)
    assert {key for key, v in available.items() if v is True} == {"report", "target_159995", "holdings"}
    assert available["nav"] == [chip.END] and available["_rating_checks"]["cash_rate"] == {"status": "PENDING"}
    assert available["_rating_checks"]["peer_holdings"]["status"] == "REVIEW_REQUIRED"
    grant["enabled"] = False
    chip.apply_existing(None, SCOPE, AT, [chip.END], available)
    assert not any(available.get(key) for key in chip.FIELDS)
    assert available["_rating_checks"]["holdings"]["status"] == "NO_PERMISSION"


def test_wrong_owner_cannot_reach_source_or_use_prior_check(monkeypatch):
    monkeypatch.setattr(chip, "owner_id", lambda: "foreign")
    monkeypatch.setattr(chip, "now", lambda: AT)
    monkeypatch.setattr(chip, "_disclosed", lambda _: pytest.fail("must check binding first"))
    available = {}
    chip.apply_existing(None, SCOPE, AT, [chip.END], available)
    assert all(row["status"] == "VERSION_REVIEW" for row in available["_rating_checks"].values())


@pytest.mark.parametrize("failure", ["raw_hash", "unit", "previous", "wrong_code", "cash", "page"])
def test_same_page_must_substantiate_both_periods_and_currency(failure):
    pages = ["示例股份 000001 2026年第三季度报告 合并利润表 2026年1—9月 单位：千元 "
             "营业总收入 3,000 2,000 归属于母公司股东的净利润 1,200 1,000",
             "合并现金流量表 2026年1—9月 单位：千元 经营活动产生的现金流量净额 -1,100 1,300"]
    values = dict(revenue=3000000, netProfit=1200000, operatingCashflow=-1100000)
    proof = dict(revenue=dict(line="营业总收入 3,000 2,000", unit="千元", previous=2000000, page=1),
                 netProfit=dict(line="归属于母公司股东的净利润 1,200 1,000", unit="千元", previous=1000000, page=1),
                 operatingCashflow=dict(line="经营活动产生的现金流量净额 -1,100 1,300", unit="千元",
                                        previous=1300000, page=2))
    doc = {"from": proof, "values": values, "pages": 2}
    assert chip._figures(doc, pages, "000001.SZ", "示例股份")["operatingCashflow"] == (-1100000, 1300000)
    if failure == "raw_hash":
        pages[0] = pages[0].replace("3,000", "3,010")
    elif failure == "unit":
        proof["netProfit"]["unit"] = "元"
    elif failure == "previous":
        proof["revenue"]["previous"] = 1000000
    elif failure == "wrong_code":
        pages[0] = pages[0].replace("000001", "000002")
    elif failure == "cash":
        values["operatingCashflow"] *= -1
    else:
        proof["operatingCashflow"]["page"] = 1
    with pytest.raises(ValueError):
        chip._figures(doc, pages, "000001.SZ", "示例股份")


def test_only_missing_binary_can_reuse_same_version_complete_text(monkeypatch):
    url = "https://static.cninfo.com.cn/finalpage/2026-10-23/00001.PDF"
    key = chip._identities(url, "pdf", None, "00001")[1]
    ref = dict(request_hash=key, sha256=digest("test"), byte_count=100)
    doc = dict(original=ref, url=url, id="00001")
    text = SimpleNamespace(kind="PDF", source_hash=ref["sha256"], source_size=100, complete=True,
                           extracted={"pdfium": ["first"]})
    monkeypatch.setattr(chip, "read", lambda _: ref)
    monkeypatch.setattr(chip, "repository", lambda: SimpleNamespace(get=lambda **kwargs: text))

    def absent(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(chip, "lookup_original", absent)
    assert chip._pdf(doc) == (["first"], "VERIFIED_STORED_TEXT")
    text.source_hash = digest("other")
    with pytest.raises(ValueError):
        chip._pdf(doc)

    def failed(*args, **kwargs):
        raise OSError("storage error")

    monkeypatch.setattr(chip, "lookup_original", failed)
    with pytest.raises(OSError):
        chip._pdf(doc)


def test_cutoff_never_infers_publication_at_midnight_or_early_retrieval():
    chip._dates("2026-12-16", (AT - timedelta(minutes=2)).isoformat(), AT)
    with pytest.raises(ValueError):
        chip._dates("2026-12-18", (AT - timedelta(minutes=2)).isoformat(), AT)
    with pytest.raises(ValueError):
        chip._dates("2026-12-16", (AT + timedelta(seconds=1)).isoformat(), AT)


def test_split_needs_date_ratio_and_both_share_totals():
    text = ("或有事项、资产负债表日后事项的说明 2026年7月6日（份额拆分权益登记日）进行了基金份额拆分，拆分比例为1：2。"
            "拆分前基金份额总额为11,195,563,006.00份，拆分后基金份额总额为22,391,126,012.00份")
    assert chip._split(text)["retrospective"]
    with pytest.raises(ValueError):
        chip._split(text.replace("1：2", "2：1"))


@pytest.mark.parametrize("needle,altered", [
    ("159813", "159995"), ("95%", "90%"), ("94.53", "93.37"), ("净值比例", "总资产比例"),
    ("股票投资明细注：无。", "股票投资明细"), ("2026年9月30日", "2026年6月30日"),
])
def test_peer_nav_weight_is_not_the_asset_weight_or_a_missing_position(needle, altered):
    data = dict(notice_title="示例联接", notice_date="2026-10-26", security=[dict(stock="012970", short_name="联接C")])
    body = ("示例联接2026年9月30日 012970 目标159813 国证半导体芯片指数收益率*95%+活期存款利率（税后）*5%"
            "5.1 总资产比例 1权益投资--其中：股票--2基金投资 1,330,228,219.98 93.37 "
            "5.3前十名股票投资明细注：无。5.9 前十名基金投资明细 净值比例（%） 1,330,228,219.98 94.53 5.10")
    got = chip._quarter_peer("012970", data, body)
    assert got["target_pct"] == "94.53" and got["direct_count"] == 0
    with pytest.raises(ValueError):
        chip._quarter_peer("012970", data, body.replace(needle, altered))
