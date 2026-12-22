"""仅验证新演练的边界，测试输出不进入演练目录。"""

import json
from datetime import datetime, timedelta

import pytest
from app.commands import fund_008888_sandbox as cli
from app.commands.fund_prediction_v2_sources import _reference_dates
from app.services import fund_008888_sandbox_identity as identity
from app.services import fund_008888_sandbox_run as flow
from app.services import fund_008888_sandbox_sources as sources
from app.services.direction_1d_protocol import digest

DAY = "2026-12-21"
START = datetime.fromisoformat(DAY + "T17:30:00+08:00")
OPEN = dict(started_at=START.isoformat(), window=dict(deadline_at="2026-12-22T00:00:00+08:00"))


@pytest.mark.parametrize("name", ["", "ab", "OLD", "../else", "a/b", "a\\b", "a" * 13, "008888", "test."])
def test_name_is_not_a_directory(name):
    with pytest.raises(ValueError):
        identity.folder(DAY, name)


@pytest.mark.parametrize("action", [["run", "--day", DAY], ["resume"], ["verify", "--trial", "abc"],
                                    ["run", "--fund-code", "002112"], ["run", "--formal"]])
def test_no_backdating_or_scheduler(action):
    with pytest.raises(SystemExit):
        cli.main(action)


@pytest.mark.parametrize(("age", "supplement", "blocked"),
                         [(-1, True, True), (0, True, False), (1799, True, False), (1800, True, True),
                          (1800, False, False), (7199, False, False), (7200, False, True)])
def test_no_budget_extension(monkeypatch, age, supplement, blocked):
    monkeypatch.setattr(flow, "now", lambda: START + timedelta(seconds=age))
    if blocked:
        with pytest.raises(ValueError):
            flow.guard(OPEN, supplement=supplement)
    else:
        flow.guard(OPEN, supplement=supplement)


def test_window_closes_first():
    late = dict(OPEN, started_at="2026-12-21T23:52:10+08:00")
    assert flow.deadline(late) == flow.deadline(late, supplement=True) == datetime.fromisoformat(
        OPEN["window"]["deadline_at"])


@pytest.mark.parametrize(("code", "horizon", "status", "end", "convert"), [
    ("008888", "T20_V1", "ESTIMATED", "2027-01-19", True),
    ("008888", "T5_V1", "ESTIMATED", "2027-01-04", True),
    ("008888", "T20_V1", "RESOLVED", "2027-01-19", False),
    ("008888", "T20_V1", "ESTIMATED", "2026-12-31", False),
    ("002112", "T20_V1", "ESTIMATED", "2027-01-19", False),
    ("008888", "M6_V1", "ESTIMATED", "2027-06-22", False),
])
def test_reference_is_never_an_official_date(code, horizon, status, end, convert):
    dates = dict(horizonId=horizon, startDate="2026-12-22", endDate=end, endDateStatus=status)
    result = _reference_dates(code, dates)
    assert dates["endDate"] == end
    assert result == (dict(dates, endDate=None, estimatedEndDate=end, endDateStatus="UNVERIFIED")
                      if convert else dates)


def test_project_profile_is_the_basis_not_an_old_daily_receipt(monkeypatch):
    monkeypatch.setattr(sources.indices, "reference", lambda *_: pytest.fail("旧日批"))
    for symbol in sources.daily.INDICES:
        relation = sources._index_basis(symbol)
        assert relation["subject"] == "fund:008888" and relation["related"] == "index:" + symbol
    with pytest.raises(ValueError):
        sources._index_basis("000171.SH")
    monkeypatch.setattr(sources, "profiles", lambda: {"008888": {"typo": True}})
    with pytest.raises(ValueError):
        sources._index_basis("000300.SH")


def test_verify_never_calls_a_model_and_failures_cannot_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.review, "prompt", lambda *_: "question")
    monkeypatch.setattr(flow.model, "run_model", lambda *_: pytest.fail("重复调用"))
    with pytest.raises(ValueError, match="MODEL_MISSING"):
        flow._model_answer(tmp_path, OPEN, {}, create=False)
    monkeypatch.setattr(flow, "now", lambda: START)
    (tmp_path / "model-start.json").touch()
    with pytest.raises(ValueError, match="MODEL_STARTED"):
        flow._model_answer(tmp_path, OPEN, {}, create=True)
    (tmp_path / "model-failure.json").touch()
    with pytest.raises(ValueError, match="MODEL_STOP"):
        flow._model_answer(tmp_path, OPEN, {}, create=True)


def test_readback_rejects_other_model_input_and_overrun(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.review, "prompt", lambda *_: "question")
    monkeypatch.setattr(flow, "now", lambda: START)
    (tmp_path / "model-response.json").touch()
    marker = dict(trial=tmp_path.name, request=digest("question" + flow.ADVICE_RULE), started_at=START.isoformat())
    result = dict(provider="codex_exec", requested_model=flow.model.MODEL, reasoning_effort=flow.model.EFFORT,
                  request_digest=marker["request"], model_hash=digest({}), started_at=START.isoformat(),
                  ended_at=START.isoformat(), usage=flow.model._meter(dict(input_tokens=22, cached_input_tokens=4,
                                                                          output_tokens=10)))
    monkeypatch.setattr(flow, "_load", lambda _, name: marker if name == "model-start.json" else result)
    assert flow._model_answer(tmp_path, OPEN, {}, create=False) == result
    with pytest.raises(ValueError, match="MODEL_BINDING"):
        flow._model_answer(tmp_path, OPEN, {"changed": True}, create=False)
    result["usage"] = flow.model._meter(dict(input_tokens=flow.LIMIT - 1, cached_input_tokens=4, output_tokens=1))
    with pytest.raises(ValueError, match="TOKEN_STOP"):
        flow._model_answer(tmp_path, OPEN, {}, create=False)


def test_cli_block_is_not_success(monkeypatch, capsys):
    monkeypatch.setattr(cli, "finish", lambda path, *, create: {"passed": create})
    assert cli.main(["verify", "--trial", "unit", "--day", DAY]) == 2
    assert '"passed": false' in capsys.readouterr().out
    assert flow.safe_error(ValueError("secret: password")) == "ValueError"


def test_reconnect_still_requires_one_complete_metered_answer():
    notice = dict(type="error", message="Reconnecting... 1/5")
    reply = dict(type="item.completed", item=dict(type="agent_message", text='{"read_back":true}'))
    done = dict(type="turn.completed", usage=dict(input_tokens=100, cached_input_tokens=90, output_tokens=9))

    def stream(*events):
        return b"\n".join(json.dumps(r).encode() for r in events)

    answer, usage = flow.model._events(stream(notice, reply, done))
    assert answer["read_back"] and usage["total_tokens"] == 109
    for sequence in ((notice,), (notice, reply), (notice, done), (notice, reply, done, done),
                     (notice, reply, done, notice), (dict(type="error", message="failure"), reply, done),
                     (notice, dict(type="turn.failed"), reply, done)):
        with pytest.raises(ValueError):
            flow.model._events(stream(*sequence))


def test_mismatched_request_stops_before_sending(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.review, "prompt", lambda *_: "question")
    monkeypatch.setattr(flow, "_load", lambda *_: {"request_hash": digest("question")})
    monkeypatch.setattr(flow.model, "run_model", lambda *_: pytest.fail("不应调用模型"))
    with pytest.raises(ValueError, match="REQUEST_CHANGED"):
        flow._model_answer(tmp_path, dict(OPEN, prompt_version=2), {}, create=True)
    assert not (tmp_path / "model-start.json").exists()


def test_compact_review_contract_keeps_every_field_and_constraint():
    review = flow.review
    periods = {h: dict(allowed_drivers=["EVENT"], checks={f"c{i}": "核原件" for i in range(10)})
               for h in review.PERIODS}
    context = dict(periods=periods, gaps={"gap1": "待复查", "gap2": "待披露"}, batch="b")
    full = review.schema(context)
    short = review.schema(context, compact=True)

    def expand(value):
        if not isinstance(value, dict):
            return value
        if "$ref" in value:
            assert list(value) == ["$ref"] and value["$ref"].startswith("#/$defs/")
            return expand(short["$defs"][value["$ref"].split("/")[-1]])
        return {k: expand(v) for k, v in value.items() if k != "$defs"}

    assert expand(short) == full
    assert len(json.dumps(short)) < len(json.dumps(full)) * 0.5


def test_brief_only_combines_identical_questions_and_retains_missing_values():
    periods = {"T1": dict(checks=dict(a="共同问题", b="本期限定")),
               "T5_V1": dict(checks=dict(a="共同问题", b="五日期限"))}
    rows = [dict(code="A", pct=None), dict(code="B", pct="0")]
    breadth = dict(observed=0, total=2, missing=["A", "B"])
    original = dict(periods=periods, measures=dict(breadth=breadth, top_ten=dict(rows=rows)))
    before = digest(original)
    result = flow.review._brief(original)
    for h, period in result["periods"].items():
        assert {k: result["check_questions"][i] for k, i in period["checks"].items()} == periods[h]["checks"]
    assert len(result["check_questions"]) == 3
    top = result["measures"]["top_ten"]
    assert [dict(zip(top["columns"], row, strict=True)) for row in top["rows"]] == rows
    assert result["measures"]["breadth"]["missing_count"] == 2 and digest(original) == before
    breadth.update(observed=1, missing=["B"])
    assert flow.review._brief(original)["measures"]["breadth"]["missing"] == ["B"]


def test_changed_position_stops_before_asking_model(monkeypatch, tmp_path):
    from app.services.fund_ready_account import AccountReaders

    monkeypatch.setattr(flow, "scope_of", lambda _: None)
    monkeypatch.setattr(AccountReaders, "positions", lambda *_: dict(positive=True, business_version="changed"))
    state = dict(scheduled_market_refresh=dict(maintenance=dict(position="original")))
    with pytest.raises(ValueError, match="HOLDING_CHANGED"):
        flow._current_position(tmp_path, state)


def test_wrong_review_contract_stops_before_model(monkeypatch, tmp_path):
    monkeypatch.setattr(flow.review, "prompt", lambda *_: "question")
    monkeypatch.setattr(flow.review, "schema", lambda *_, **kwargs: {"type": "object"})
    monkeypatch.setattr(flow, "_load", lambda *_: dict(request_hash=digest("question" + flow.ADVICE_RULE),
                                                      schema_hash=digest({})))
    with pytest.raises(ValueError, match="SCHEMA_CHANGED"):
        flow._model_answer(tmp_path, dict(OPEN, prompt_version=3), {}, create=True)
    assert not (tmp_path / "model-start.json").exists()


@pytest.mark.parametrize("valid", [True, False])
def test_cli_requires_final_stop_for_pass(monkeypatch, capsys, valid):
    from app.services import fund_008888_sandbox_stop as stop

    monkeypatch.setattr(cli, "finish", lambda *_args, **_kwargs: dict(passed=True, read_back=True, blockers=[]))
    monkeypatch.setattr(stop, "verify_stop", lambda _: dict(accepted=True, read_back=valid, finish="FINISH",
                                                           stop="ACCEPTED"))
    assert cli.main(["verify", "--trial", "unit", "--day", DAY]) == (0 if valid else 2)
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] is valid
    assert result["blockers"] == ([] if valid else ["FRESH_STOP_UNCONFIRMED"])


def test_blocked_report_keeps_only_reason_and_reached_steps(tmp_path, monkeypatch):
    recorded = {}
    monkeypatch.setattr(flow, "_record", lambda path, content: recorded.update({path.name: content}))
    (tmp_path / "start.json").touch()
    (tmp_path / "prepared.json").touch()
    flow._problem(tmp_path, OPEN, ValueError("private input"))
    record, = recorded.values()
    assert not record["formal"] and not record["passed"]
    assert record["recorded"] == ["start", "prepared"]
    assert "private input" not in str(record)


def test_new_comparison_is_bound_to_the_ledger_and_period(tmp_path, monkeypatch):
    from app.services import fund_008888_sandbox_aging as aging
    from app.services import fund_008888_sandbox_orders as orders

    for service in (orders, aging):
        monkeypatch.setattr(service, "verify", lambda *_: {"verified": False, "prediction_eligible": False})
    quarter = dict(margin_pct=["42", "40", "2"], cash_less_purchases_cny=["-300", "-400"])
    issuer = dict(name="本期公司", weight_pct="2.50", quarter_profit_change_cny="40", quarter=quarter,
                  quarter_sales_cash_change_cny="-100", receivables={"qoq_pct": "0"})
    statements = dict(companies={"999999.SH": issuer}, summary={"period": "2026-09-30"})
    statements["version"] = digest([statements["companies"], statements["summary"]])
    content = dict(job_id="a", items=[dict(field="analysis_operations",
                   observations=dict(local_checks=dict(statements=statements)))])
    monkeypatch.setattr(flow.review, "read", lambda *_: content)
    local = dict(companies={}, valuation={}, market={}, fundamentals={"period": "2026-09-30"})
    source = dict(state={"supplement_run_id": "a"}, local=local)
    context = dict(companies={"rows": [["本期公司", 2.5]]}, evidence={"fin999999": {}})
    checked = flow.review.comparisons(tmp_path, source, context)
    assert checked["rows"][0][3:] == ["40", "-100", "2", "-300", "0", None, None]
    assert checked["receivables_aging"]["prediction_eligible"] is False
    content["job_id"] = "b"
    with pytest.raises(ValueError, match="COMPARISON_BATCH"):
        flow.review.comparisons(tmp_path, source, context)
    content["job_id"] = "a"
    issuer["quarter_sales_cash_change_cny"] = "100"
    with pytest.raises(ValueError, match="COMPARISON_VERSION"):
        flow.review.comparisons(tmp_path, source, context)


def test_incomplete_readback_keeps_missing_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, "folder", lambda *_: tmp_path)
    receipt = dict(OPEN, day=DAY, trial="unit", formal=False, fund_code="008888")
    monkeypatch.setattr(flow, "_load", lambda *_: receipt)
    assert not flow.finish(tmp_path, create=False)["passed"]
    assert not list(tmp_path.iterdir())
    (tmp_path / "prepared.json").touch()
    result = flow.finish(tmp_path, create=False)
    assert result["stopped_at"] == "四期资料冻结" and result["blockers"] == ["FRESH_NO_FINAL_RECEIPT"]


@pytest.mark.parametrize("change", ["valid", "missing", "conflict", "wrong_cutoff", "changed_watch"])
def test_breadth_before_and_after_disclosures(tmp_path, monkeypatch, change):
    from app.services import fund_008888_daily_scope as disclosure

    names = [str(i) for i in range(10)]
    previous = {str(i) for i in range(10, 75)}
    portfolio = dict(as_of="2026-09-30", watch=[{"security": n} for n in names])
    monkeypatch.setattr(flow.review, "read", lambda *_: {"008888": {"market_portfolio": portfolio}})
    monkeypatch.setattr(disclosure, "assess", lambda *_: (previous, change == "conflict"))
    prices = [dict(field="CLOSE:" + n, evidence_index_ref=True) for n in names]
    if change == "missing":
        prices.pop()
    rows = [dict(code=n) for n in names]
    if change == "changed_watch":
        rows[-1]["code"] = "11"
    market = dict(fund_code="008888", as_of=DAY, conflicts=[], dividend_verified=False)
    state = dict(window={}, scheduled_market_refresh=dict(forecast_prices=market))
    observed = dict(date="2026-12-18", matched=10, missing=[])
    prep = dict(state=state, market=market, local=dict(market=dict(top10=dict(breadth=observed))),
                sources=dict(rows=prices), cutoff="2026-12-20" if change == "wrong_cutoff" else DAY)
    legacy = dict(date="2026-12-18", sample_report_end="2026-06-30", missing=sorted(previous))
    context = dict(measures=dict(top_ten=dict(as_of="2026-09-30", rows=rows), breadth=legacy))
    if change != "valid":
        with pytest.raises(ValueError, match="CURRENT_DISCLOSURE"):
            flow.review.current_scope(tmp_path, prep, context, {})
        return
    result = flow.review.current_scope(tmp_path, prep, context, {})
    assert result["current_watch"]["missing"] == []
    assert result["historical_only"] == result["historical_without_current_quote"] == 65
    assert not result["actual_unit_nav"]["dividend_verified"]
    assert legacy["missing"] == sorted(previous)


@pytest.mark.parametrize("issue", ["ok", "missing", "split", "bad_nav", "changed_close", "repeated_date"])
def test_target_nav_is_not_an_exchange_price(issue):
    from app.services.fund_008888_sandbox_target import _rows

    days = ["2026-12-" + day for day in ("11", "14", "15", "16", "17", "18")]
    closes = ["0.877", "0.863", "0.877", "0.878", "0.876", "0.877"]
    values = ["0.8743", "0.8622", "0.8767", "0.8779", "0.8764", "0.8777"]
    prices = {d: dict(close=closes[i], pre_close=closes[i - 1]) for i, d in enumerate(days)}
    navs = {d: dict(unit_nav=values[i], adj_nav=values[i]) for i, d in enumerate(days)}
    if issue == "missing":
        del navs[days[3]]
    elif issue == "split":
        navs[days[3]]["adj_nav"] = "0.98"
    elif issue == "bad_nav":
        navs[days[2]] = {"unit_nav": "0", "adj_nav": "0"}
    elif issue == "changed_close":
        prices[days[-1]]["pre_close"] = "0.90"
    elif issue == "repeated_date":
        days[1] = days[0]
    if issue != "ok":
        with pytest.raises(ValueError):
            _rows(days, prices, navs)
        return
    result = _rows(days, prices, navs)
    assert result["changes"]["2"] == {"close_pct": "-0.113895", "nav_pct": "-0.022782"}
    assert result["changes"]["5"] == {"close_pct": "0.000000", "nav_pct": "0.388883"}
    assert result["rows"][-1][-1] == "-0.079754"


def test_five_day_review_matches_actual_rolling_view_and_keeps_missing_evidence(monkeypatch, tmp_path):
    from app.services import fund_008888_local as local
    from app.services import fund_008888_rolling as rolling

    days = [[f"2026-12-{d}", 4, 6, -0.2, None, None] for d in (15, 16, 17, 18, 21)]
    stocks = rolling.participation({"by_stock": {"123456.SZ": dict(change_pct=2.1, contribution_pp=0.125)}})
    window = dict(through="2026-12-21", daily=days, received_by="2026-12-21T18:00:00+08:00",
                  coverage_pct=61, top10_pp=None, etf_daily_pct=[1, None, 0, -1, -2])
    observed = dict(brief=window, participation=stocks, sources={"window": "proof"})
    monkeypatch.setattr(rolling, "daily_view", lambda *_: observed)
    monkeypatch.setattr(local, "analyze", lambda *_: {"rolling": observed})
    formal = local.daily(tmp_path, START, START, "rolling")["summary"]
    prepared = dict(local=dict(rolling=window, market=dict(trade_day=window["through"])))
    context = dict(cutoff="2026-12-22T00:30:00+08:00")
    view = flow.review.five_day(tmp_path, prepared, context)
    assert view["daily"] == [d[:4] for d in formal["daily"]] and len(view["daily"]) == 5
    assert view["participation"] == formal["participation"] == stocks
    assert stocks["rows"] == [["123456", 2.1, 0.125]] and view["top10_pp"] is None
    assert view["etf_daily_pct"][1] is None
    observed["brief"] = dict(window, daily=days[-3:])
    with pytest.raises(ValueError, match="FIVE_DAY_CHANGED"):
        flow.review.five_day(tmp_path, prepared, context)
    prepared["local"]["rolling"] = {"pending": "原件待核"}
    assert flow.review.five_day(tmp_path, prepared, context) == {"pending": "原件待核"}
