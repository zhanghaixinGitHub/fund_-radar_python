"""008888 估值只读试算，不取用本机真实账号、生产目录或任何网络数据。"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_valuation as val
from app.services.direction_1d_protocol import digest

AT = datetime.fromisoformat("2026-12-20T00:30:00+08:00")
DAY = "2026-12-18"


def test_shares_from_intersecting_intervals_or_verified_issued_shares():
    body = "持股比例境内法人200,00020.00无境外自然人100,00010.00其他50,0005.00"
    bounds, rows = val._share_bounds(body, "600000.SH")
    assert bounds == (999751, 1000250)
    assert rows[0] == [200000, "20.00"]
    text = "截至本报告期末，本公司已发行1,000,000股，其中" + body
    assert val._share_bounds(text, "600000.SH")[0] == (1000000, 1000000)
    with pytest.raises(ValueError, match="ISSUED_SHARES"):
        val._share_bounds(text.replace("1,000,000", "1,500,000"), "600000.SH")
    with pytest.raises(ValueError, match="INCONSISTENT_SHARES"):
        val._share_bounds(body.replace("50,000", "40,000"), "600000.SH")


def test_sz_share_amount_is_not_balance_sheet_capital():
    text = "股本643,943,393.00持股比例境内自然人21.93%141,562,196其他4.91%31,720,030境外法人3.38%21,826,032"
    assert val._share_bounds(text, "300604.SZ")[0] == (645371923, 645665660)
    with pytest.raises(ValueError, match="SHARE_ROWS"):
        val._share_bounds(text.replace("4.91%", "4.9%"), "300604.SZ")


@pytest.mark.parametrize(("unit", "line", "amount"), [
    ("千元", "172,878,828150,823,788", "172878828000"),
    ("元", "42,793,194,678.9337,725,889,397.50", "42793194678.93"),
])
def test_parent_equity_excludes_minority_interest_and_uses_current_column(unit, line, amount):
    text = f"合并资产负债表单位：{unit}归属于母公司所有者权益（或股东权益）合计{line}少数股东权益"
    assert val._book_value(text) == Decimal(amount)
    with pytest.raises(ValueError, match="BALANCE_UNIT"):
        val._book_value(text.replace("单位：", "计量："))


def valued(name, annual, ytd, prior, quantity, price, weight="10", cash=1):
    stock = dict(code=name, name=name, combined_pct=weight)
    facts = dict(shares=(Decimal(quantity), Decimal(quantity)), holders=[], annual_profit=Decimal(annual),
                 ytd=Decimal(ytd), prior_ytd=Decimal(prior), equity=Decimal(50), cash=Decimal(cash))
    return val._value(facts, stock, Decimal(price))


def test_total_profit_handles_split_without_adding_unadjusted_per_share_earnings():
    before, _ = valued("甲", 10, 18, 8, 100, 2)
    after, _ = valued("甲", 10, 18, 8, 200, 1)
    for key, expected in (("pe_static", "20.00"), ("pe_ttm", "10.00"), ("pb", "4.00")):
        assert before[key] == after[key] == [expected, expected]
    assert val._range([Decimal("1.002"), Decimal("1.004")]) == ["1.00", "1.01"]


def test_portfolio_uses_earnings_yield_and_preserves_loss_and_partial_weight():
    gain = valued("甲", 20, 12, 12, 100, 2, "20", cash=-2)
    loss = valued("乙", 10, 5, 20, 100, 2)
    assert loss[0]["pe_ttm"] is None
    assert val._aggregate([loss])["pe_ttm"] is None
    combined = val._aggregate([gain, loss])
    assert combined["coverage_pct"] == "30" and combined["negative_operating_cash_weight_pct"] == "20"
    assert combined["pe_ttm"] == ["17.14", "17.15"]
    assert combined["pe_static"] == ["12.00", "12.00"]
    assert val._aggregate([])["pe_ttm"] is None


def test_dependency_on_one_issuer_uses_covered_earnings_and_renormalizes_remaining_weight():
    first = valued("甲", 20, 10, 10, 100, 2, "30")
    second = valued("乙", 10, 10, 10, 100, 2, "20")
    risk = val._aggregate([first, second])["earnings_concentration"]
    assert risk["name"] == "甲" and risk["share_of_covered_earnings_pct"] == ["75.00", "75.00"]
    assert risk["pe_ttm_without_stock"] == ["20.00", "20.00"]
    assert "earnings_concentration" not in val._aggregate([first, first])


def live(monkeypatch, tmp_path):
    directory = tmp_path / ".local-runs" / "daily-prediction-20261220-fund-008888"
    gate = tmp_path / ".local-runs/daily-recovery/funds/008888"
    gate.mkdir(parents=True)
    (gate / "armed.json").touch()
    def at(n):
        return (AT + timedelta(minutes=n)).isoformat()

    binding = dict(scope=["008888"], job_id="live", day=str(AT.date()), owner_hash=digest("example"),
                   window=dict(base_nav_date=DAY, deadline_at=at(140)))
    ticket = dict(thread_id="test", armed_at=at(1), fund_code="008888", day=binding["day"], identity=binding,
                  enabled=True, run_dir=str(directory))
    order = dict(sequence=1, worker="review", deadline_at=at(121), dispatched_at=at(2), run_dir=str(directory))
    key = digest([binding, ticket["thread_id"], ticket["armed_at"], order])
    order["assignment_id"] = key
    row = dict(field="CLOSE:159995.SZ", fund_code="008888", information_cutoff=at(0), required_date=DAY,
               status="REUSED_VERIFIED", observations={"value": "ok"})
    receipt = dict(identity=binding, fund_code="008888", reviewed_by="test", dispatch=order, items=[row])
    token = val.replay.receipt_id(receipt)
    events = [dict(action="DISPATCH", fund_code="008888", at=at(2), **order),
              dict(action="MERGE", fund_code="008888", assignment_id=key, receipt_id=token, at=at(3)),
              dict(action="ACCEPT", fund_code="008888", assignment_id=key, receipt_id=token, at=at(4))]
    accepted = {token: dict(worker="review", accepted_at=at(4), assignment_id=key)}
    files = {
        "run.json": binding, "armed.json": ticket, "active-session.json": ticket.copy(),
        "supplement-catalog.json": dict(binding, tasks=[row]),
        "commander.json": dict(identity=binding, accepted_receipts=accepted, events=events),
        "worker-receipts/008888.json": receipt,
        "supplement-funds/008888.json": dict(binding, fund_code="008888", items=[row.copy()]),
    }

    def read(path):
        if path.name == "008888.json":
            return files[path.parent.name + "/" + path.name]
        assert path.name in files, path
        return files[path.name]

    monkeypatch.setattr(val, "PROJECT", tmp_path)
    monkeypatch.setattr(val, "read", read)
    monkeypatch.setattr(val.replay, "identity", lambda s: s)
    monkeypatch.setattr(val.replay, "scope_of", lambda s: SimpleNamespace(cutoff=at(0)))
    return directory, files


def test_live_current_ledger_does_not_need_closed_report_or_old_versions(monkeypatch, tmp_path):
    directory, files = live(monkeypatch, tmp_path)
    _, day, source = val._batch(directory, AT, AT + timedelta(minutes=46))
    assert day == DAY and source["evidence_until"] == (AT + timedelta(minutes=31)).isoformat()
    assert source["receipt_id"] in files["commander.json"]["accepted_receipts"]


@pytest.mark.parametrize("failure", ["marker", "late", "wrong_day", "changed_ledger", "unaccepted", "wrong_order"])
def test_unproven_current_round_returns_no_model_facts(monkeypatch, tmp_path, failure):
    directory, files = live(monkeypatch, tmp_path)
    control = files["commander.json"]
    observed = AT + timedelta(minutes=5)
    if failure == "marker":
        files["active-session.json"]["thread_id"] = "other"
    elif failure == "late":
        observed = AT + timedelta(minutes=3)
    elif failure == "wrong_day":
        files["run.json"]["day"] = "2026-12-19"
    elif failure == "changed_ledger":
        files["supplement-funds/008888.json"]["items"][0]["status"] = "REVIEW_REQUIRED"
    elif failure == "unaccepted":
        control["accepted_receipts"].clear()
    else:
        control["events"][0]["worker"] = "other"
    result = val.analyze(directory, AT, observed)
    assert not result["brief"] and result["gaps"] == ["BATCH_OR_ACCEPTED_EVIDENCE_UNVERIFIED"]


def test_same_day_etf_nav_after_cutoff_is_excluded_from_model_and_source_hash_is_required(monkeypatch, tmp_path):
    folder = tmp_path / "worker-evidence/008888/observations"
    folder.mkdir(parents=True)
    path = folder / "nav.raw"
    body = f'<input id="fundcode" value="159995">单位净值<td>{DAY}</td><td><span>0.8777</span></td>'.encode()
    path.write_bytes(body)
    seen = AT + timedelta(minutes=5)
    ref = dict(path=str(path), observed_at=seen.isoformat(), sha256=sha256(body).hexdigest(), status=200,
               size=len(body), url="https://www.chinaamc.com/product/fundLishijingzhi.do?fundcode=159995")
    monkeypatch.setattr(val, "_batch", lambda *args: (None, DAY, dict(evidence_until=seen.isoformat())))
    monkeypatch.setattr(val, "_holdings", lambda *args: (_ for _ in ()).throw(ValueError("MISSING")))
    monkeypatch.setattr(val, "read", lambda path: {"nav-159995": ref})
    monkeypatch.setattr(val, "_close", lambda *args: (Decimal("0.877"), {}))
    result = val.analyze(tmp_path, AT, seen)
    assert result["details"]["etf"]["premium_pct"] == "-0.079754"
    assert "ETF_NAV_PUBLICATION_TIME_UNPROVEN" in result["gaps"] and not result["brief"]
    json.dumps(result, allow_nan=False)
    ref["sha256"] = "0" * 64
    assert "ETF_NAV_OR_PRICE_UNVERIFIED" in val.analyze(tmp_path, AT, seen)["gaps"]
