"""第三阶段回归使用隔离小样本，不读真实账户和原件，不发请求。"""

import json
from datetime import datetime
from hashlib import sha256

import pytest
from app.commands import fund_stage3_review as review
from app.services import fund_stage3_matrix as matrix
from app.services import fund_stage3_notices as notices
from app.services import fund_stage3_terms as terms

START, END = "2026-11-16", "2026-12-16"
CODE = "002112"
ARTICLE, T_SHARE = notices.ISSUES[CODE]
DAYS = ["2026-11-26", "2026-11-27", terms.CUTOVER]


def test_periods_lookback_and_manager_gaps_are_distinct():
    plan = terms.period_plan(DAYS, DAYS[1:], DAYS[0:1])
    assert plan[CODE]["levels_required"] == DAYS[1:]
    assert plan[CODE]["new_returns"] == DAYS[-1:]
    assert plan[CODE]["term_deposit_after_tax"]["sessions"] == 2
    assert plan["008888"]["official_missing"] == DAYS[1:]
    assert plan["008888"]["index_missing"] == DAYS[:1]
    assert plan["008888"]["missing_also_without_index"] == []
    for record in plan.values():
        assert sum(record["weights_pct"].values()) == 100


@pytest.mark.parametrize(
    "days, index, visible",
    [
        ([], [], []),
        (DAYS[:2], [], []),
        (DAYS[-1:], [], []),
        (DAYS[::-1], [], []),
        (DAYS * 2, [], []),
        (DAYS, [END], []),
        (DAYS, DAYS * 2, []),
        (DAYS, [], DAYS * 2),
    ],
)
def test_invalid_calendar_or_duplicate_proof(days, index, visible):
    with pytest.raises(ValueError):
        terms.period_plan(days, index, visible)


def test_rate_uses_right_column_only_and_grants_nothing():
    title = "金融机构人民币存款基准利率调整表（2015年10月24日）"
    raw = title + " 单位：年利率% 2015年8月26日2015年10月24日 一、活期存款0.35 0.35 半年1.55 1.30 一年1.75 1.50 二年"
    r = terms.rates(raw, title)
    assert r["annual_pct"] == {"demand": "0.35", "term_1y": "1.50"}
    assert r["production_usable"] is False
    for wrong in (raw.replace("1.50", "1.75"), raw.replace("0.35", "0.30"), raw.replace("%", "‰")):
        with pytest.raises(ValueError):
            terms.rates(wrong, title)
    with pytest.raises(ValueError):
        terms.rates(raw, "")


def entry(day=START, key=ARTICLE):
    return dict(ID=key, TITLE="正文标题", FUNDCODE=CODE, PUBLISHDATEDesc=day)


def page(*entries, n=1, total=2):
    return dict(Data=list(entries), TotalCount=total, PageIndex=n, ErrCode=0)


def test_catalog_must_pass_first_day_or_reach_exact_end():
    assert notices.catalog(CODE, [page(entry(), total=1)], START, END) == {ARTICLE: (START, "正文标题")}
    with pytest.raises(ValueError, match="TRUNCATED"):
        notices.catalog(CODE, [page(entry())], START, END)
    hundred = [entry(key=f"AN{i:018d}") for i in range(100)]
    pages = [page(*hundred, total=105), page(entry("2026-11-15"), n=2, total=105)]
    assert len(notices.catalog(CODE, pages, START, END)) == 100
    with pytest.raises(ValueError):
        notices.catalog(CODE, [pages[0], dict(pages[1], TotalCount=106)], START, END)


@pytest.mark.parametrize(
    "p",
    [
        page(entry(), entry()),
        page(entry("2026-12-17")),
        page(dict(entry(), FUNDCODE="008888")),
        page(entry(), n=2),
        page(entry(), entry(END, "AN000000000000000001")),
        page(entry(), total=0),
        page(),
    ],
)
def test_reject_catalog_drift(p):
    with pytest.raises(ValueError):
        notices.catalog(CODE, [p], START, END)


def test_body_late_and_wrong_share_are_not_approved():
    data = dict(
        art_code=ARTICLE,
        notice_title="正文标题",
        notice_date=START,
        notice_content=("新增T类份额" + T_SHARE) * 10,
        security=[{"stock": T_SHARE}],
    )
    raw = json.dumps(dict(success=1, data=data)).encode()
    cutoff = datetime.fromisoformat(END + "T00:30:00+08:00")
    ref = dict(
        url=notices.BODY_URL,
        params=notices.announcement_params(ARTICLE),
        sha256=sha256(raw).hexdigest(),
        received_at=END + "T00:30:01+08:00",
    )

    def check(record):
        return notices.body_check(CODE, ARTICLE, (START, "正文标题"), record, raw, cutoff)

    result, _ = check(ref)
    assert not result["received_by_old_cutoff"] and not result["listed"] and not result["terms_accepted"]
    for invalid in ({"received_at": END}, {"sha256": "0" * 64}, {"original_version": "different"}, {"params": {}}):
        with pytest.raises(ValueError):
            check({**ref, **invalid})
    old = {
        "funds": {
            CODE: dict(
                terms=dict(t_code=T_SHARE, t_terms_apply_to_c=False),
                notice=dict(article=ARTICLE),
                contract=dict(sha256="1" * 64),
            )
        }
    }
    assert notices.applicability(CODE, data, old)["t_terms_apply_to_c"] is False
    old["funds"][CODE]["terms"]["t_terms_apply_to_c"] = True
    with pytest.raises(ValueError, match="WRONG_SHARE"):
        notices.applicability(CODE, data, old)


def test_valuation_announcement_requires_actual_holding():
    data = dict(art_code=notices.ISSUES["017437"][0], notice_content="停牌估值调整 2026年12月14日 00853 02172 02252")
    assert notices.applicability("017437", data, {})["direct_fund_impact"] is None
    with pytest.raises(ValueError, match="VALUATION_SCOPE"):
        notices.applicability("017437", dict(data, notice_content=data["notice_content"][:-1]), {})


def sample_mapping():
    business, vendor = "000171.SH", "000171.CSI"
    first = {"samples": {"index_daily/" + business: dict(status="EMPTY")}}
    second = {
        "samples": {
            "index_basic/" + business: dict(status="EMPTY"),
            "index_basic/" + vendor: dict(
                params=dict(ts_code=vendor, market="CSI"), exact_market=True, exact_fullname=True
            ),
            "index_daily/" + vendor: dict(params=dict(ts_code=vendor), status="SAMPLE"),
        }
    }
    checks = {k: dict(identical=True, within_half_last_digit=True) for k in ("close", "pct_chg", "pre_close")}
    cross = dict(index_000171=dict(strict_index_parser=True, status="MATCH", checks=checks))
    return first, second, cross


@pytest.mark.parametrize(
    "identical, near, expected", [(True, True, "MATCH"), (False, True, "ROUNDING_REVIEW"), (False, False, "CONFLICT")]
)
def test_display_precision_never_grants_production(identical, near, expected):
    first, second, cross = sample_mapping()
    cross["index_000171"]["checks"]["close"].update(identical=identical, within_half_last_digit=near)
    cross["index_000171"]["status"] = expected
    result = matrix.index_mapping(first, second, cross)
    assert result["comparison"] == expected and result["independent_sources"] == 1
    assert not result["production_mapping"] and not result["approved"]


@pytest.mark.parametrize("attribute", ["exact_market", "exact_fullname"])
def test_name_or_market_mismatch_rejects_alias(attribute):
    first, second, cross = sample_mapping()
    second["samples"]["index_basic/000171.CSI"][attribute] = False
    with pytest.raises(ValueError, match="INDEX_MAPPING"):
        matrix.index_mapping(first, second, cross)


def test_inventory_keys_claim_counts_and_receipt_ids():
    kinds = ["QUOTE"] * 100 + ["REPORT"] * 3 + ["ACCOUNT"] * 4 + ["CALENDAR"] * 2 + ["OTHER"] * 94
    rows = [
        dict(
            kind=kind,
            ordinal=i,
            fund_code=CODE,
            field=f"f{i}",
            required_date=END,
            accepted=False,
            old_status="REUSED_VERIFIED" if i <= 109 else "NOT_ATTEMPTED",
            reason="recheck",
            receipt_id=f"{i:064x}",
        )
        for i, kind in enumerate(kinds, 1)
    ]
    original = {"rows": [dict(r) for r in rows]}
    assert len(matrix.check_candidates(rows[:109], rows[109:], original)) == 203
    for patch in (
        dict(ordinal=1),
        dict(receipt_id=rows[0]["receipt_id"]),
        dict(accepted=True),
        dict(required_date=START),
        dict(fund_code="008888"),
        dict(reason=""),
    ):
        with pytest.raises(ValueError):
            matrix.check_candidates(rows[:109], rows[109:-1] + [{**rows[-1], **patch}], original)


def test_missing_inputs_not_implicitly_approved():
    funds = {
        k: dict(account=dict(positive=True, rating_month="2026-11", missing_inputs=["cash_rate"], missing_dates={}))
        for k in matrix.CODES
    }
    result = matrix.missing_inputs(funds)
    assert all(not items["cash_rate"]["resolved"] for items in result.values())
    for patch in (
        dict(positive=False),
        dict(rating_month="2026-10"),
        dict(missing_inputs=["x"]),
        dict(missing_inputs=["cash_rate"] * 2),
    ):
        with pytest.raises(ValueError):
            matrix.missing_inputs({**funds, CODE: dict(account={**funds[CODE]["account"], **patch})})


def test_different_roles_for_mainland_and_overseas():
    assert "us:CLOSE" in matrix.paths("017437", "CLOSE:ABC", ["S06"])
    assert "us:CLOSE" not in matrix.paths("008888", "CLOSE:ABC", ["S06"])
    assert "index_mapping" in matrix.paths(CODE, "CLOSE:000171.SH", ["S05"])
    assert "bond" in matrix.paths(CODE, "CLOSE:CBA00203", ["S05"])
    assert "us:US_REAL_YIELD" in matrix.paths("017437", "analysis_macro", ["C05"])
    assert matrix.responsibility("DEVELOPMENT_REQUIRED", ["bond"], ["S05"])[0] == "PROGRAM_DEFECT"
    assert matrix.responsibility("ACCESS_UNCONFIRMED", ["bond"], ["S05"])[0] == "ACCESS_UNCONFIRMED"


def test_prior_snapshot_needs_the_same_version_and_cannot_be_escalated():
    record = dict(
        production_accepted=0,
        production_writes=False,
        earlier_registry_snapshot=dict(
            same_registry_row=True, same_api_list=True, verified_files=13, authorized_api_names=["index_daily"]
        ),
        index_980017=dict(
            rows=726, scope_proven=False, has_grant_version=False, original={"sha256": "v"}, acquired_at=END
        ),
        conclusions={"eligibility": "HISTORICAL_SCOPE_NOT_PROVEN"},
    )
    data = {"proofs": {"index": dict(sha256="v", received_at=END)}}
    assert review.historical_permission(record, data)["eligibility"] == "HISTORICAL_SCOPE_NOT_PROVEN"
    for patch in (dict(scope_proven=True), dict(acquired_at=START), dict(original={"sha256": "x"})):
        with pytest.raises(ValueError):
            review.historical_permission(dict(record, index_980017={**record["index_980017"], **patch}), data)


def test_api_cards_require_grant_receipt_and_clock():
    grant = dict(
        apis=list(matrix.API_USE),
        status="REGISTERED",
        version="v",
        rate_per_minute=1,
        retention_days=1,
        verified_at=START + "T01:00:00+08:00",
    )
    first = dict(apis={}, samples={}, grants={matrix.TS: grant})
    previous = dict(endpoint="x", interfaces={})
    for k in matrix.API_USE:
        status = "FORMAT_CHANGED" if k == "fund_manager" else "SAMPLE"
        first["apis"][k] = dict(sample_ids=[k], counts={status: 1}, normal_window="unknown")
        first["samples"][k] = dict(
            grant_version="v",
            api=k,
            fields="a,b",
            status=status,
            started_at=START + "T01:00:00+08:00",
            received_at=START + "T01:00:01+08:00",
        )
        previous["interfaces"][k] = dict(
            fields=["a", "b"], sample_success=[], refs=[], unit="units", pages=1, boundary="b"
        )

    def cards():
        return matrix.api_cards(first, dict(grants=first["grants"]), dict(grant_version="v"), previous)

    result = cards()
    assert len(result) == 13 and result["fund_manager"]["decision"] == "PROGRAM_REVIEW"
    sample = first["samples"]["fund_nav"]
    for patch in (dict(fields="a"), dict(grant_version="w"), dict(started_at=START + "T00:00:00+08:00")):
        first["samples"]["fund_nav"] = {**sample, **patch}
        with pytest.raises(ValueError, match="API_SCOPE"):
            cards()


def test_replay_rejects_changed_or_large_receipt(tmp_path):
    path = tmp_path / "sample.json"
    path.write_bytes(b"{}")
    signature = sha256(b"{}").hexdigest()
    assert review.load(path, signature) == {}
    with pytest.raises(ValueError, match="INPUT_BOUNDARY"):
        review.load(path, signature, 1)
    path.write_bytes(b"[]")
    with pytest.raises(ValueError, match="INPUT_CHANGED"):
        review.load(path, signature)
