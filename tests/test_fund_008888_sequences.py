"""只使用隔离样本，不能借真实批次、行情服务或机器上的已登录账户通过测试。"""

import json
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from app.services import fund_008888_sequences as seq

DAYS = [f"2026-12-{n}" for n in (11, 14, 15, 16, 17, 18)]
CUTOFF = datetime.fromisoformat("2026-12-20T00:30:00+08:00")
AS_OF = CUTOFF + timedelta(minutes=30)


def test_prices_require_a_base_and_every_trade_day():
    prices = [100, 120, 90, 110, 105, 110]
    points = {d: {"close": price, "amount_cny": 1} for d, price in zip(DAYS, prices, strict=True)}
    five = seq._prices(points, DAYS)["5"]
    assert five["return_pct"] == 10 and five["max_drawdown_pct"] == -25
    assert five["peak"] == DAYS[1] and five["trough"] == DAYS[2] and five["turnover_cny"] == 5
    del points[DAYS[3]]
    assert set(seq._prices(points, DAYS)) == {"1"}
    points[DAYS[-1]]["close"] = 0
    with pytest.raises(ValueError):
        seq._prices(points, DAYS)


def test_registered_five_day_uses_first_previous_close_and_converts_turnover():
    daily = {}
    for day, previous, close in zip(DAYS[1:], [100, 120, 90, 110, 100], [120, 90, 110, 100, 110], strict=True):
        daily[day] = dict(current_recheck=day == DAYS[-1], etf=dict(
            ts_code=seq.TARGET, trade_date=day.replace("-", ""), close=close, pre_close=previous, amount=10.1))
    periods = seq._registered_etf(daily, DAYS)
    assert periods["5"] == dict(base=DAYS[0], through=DAYS[-1], return_pct=10, max_drawdown_pct=-25,
                                peak=DAYS[1], trough=DAYS[2], turnover_cny=50500)
    assert periods["1"]["return_pct"] == 10 and periods["1"]["turnover_cny"] == 10100
    assert periods["2"]["return_pct"] == 0
    daily[DAYS[2]]["etf"]["close"] = 91
    assert set(seq._registered_etf(daily, DAYS)) == {"1", "2"}
    del daily[DAYS[-2]]
    assert set(seq._registered_etf(daily, DAYS)) == {"1"}
    daily[DAYS[-1]]["current_recheck"] = False
    assert not seq._registered_etf(daily, DAYS)


def test_classified_flow_excludes_turnover_and_rejects_duplicates():
    rows = [dict(board="BK1036", method="EASTMONEY_ORDER_CLASSIFICATION", trade_date=d, main_net_cny=v,
                 amount_cny=50000) for d, v in zip(DAYS[1:], [-7, 9, 0, -1, -2], strict=True)]
    summary = seq._flows(rows, DAYS)["5"]
    assert summary["classified_net_cny"] == -1 and summary["trailing_negative_days"] == 2
    assert summary["positive_days"] == 1 and summary["negative_days"] == 3
    assert "5" not in seq._flows(rows[1:], DAYS)
    with pytest.raises(ValueError):
        seq._flows([*rows, rows[0]], DAYS)
    with pytest.raises(KeyError):
        seq._flows([dict(board="BK1036", method=rows[0]["method"], trade_date=DAYS[-1], amount_cny=1)], DAYS)


def test_missing_price_is_never_flat():
    day = DAYS[-1]
    moves = {(day, "a"): 0, (day, "b"): 2, (day, "c"): None, (day, "d"): -1}
    assert seq._breadth(moves, "abcde", [day]) == [
        dict(date=day, up=1, down=1, flat=1, matched=3, missing=["c", "e"])
    ]


def test_directory_cannot_become_formal_or_use_late_samples(monkeypatch, tmp_path):
    identity = dict(scope=[seq.CODE], window=dict(base_nav_date=DAYS[-1], calendar_version="test"),
                    day="2026-12-20", job_id="batch", owner_hash="owner")
    sample = dict(status="SAMPLE", observed_at=AS_OF.isoformat(), response_sha256="a" * 64,
                  url="https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get?secid=90.BK1036",
                  rows=[dict(trade_date=DAYS[-1], board="BK1036", method="EASTMONEY_ORDER_CLASSIFICATION",
                             main_net_cny=52, timing="SESSION_REVIEW")])
    packet = dict(fund_code=seq.CODE, cutoff=CUTOFF.isoformat(), identity=identity, observed_at=AS_OF.isoformat(),
                  evidence_eligible=False, details=dict(samples=dict(sector=sample)))
    files = {"commander.json": {"identity": identity}, "discovery.json": packet}
    monkeypatch.setattr(seq, "read", lambda path: files[path.name])
    monkeypatch.setattr(seq, "PROJECT", tmp_path)
    monkeypatch.setattr(seq, "calendar", lambda: ([datetime.fromisoformat(d).date() for d in DAYS], "test"))
    monkeypatch.setattr(seq, "required_session", lambda cutoff: DAYS[-1])
    result = seq.analyze(tmp_path, CUTOFF, AS_OF)
    assert result["details"]["observation_only"]["sector"]["1"]["classified_net_cny"] == 52
    assert not result["verified"] and not result["brief"]["etf"] and "sector" not in result["brief"]
    assert result["sources"]["sample_sector"]["evidence_eligible"] is False
    assert any("查变" in s for s in result["missing"])
    json.dumps(result, allow_nan=False)
    sample["observed_at"] = (AS_OF + timedelta(seconds=1)).isoformat()
    assert not seq.analyze(tmp_path, CUTOFF, AS_OF)["details"]["observation_only"]
    sample["observed_at"] = AS_OF.isoformat()
    sample["rows"][0]["trade_date"] = "2026-12-21"
    assert not seq.analyze(tmp_path, CUTOFF, AS_OF)["details"]["observation_only"]
    with pytest.raises(ValueError):
        seq.analyze(tmp_path, CUTOFF.replace(tzinfo=None), AS_OF)


@pytest.fixture
def frozen(monkeypatch):
    refs = {code: dict(version=seq.digest(code), published_on="2026-10-27", received_at="2026-10-28T20:00:00+08:00")
            for code in [seq.CODE, "159995"]}
    stocks = [dict(code=s, direct_pct="0.1", etf_pct="5", combined_pct="4.6", via_etf_pct="4.5")
              for s in seq.quotes.SYMBOLS if s != seq.TARGET]
    actual = dict(reports=refs, as_of="2026-09-30", top10=stocks, covered_pct="46", basis="DISCLOSED_ONLY",
                  full_portfolio=False, target="159995", target_fund_pct="90")
    roster = dict(as_of=actual["as_of"], reports=refs, symbols=list(seq.quotes.SYMBOLS))
    watch = [dict(security=r["code"], direct_pct=0.1, etf_pct=5, combined_pct=4.6) for r in stocks]
    reports = {k: dict(id=v["version"], endDate=actual["as_of"], publishedDate=v["published_on"])
               for k, v in refs.items()}
    portfolio = dict(target_fund_pct=90, reports=reports, watch=watch, basis="DISCLOSED_ONLY", weight_missing=[],
                     fund_code=seq.CODE, target="159995", share="C", as_of=actual["as_of"], coverage_pct=46,
                     roster_version=seq.digest(roster))
    profile = dict(target_funds=["159995"], market_portfolio=portfolio, market_cutoff=CUTOFF.isoformat())
    files = {"fund-profiles.json": {seq.CODE: profile}}
    monkeypatch.setattr(seq.quotes.documents, "active_book", lambda at: None)
    monkeypatch.setattr(seq.quotes, "_disclosed", lambda cutoff: (actual, {}))
    monkeypatch.setattr(seq, "read", lambda path: files[path.name])
    return files, roster


@pytest.mark.parametrize("change", ["cutoff", "weights", "report", "class", "roster"])
def test_new_batch_must_match_frozen_portfolio(tmp_path, frozen, change):
    files, _ = frozen
    profile = files["fund-profiles.json"][seq.CODE]
    p = profile["market_portfolio"]
    assert seq._holdings(tmp_path, CUTOFF, AS_OF)["target"] == "159995"
    if change == "cutoff":
        profile["market_cutoff"] = (CUTOFF - timedelta(days=1)).isoformat()
    elif change == "weights":
        p["watch"][0]["direct_pct"] = 2
    elif change == "report":
        p["reports"]["159995"]["id"] = "different"
    elif change == "class":
        p["share"] = "A"
    else:
        p["roster_version"] = "different"
    with pytest.raises(ValueError):
        seq._holdings(tmp_path, CUTOFF, AS_OF)


def _revised(frozen, monkeypatch):
    files, roster = frozen
    changed = "688777.SH"
    holdings = seq.quotes.disclosed_book(CUTOFF)
    holdings["top10"][0]["code"] = changed
    roster["symbols"][1] = changed
    portfolio = files["fund-profiles.json"][seq.CODE]["market_portfolio"]
    portfolio["watch"][0]["security"] = changed
    roster["reports"][seq.CODE]["version"] = portfolio["reports"][seq.CODE]["id"] = seq.digest("amended")
    portfolio["roster_version"] = seq.digest(roster)

    def active(at):
        assert at == CUTOFF  # 不能拿复查时刻、旧行情日或当前机器日期重选名单。
        return holdings

    monkeypatch.setattr(seq.quotes.documents, "active_book", active)
    return holdings


@pytest.mark.parametrize("revised", [False, True])
def test_registered_raw_needs_same_batch_unchanged_receipt(tmp_path, monkeypatch, frozen, revised):
    files, roster = frozen
    symbol = _revised(frozen, monkeypatch)["top10"][0]["code"] if revised else seq.TARGET
    monkeypatch.setattr(seq, "DEFAULT_DIRECTORY", tmp_path)
    identity = dict(owner_hash="owner", job_id="batch")
    query = seq.quotes._query(symbol, DAYS[-1], roster["symbols"])
    binding = seq.quotes._binding(query, {"version": "test"}, "owner", roster)
    first_at = "2026-12-18T17:30:01+08:00"
    rechecked = (CUTOFF + timedelta(minutes=1)).isoformat()
    data = dict(fields=query["fields"], items=[[symbol, "20261218", 1.01, 1, 1, 10]], has_more=False)
    raw = json.dumps(dict(code=0, data=data)).encode()
    checksum = sha256(raw).hexdigest()
    item = dict(query, sha256=checksum, received_at=first_at, expires_at="2027-01-01T00:00:00+08:00",
                file=f"raw/{checksum}.json")
    files[seq.digest(binding) + ".json"] = dict(binding=binding, receipt="first", started_at=first_at,
                                                 checked_at=first_at)
    docs = {"first": item, "fresh": dict(item, received_at=rechecked)}
    monkeypatch.setattr(seq, "receipt", docs.__getitem__)
    monkeypatch.setattr(seq, "path_for", lambda key: tmp_path / (key + ".json"))
    (tmp_path / (checksum + ".json")).write_bytes(raw)
    monkeypatch.setattr(seq, "now", lambda: AS_OF)
    monkeypatch.setattr(seq.quotes, "_current", lambda api: dict(version="test", retention=10, valid_from=first_at))
    scope = dict(owner_hash="owner", batch_id="batch", fund_code=seq.CODE, cutoff=seq.stamp(CUTOFF))
    proof = dict(binding=scope, raw_sha256=checksum, status="UNCHANGED", purpose="PREDICTION", version="fact",
                 source_version_id="source", published_version=checksum, available_at=first_at, received_at=first_at,
                 observed_at=rechecked, checked_at=rechecked, original_receipt="first", observation="fresh",
                 grant="test", observed_sha256=checksum)
    row = dict(evidence_sha256=checksum, fund_code=seq.CODE, required_date=DAYS[-1], status="REUSED_VERIFIED",
               field="CLOSE:" + symbol, attempted_at=rechecked, information_cutoff=CUTOFF.isoformat(),
               evidence_index_ref=dict(fact_version_id="fact", source_version_id="source"))
    files["source-rechecks.json"] = dict(job_id="batch", base_nav_date=DAYS[-1], items=[row])

    def daily(end):
        return seq._series(tmp_path, identity, DAYS, CUTOFF, end, {})["daily"]

    assert not daily(AS_OF)
    path = tmp_path / "chip-checks" / (seq.digest(proof) + ".json")
    path.parent.mkdir()
    path.touch()
    files[path.name] = proof
    ref = dict(binding=scope, version="fact", grant="test", original_receipt="first")
    files[seq.digest(ref) + ".json"] = {"check": path.stem}
    assert not daily(CUTOFF)
    only = daily(AS_OF)
    assert list(only) == [DAYS[-1]]
    if revised:
        assert only[DAYS[-1]]["breadth"]["matched"] == 1 and only[DAYS[-1]]["turnover_thousand_cny"] == 10
        assert symbol not in only[DAYS[-1]]["breadth"]["missing"] and "combined_pp" not in only[DAYS[-1]]
    else:
        assert only[DAYS[-1]]["etf"]["close"] == 1.01
        assert only[DAYS[-1]]["turnover_thousand_cny"] is None
    scope["batch_id"] = "other"
    assert not daily(AS_OF)
    scope["batch_id"] = "batch"
    (tmp_path / (checksum + ".json")).write_bytes(b"changed")
    assert not daily(AS_OF)


def test_zero_weight_on_one_side_requires_two_complete_reports(tmp_path, monkeypatch, frozen):
    files, _ = frozen
    holdings = _revised(frozen, monkeypatch)
    profile = files["fund-profiles.json"][seq.CODE]["market_portfolio"]
    holdings["top10"][0].update(direct_pct="0", combined_pct="4.5")
    profile["watch"][0].update(direct_pct=0, combined_pct=4.5)
    holdings["covered_pct"] = profile["coverage_pct"] = "45.9"
    files["source-rechecks.json"] = dict(job_id="batch", base_nav_date=DAYS[-1], items=[])

    def series():
        return seq._series(tmp_path, dict(owner_hash="owner", job_id="batch"), DAYS, CUTOFF, AS_OF, {})

    for value in (None, False, 1):
        holdings["both_layers_complete"] = value
        with pytest.raises(ValueError):
            series()
    holdings["both_layers_complete"] = True
    assert series()["coverage_pct"] == "45.9"
    holdings["top10"][0]["via_etf_pct"] = "4.6"
    with pytest.raises(ValueError):
        series()


def test_local_missing_first_receipt_does_not_fall_back_to_previous_disclosure(tmp_path, monkeypatch, frozen):
    _, roster = frozen
    symbol = _revised(frozen, monkeypatch)["top10"][0]["code"]
    observed = []

    def first(proofs, binding, grant, now, cutoff):
        observed.append(binding)
        raise ValueError("EMPTY")

    monkeypatch.setattr(seq.quotes, "_first", first)
    monkeypatch.setattr(seq.quotes, "_current", lambda api: {"version": "test"})
    monkeypatch.setattr(seq, "DEFAULT_DIRECTORY", tmp_path)
    identity = dict(owner_hash="owner", job_id="batch")
    rows = {s: dict(fund_code=seq.CODE, field="CLOSE:" + s, status="REUSED_VERIFIED", required_date=DAYS[-1],
                    attempted_at=AS_OF.isoformat(), information_cutoff=CUTOFF.isoformat(),
                    observations={"local_check": dict(grant="test", remote_recheck=False)})
            for s in (symbol, seq.quotes.SYMBOLS[1])}
    local = dict(identity=identity, day=DAYS[-1], rows=rows, summary={})
    result = seq._series(tmp_path, identity, DAYS, CUTOFF, AS_OF, {}, local=local)
    assert not result["daily"] and len(observed) == 1
    assert observed[0]["disclosure"] == seq.digest(roster) and observed[0]["query"]["params"]["ts_code"] == symbol


def test_observations_reject_old_roster_and_accept_current_only_as_samples(tmp_path, monkeypatch, frozen):
    files, roster = frozen
    _revised(frozen, monkeypatch)
    stocks = roster["symbols"][1:]
    common = dict(status="SAMPLE", observed_at=AS_OF.isoformat(), response_sha256="a" * 64, api="moneyflow")
    sample = dict(timing="SESSION_REVIEW", trade_date=DAYS[-1])
    valuation = dict(common, url="https://" + seq.SAMPLES["valuation"],
                     rows=[dict(sample, symbol=s[:6], CHANGE_RATE=1) for s in stocks])
    flow = dict(common, url="https://" + seq.SAMPLES["moneyflow"],
                rows=[dict(sample, security=s, net_mf_amount_10k_cny=1) for s in stocks])
    watch = [dict(symbol=s[:6]) for s in stocks]
    files["discovery.json"] = dict(fund_code=seq.CODE, cutoff=CUTOFF.isoformat(), identity={}, evidence_eligible=False,
                                   observed_at=AS_OF.isoformat(), details=dict(portfolio=dict(watch=watch),
                                   samples=dict(valuation=valuation, moneyflow=flow)))
    sources = {}
    observed = seq._observations(tmp_path, {}, DAYS, CUTOFF, AS_OF, sources)
    assert observed["watch"][-1]["up"] == 10 and observed["watch_classified_net_10k_cny"] == 10
    assert all(not entry["evidence_eligible"] for entry in sources.values())
    watch[0]["symbol"] = seq.quotes.SYMBOLS[1][:6]
    flow["rows"][0]["security"] = seq.quotes.SYMBOLS[1]
    assert seq._observations(tmp_path, {}, DAYS, CUTOFF, AS_OF, {}) == {}


def test_exchange_units_created_time_and_late_file(tmp_path, monkeypatch):
    folder = tmp_path / "observations"
    folder.mkdir()
    path = folder / "shares.raw"
    shares = {s: {DAYS[-2]: 30, DAYS[-1]: 10} for s in ["159995", "159801", "159813"]}
    rows = [["日期", "基金代码", "基金简称", "基金规模(份)"]]
    rows += [[day, code + " ", "样本", n] for code, series in shares.items() for day, n in series.items()]
    sheet = "".join("<row>" + "".join(f"<c><v>{v}</v></c>" for v in r) + "</row>" for r in rows)
    created = (CUTOFF - timedelta(minutes=5)).isoformat()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as book:
        book.writestr("docProps/core.xml", f"<props><created>{created}</created></props>")
        book.writestr("xl/worksheets/sheet1.xml", f"<worksheet>{sheet}</worksheet>")
    raw = buffer.getvalue()
    path.write_bytes(raw)
    ref = dict(path=str(path), observed_at=AS_OF.isoformat(), size=len(raw), status=200, sha256=sha256(raw).hexdigest(),
               url="https://www.szse.cn/api/report/ShowReport?CATALOGID=scsj_fund_jjgm")
    packet = dict(checked=AS_OF.isoformat(), trade_date=DAYS[-1], share_report_created=created, source=ref,
                  shares=shares, change=dict.fromkeys(shares, -20))
    monkeypatch.setattr(seq, "read", lambda p: packet if p.name == "price-and-flow.json" else {"szse": ref})
    result = seq._shares(tmp_path, DAYS, CUTOFF, AS_OF, {})
    assert result["daily_delta_shares"]["159995"][DAYS[-1]] == -20 and not result["same_index_confirmed"]
    with pytest.raises(ValueError):
        seq._shares(tmp_path, DAYS, CUTOFF, AS_OF - timedelta(seconds=1), {})
    packet["change"]["159995"] = -200000
    with pytest.raises(ValueError):
        seq._shares(tmp_path, DAYS, CUTOFF, AS_OF, {})
