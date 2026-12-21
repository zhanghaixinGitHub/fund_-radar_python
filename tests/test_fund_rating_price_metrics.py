"""只读价格指标使用真实的月末历，行情与授权异常用隔离样本复现。"""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_rating_price_metrics as m
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import stamp

AT = datetime.fromisoformat("2026-12-19T10:00:00+08:00")
DAYS = m.history._calendar()
OWNER = digest("local")
OTHER = "000685.SH"


def test_month_end_and_interval_math_recovers_peak_after_a_prior_low():
    ends = m._month_ends(DAYS)
    assert len(ends) == 37 and ends[-13] == "2025-11-28"
    assert len(DAYS[DAYS.index(ends[-13]):]) == 243
    dates = DAYS[:6]
    levels = dict(zip(dates, map(Decimal, ["100", "80", "300", "300", "150", "800"]), strict=True))
    row = m._window(levels, dates, 3)
    assert row["sessions"] == 6 and row["observations"] == 5
    assert row["return_pct"] == "700.00000000" and row["annualized_return_pct"] == "100.00000000"
    assert row["max_drawdown_pct"] == "50.00000000"
    assert (row["peak_date"], row["trough_date"]) == (dates[2], dates[4])
    assert m._window(levels, dates, 1)["annualized_return_pct"] == "700.00000000"


def test_flat_prices_and_annualized_daily_sample_standard_deviation():
    dates = DAYS[:3]
    flat = m._window(dict.fromkeys(dates, Decimal(1)), dates, 1)
    assert flat["peak_date"] is flat["trough_date"] is None
    assert flat["max_drawdown_pct"] == flat["annualized_volatility_pct"] == "0.00000000"
    values = dict(zip(dates, map(Decimal, [100, 110, 99]), strict=True))
    row = m._window(values, dates, 1)
    assert row["return_pct"] == "-1.00000000" and row["max_drawdown_pct"] == "10.00000000"
    assert Decimal(row["annualized_volatility_pct"]) == Decimal("223.60679775")


def _raw(symbol=OTHER, days=DAYS[:3]):
    return dict(code=0, data=dict(fields=["ts_code", "trade_date", "close"], has_more=False,
                                  items=[[symbol, d.replace("-", ""), 100 + i] for i, d in enumerate(days)][::-1]))


@pytest.mark.parametrize("problem", ["wrong_date", "symbol", "duplicate", "missing", "more", "order",
                                     "string", "negative", "boolean", "nan", "not_list", "nonfinite"])
def test_damaged_or_misbound_price_rows_never_yield_metrics(problem):
    doc = _raw()
    data = doc["data"]
    rows = data["items"]
    if problem == "wrong_date":
        rows[0][1] = "20251101"
    elif problem == "symbol":
        rows[1][0] = "980017.SZ"
    elif problem == "duplicate":
        rows[0][1] = rows[1][1]
    elif problem == "missing":
        rows.pop()
    elif problem == "more":
        data["has_more"] = True
    elif problem == "order":
        data["fields"].reverse()
    elif problem == "not_list":
        rows[0] = {}
    else:
        rows[1][2] = {"string": "10", "negative": -1, "boolean": True, "nan": float("nan"),
                      "nonfinite": float("inf")}[problem]
    with pytest.raises(ValueError):
        m._levels(json.dumps(doc).encode(), OTHER, DAYS[:3])


@pytest.fixture
def context(monkeypatch):
    grant = dict(version=digest("licensed"), valid_from=stamp(AT - timedelta(days=2)), retention=365, rate=200)
    ctx = dict(owner_hash=OWNER, fund_code="008888", share="C", as_of="2026-11-30", purpose="RATING",
               source=m.TS, basis=m.BASIS, catalog=digest("catalog"), frozen=digest("month"), grant=grant)
    monkeypatch.setattr(m, "now", lambda: AT)
    monkeypatch.setattr(m, "_session", lambda: nullcontext(None))
    monkeypatch.setattr(m, "_owner", lambda: OWNER)
    monkeypatch.setattr(m.peers, "_context", lambda session, owner, at: ctx)
    monkeypatch.setattr(m.peers, "_grant", lambda session, at: grant)
    return ctx


@pytest.fixture
def current(context, monkeypatch):
    def get(symbol):
        if symbol == "990001.CSI":
            raise m.Unavailable("EMPTY")
        values = m._levels(json.dumps(_raw(symbol, DAYS)).encode(), symbol, DAYS)
        return values, {"prices": {"original": digest(symbol)}}

    monkeypatch.setattr(m, "_primary", lambda *args: get(m.PRIMARY))
    monkeypatch.setattr(m, "_peer", lambda proofs, ctx, symbol, at, days: get(symbol))
    return context


def test_five_price_series_never_become_scores_or_combined_benchmarks(current):
    report = m.review(AT)
    assert report["price_series"] == 5 and report["missing"] == {"990001.CSI": "EMPTY"}
    assert "one_year" not in report["rows"]["990001.CSI"]
    assert report["production_writes"] == report["network_requests"] == 0
    row = report["rows"][m.PRIMARY]
    assert row["three_year"]["start"] == DAYS[0] and row["one_year"]["start"] == "2025-11-28"
    assert row["month_ends"] == 37 and row["three_year"]["observations"] == 725
    summary = m.brief(report)
    assert not report["published"] and "rows" not in summary
    for obs in (report, summary):
        assert obs["basis"] == "PRICE_COMPONENT_ONLY" and obs["as_of"] == "2026-11-30"
        assert not obs["score_eligible"] and not obs["composite_verified"] and not obs["fund_total_return_verified"]
    assert m.brief(dict(report, checked_at="later"))["version"] == summary["version"]
    row["evidence"]["prices"]["original"] = digest("other")
    assert m.brief(report)["version"] != summary["version"]


@pytest.mark.parametrize("at", [AT.replace(tzinfo=None), AT + timedelta(seconds=1), m.SINCE - timedelta(seconds=1),
                                m.history.NEXT_MONTH])
def test_cutoff_precedes_replay_and_new_month_is_not_carried_over(context, at):
    with pytest.raises(m.Unavailable, match="LATE"):
        m.review(at)


@pytest.mark.parametrize("problem", ["account", "grant", "cross_month", "catalog", "share", "source"])
def test_revoked_or_wrong_context_refuses_result(current, monkeypatch, problem):
    if problem == "account":
        ids = iter([OWNER, digest("other")])
        monkeypatch.setattr(m, "_owner", lambda: next(ids))
    elif problem == "grant":
        monkeypatch.setattr(m.peers, "_grant", lambda *args: dict(current["grant"], version="changed"))
    elif problem == "cross_month":
        clock = iter([AT, m.history.NEXT_MONTH])
        monkeypatch.setattr(m, "now", lambda: next(clock))
    elif problem == "catalog":
        def denied(*args):
            raise m.SourceIssue("NO_PERMISSION")
        monkeypatch.setattr(m.peers, "_context", denied)
    else:
        current[problem] = "OTHER"
    with pytest.raises(m.Unavailable, match="DENIED|LATE|NO_PERMISSION"):
        m.review(AT)


def test_primary_must_read_current_proof_and_refuses_version_or_value_conflict(context, monkeypatch):
    raw = json.dumps(_raw(m.PRIMARY)).encode()
    key = sha256(raw).hexdigest()
    old = m.main.INDEX
    ref = dict(source_code=m.TS, method="POST", url=m.main.URL, http_status=200,
               api_name=m.main.QUERY["api"], params=m.main.QUERY["params"],
               params_without_credentials=m.main.QUERY["params"])
    monkeypatch.setattr(m.history, "_inputs", lambda at: {"r5_inputs": {"performance": {"index_ref": old}}})
    monkeypatch.setattr(m.history, "_archive", lambda *args: SimpleNamespace(original=lambda k: ref, raw={old: raw}))
    proof = dict(status="CONFLICT", original=key, original_bytes=len(raw))
    monkeypatch.setattr(m.main, "_proof", lambda *args: proof)
    with pytest.raises(m.Unavailable, match="CONFLICT"):
        m._primary(context, AT, DAYS[:3])
    proof["status"] = "CHECKED"
    monkeypatch.setattr(m, "original_bytes", lambda *a, **kw: raw + b" ")
    with pytest.raises(m.Unavailable, match="VERSION_CHANGED"):
        m._primary(context, AT, DAYS[:3])
    monkeypatch.setattr(m, "original_bytes", lambda *a, **kw: raw)
    values, evidence = m._primary(context, AT, DAYS[:3])
    assert values[DAYS[0]] == 100 and evidence["prices"]["original"] == key


def test_peer_identity_link_and_expiry_apply_to_the_exact_version(context, monkeypatch):
    raw = json.dumps(_raw()).encode()
    digest_id = digest("identity")
    info = dict(proof=digest_id, received_at=(AT - timedelta(hours=2)).isoformat())
    monkeypatch.setattr(m.peers, "_read", lambda *args: info)
    binding = m.peers._binding(context, OTHER, m.peers.DAILY, digest_id)
    received = AT - timedelta(hours=1)
    key = sha256(raw).hexdigest()
    item = dict(**binding["query"], sha256=key, file=f"raw/{key}.json", received_at=received.isoformat(),
                expires_at=AT.isoformat())
    packet = dict(binding=binding, item=item, started_at=received.isoformat(), checked_at=AT.isoformat())
    monkeypatch.setattr(m.peers, "location_exists", lambda path: True)
    monkeypatch.setattr(m.peers, "read", lambda path: packet)
    monkeypatch.setattr(m.peers, "now", lambda: AT)
    monkeypatch.setattr(m.peers, "receipt", lambda key: item)
    monkeypatch.setattr(m.peers, "original_bytes", lambda *args, **kwargs: raw)
    proofs = m.Proofs(m.DEFAULT_DIRECTORY)
    with pytest.raises(m.Unavailable, match="EXPIRED"):
        m._peer(proofs, context, OTHER, AT, DAYS[:3])
    item["expires_at"] = (AT + timedelta(days=1)).isoformat()
    values, _ = m._peer(proofs, context, OTHER, AT, DAYS[:3])
    assert values[DAYS[1]] == 101
    info["proof"] = digest("wrong_identity")
    with pytest.raises(m.Unavailable, match="VERSION_CHANGED"):
        m._peer(proofs, context, OTHER, AT, DAYS[:3])
