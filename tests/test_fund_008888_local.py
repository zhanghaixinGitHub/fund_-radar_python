"""专项复算只在隔离测试目录运行，禁止使用真实账户、历史业务文件或在线查询。"""

import json
from datetime import datetime, timedelta

import pytest
from app.services import fund_008888_account as account
from app.services import fund_008888_local as local
from app.services import fund_008888_local_checks as checks
from app.services import fund_008888_local_replay as replay
from app.services.fund_008888_budget_trial import review_check
from app.services.fund_daily_analysis import PERIODS

AT = datetime.fromisoformat("2026-12-20T00:30:00+08:00")


def test_all_gaps_need_proof_and_are_separate_from_acceptance():
    tasks = list(replay.TASKS)
    proofs = {k: {"id": k} for k, _, _ in replay.TASKS.values()}
    result = replay.ledger(tasks, proofs)
    assert len(result) == 29 and len({r["field"] for r in result}) == 29
    assert sum(r["group"] == "READBACK" for r in result) == 8
    assert all(not r["accepted"] for r in result)
    for bad in (tasks[:-1], [*tasks, tasks[0]], [*tasks[:-1], "other"]):
        with pytest.raises(ValueError, match="GAP_SCOPE"):
            replay.ledger(bad, proofs)
    with pytest.raises(ValueError, match="PROOF"):
        replay.ledger(tasks, dict(proofs, companies={}))


def test_acceptance_adds_summary_only_after_binding_without_claiming_delivery(monkeypatch, tmp_path):
    from app.commands.fund_daily_commander import attach_chip_review
    from app.services import fund_daily_focus as focus

    seen = []
    ticket = {"ticket": "BOUND", "before_new_work": "EXISTING_ONLY", "guard": {"supplement_closed": True},
              "local": dict(formal=False, statements=10)}

    def view(directory, code, section):
        seen.append((directory, code, section))
        return ticket

    monkeypatch.setattr(focus, "focus", view)
    result = {"guard": {"stop_new_work": True, "supplement_deadline_at": AT.isoformat()}, "can_finish": False}
    attach_chip_review(tmp_path, result)
    assert not seen
    result["guard"]["stop_new_work"] = False
    attach_chip_review(tmp_path, result)
    assert result["before_new_work"] == "EXISTING_ONLY" and result["guard"]["supplement_closed"]
    assert not result["can_finish"] and result["local_review"]["statements"] == 10
    assert seen == [(tmp_path, "008888", "local")]
    assert set(local.sections_for("prediction_m6_v1")) == {"companies", "valuation", "fundamentals"}
    assert local.sections_for("discovery_discussion") == []


def test_missing_part_isolated_but_storage_error_raises(monkeypatch, tmp_path):
    def fail(*args):
        raise ValueError("private")

    monkeypatch.setitem(local.READERS, "nav", fail)
    assert "private" not in str(local._read_one("nav", tmp_path, AT, AT))

    def broken(*args):
        raise OSError("storage")

    monkeypatch.setitem(local.READERS, "nav", broken)
    with pytest.raises(OSError):
        local._read_one("nav", tmp_path, AT, AT)


def test_valuation_cash_reconciliation():
    first = dict(name="样例", code="X", weight_pct="12", cash_cny="6", ytd_cny="10")
    company = dict(name="样例", weight_pct="12", flows={
        "operatingCashflow": dict(current_cny="6"), "netProfit": dict(current_cny="10")})
    data = dict(valuation=dict(details=dict(stocks=[first])), companies=dict(companies={"X": company}))
    local._crosscheck(data)
    for key in ("name", "weight_pct", "cash_cny", "ytd_cny"):
        old = first[key]
        first[key] = "1"
        with pytest.raises(ValueError, match="ISSUER_CONFLICT"):
            local._crosscheck(data)
        first[key] = old


def test_compact_never_exposes_observation_values_and_uses_dates():
    price = dict(breadth=dict(up=6, flat=0, down=4), combined_pp=0.2)
    data = dict(brief={"trade_day": "2026-12-18"}, missing=["缺五日原件"],
                details=dict(observation_only={"classified_net_cny": -2000000},
                             exchange_observation={"shares": "secret"},
                             registered={"daily": {"2026-12-18": price}}))
    result = local.compact({"market": data})["market"]
    assert result["daily"] == [["2026-12-18", 6, 0, 4, 0.2]]
    assert "secret" not in str(result) and "classified" not in str(result)


def test_query_clock_not_in_source_version(monkeypatch):
    ref = dict(evidence_until="time1", receipt="v1")
    part = dict(brief={"scenario": {"count": 1}}, gaps=[], sources=ref)
    monkeypatch.setattr(local, "analyze", lambda *args: {"valuation": part})
    version = local.daily(None, AT, AT, "valuation")["version"]
    ref["evidence_until"] = "time2"
    assert local.daily(None, AT, AT, "valuation")["version"] == version
    ref["receipt"] = "v2"
    assert local.daily(None, AT, AT, "valuation")["version"] != version


def test_directory_same_issuer_institution_year_before_cutoff_only():
    row = dict(timing="CANDIDATE", symbol="000001", published_date="2026-12-12", article_id="A",
               institution_id="1", authors="作者", eps_by_year={"2026": "9.5"})
    rows = [row, row, dict(row, article_id="B", published_date="2026-12-20"),
            dict(row, article_id="C", published_date="2026-12-13", institution_id="2")]
    samples = {"report_000001": {"status": "SAMPLE", "rows": rows}}
    assert checks._research(samples, AT) == dict(reports=2, comparable_groups=0, confirmed_revision=False)
    rows.append(dict(row, article_id="D", published_date="2026-12-14"))
    assert checks._research(samples, AT) == dict(reports=3, comparable_groups=1, confirmed_revision=False)


def test_history_only_measures_observations(monkeypatch, tmp_path):
    nav = dict(hash="a" * 64, observed_at=(AT - timedelta(hours=3)).isoformat(), value="9.5")
    row = dict(base_nav=nav, end_nav=dict(nav, value="10"), actual="UP", decision="UP", horizon="T1",
               adopted_at="2026-12-15T00:30:00+08:00", base="2026-12-14", target="2026-12-15", actual_date="2026-12-15")
    limits = {h: dict(matches=int(h == "T1"), sample_count=int(h == "T1")) for h in PERIODS}
    data = dict(fund_code="008888", cutoff=AT.isoformat(), excluded_from_accuracy=True,
                observations=[row], sample_count=1, horizons=limits)
    doc = dict(history=dict(factor_history=data), read_at=AT.isoformat())
    monkeypatch.setattr(checks, "read", lambda path: doc)
    assert not checks.outcomes(tmp_path, AT, AT)["eligible_for_accuracy"]
    late = dict(nav, observed_at=(AT + timedelta(days=1)).isoformat())
    for bad in (dict(row, actual="DOWN"), dict(row, base_nav=late)):
        data["observations"] = [bad]
        with pytest.raises(ValueError):
            checks.outcomes(tmp_path, AT, AT)
    data["observations"] = [row, row]
    with pytest.raises(ValueError, match="DUP"):
        checks.outcomes(tmp_path, AT, AT)


def test_settlement_version_and_original(monkeypatch, tmp_path):
    sentence = "投资者赎回申请生效后，基金管理人将在T＋7日(包括该日)内将赎回款项划往基金份额持有人账户。"
    raw = json.dumps({"data": {"notice_content": sentence}}).encode()
    monkeypatch.setattr(checks, "original_bytes", lambda *a, **kw: raw)
    evidence = dict(raw_path=str(tmp_path), raw_sha256=checks.PROSPECTUS)
    assert checks.settlement(evidence)["original"] == sentence
    with pytest.raises(ValueError, match="REVISION"):
        checks.settlement(dict(evidence, raw_sha256="b" * 64))
    raw = json.dumps({"data": {"notice_content": sentence.replace("T＋7日", "7个工作日")}}).encode()
    with pytest.raises(ValueError):
        checks.settlement(evidence)


@pytest.mark.parametrize("wording,bad", [("正常赎回下单后七个工作日内划款", True), ("7个自然日内到账", True),
                                         ("赎回持有不足7天收1.50%，到账看渠道", False)])
def test_model_is_not_the_source_for_settlement_days(wording, bad):
    packet = dict(scope="ISOLATED_REPLAY", batch_key="key", published=False, account={"settlement": "另附"})
    periods = [dict(horizon=h, direction="UP", confidence="LOW", support="a", against="b",
                    reason="why", flip="if", gap="gap") for h in PERIODS]
    advice = dict(decision="HOLD", new_funds="PAUSE", missing=["channel"], reason=wording,
                  reassessment_conditions=["if"])
    result = review_check(packet, dict(batch_key="key", periods=periods, advice=advice))
    assert bool(result["review_issues"]) == bad and result["reference_advice"] != bad


@pytest.mark.parametrize("wording,bad", [("7个工作日内划款", True), ("正常情况下T＋7日内划款", False),
                                         ("T+7日保证到账", True)])
def test_settlement_qualified_only_for_matching_source(wording, bad):
    ref = checks.PROSPECTUS
    scope = dict(fund_code="008888", channel="渠道", share_class="C")
    fields = {k: dict(scope, status="VERIFIED", source_ref=ref, result="已核", checked_at=AT.isoformat())
              for k in account.CONDITIONS}
    fields["settlement"]["result"] = wording
    conditions = dict(scope, source_ref=ref, checks=fields, checked_at=AT.isoformat())
    refs = {ref: dict(scope, received_at=AT.isoformat())}
    gaps = account.trade_gaps(conditions, refs, AT, lambda *args: True)
    assert ("advice_conditions.settlement" in gaps) == bad
