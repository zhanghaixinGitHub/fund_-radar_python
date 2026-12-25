"""发布方真实字段形态的离线样例。HTTP 使用本地模拟传输，不查库、不生成回执。"""

import json
from datetime import datetime
from hashlib import sha256
from urllib.parse import urlsplit

import httpx
import pytest
from app.integrations import fund_008888_public_quotes as public
from app.services import fund_008888_free_close as close
from app.services import fund_008888_freeze_market as freeze
from app.services import fund_daily_evidence as evidence
from app.services.direction_1d_protocol import canonical, digest

DAY, PRIOR = "2026-12-23", "2026-12-22"
HS, ZZ, CNI, ETF = "000300.SH", "000905.SH", "980017.SZ", "159995.SZ"


def _query(symbol):
    return public.query(symbol, DAY, PRIOR)


def _raw(doc):
    return json.dumps(doc, ensure_ascii=False).encode()


def _cs(symbol=ZZ):
    code, name, a, b, pct, change, amount = {
        HS: ("000300", "沪深300指数", 3956.55, 3929.45, -0.68, -27.1, 3660.23),
        ZZ: ("000905", "中证小盘500指数", 6485.18, 6376.7, -1.67, -108.47, 2065.69),
    }[symbol]
    return dict(code="200", success=True, data=[
        dict(tradeDate="20261222", indexCode=code, indexNameCnAll=name, close=a),
        dict(tradeDate="20261223", indexCode=code, indexNameCnAll=name, close=b, change=change, changePct=pct,
             tradingValue=amount),
    ])


def _cn():
    return dict(code=200, data=dict(indexCode="980017", indexName="国证芯片", item=[
        "timestamp", "current", "high", "open", "low", "close", "chg", "percent", "amount", "volume", "avg",
    ], data=[
        [1797868800000, 12271.7963, 12881.8113, 12733.1998, 12247.5304, 12271.7963, -523.3746, -0.0409040726,
         80470552728.21, 722552060, None],
        [1797955200000, 11921.3611, 12388.7709, 12251.2997, 11892.9808, 11921.3611, -350.4352, -0.0285561454,
         71434307974.13, 639677509, None],
    ]))


def _sz():
    return [dict(metadata=dict(catalogid="1815_fund_child", name="基金行情", tabkey="tab1", pagecount=0,
                               cols=dict(jyrq="交易日期", zqdm="证券代码", zqjc="证券简称", qss="前收", ss="今收",
                                         sdf="升跌(%)", cjje="成交金额<br>(万元)")), data=[
        dict(jyrq=DAY, zqdm="159995", zqjc="芯片ETF华夏", ss="0.8080", qss="0.8310", sdf="-2.77", cjje="49,400.20"),
        dict(jyrq=PRIOR, zqdm="159995", zqjc="芯片ETF华夏", ss="0.8310", qss="0.8690", sdf="-4.37", cjje="60,983.42"),
    ])]


@pytest.mark.parametrize(("symbol", "doc", "close", "previous", "pct", "thousands", "unit"), [
    (HS, _cs(HS), 3929.45, 3956.55, -0.68, 366023000, "亿元"),
    (ZZ, _cs(), 6376.70, 6485.18, -1.67, 206569000, "亿元"),
    (CNI, _cn(), 11921.3611, 12271.7963, -2.85561454, 71434307.97413, "元"),
    (ETF, _sz(), 0.808, 0.831, -2.77, 494002, "万元"),
])
def test_issuer_fields_are_read_without_manufacturing_receipts(symbol, doc, close, previous, pct, thousands, unit):
    q = _query(symbol)
    row = public.parse(q, _raw(doc))
    assert row == dict(ts_code=symbol, trade_date="20261223", close=close, pre_close=previous, pct_chg=pct,
                       amount=thousands, amount_unit=unit,
                       pre_close_basis="qss" if symbol == ETF else "PREVIOUS_SESSION_CLOSE",
                       pct_precision=8 if symbol == CNI else 2)
    assert "tushare" not in str(q).lower()
    assert public.RULES[q["source_code"]]["automated_reuse"] is None
    assert not {"published_at", "received_at", "grant", "receipt_id"} & row.keys()


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(success=False),
    lambda d: d.update(hasMore=True),
    lambda d: d["data"][0].update(indexCode="000300"),
    lambda d: d["data"][0].update(indexNameCnAll="中证500ETF"),
    lambda d: d["data"][0].update(tradeDate="20261221"),
    lambda d: d["data"][1].update(tradeDate="20261222"),
    lambda d: d["data"][1].update(tradingValue=None),
    lambda d: d["data"][1].update(changePct=-1.69),
    lambda d: d["data"][1].update(change=-108.45),
    lambda d: d["data"][1].update(close=False),
    lambda d: d["data"].pop(0),
])
def test_csindex_requires_same_two_sessions_and_published_fields(mutate):
    doc = _cs()
    mutate(doc)
    with pytest.raises(ValueError):
        public.parse(_query(ZZ), _raw(doc))


@pytest.mark.parametrize(("column", "value"), [
    (0, 1797955201000), (1, 1), (5, None), (6, -350.46), (7, "-2.86%"), (8, 0),
])
def test_cnindex_rejects_timestamp_price_percent_or_amount_conflict(column, value):
    doc = _cn()
    doc["data"]["data"][1][column] = value
    with pytest.raises(ValueError):
        public.parse(_query(CNI), _raw(doc))


@pytest.mark.parametrize("mutate", [
    lambda d: d["metadata"]["cols"].update(cjje="成交金额<br>(元)"),
    lambda d: d["metadata"].update(catalogid="1785_child"),
    lambda d: d["data"][0].update(jyrq=PRIOR),
    lambda d: d["data"][0].update(cjje="49,4,00.2"),
    lambda d: d["data"][0].update(qss="--"),
    lambda d: d["data"][0].update(qss="0.869"),
    lambda d: d["data"][1].update(zqdm="159801"),
    lambda d: d["data"].pop(0),
])
def test_szse_rejects_wrong_units_identity_or_date(mutate):
    doc = _sz()
    mutate(doc[0])
    with pytest.raises(ValueError):
        public.parse(_query(ETF), _raw(doc))


def test_szse_does_not_assume_latest_row_and_cannot_backdate_observation():
    q = public.query(ETF, PRIOR, "2026-12-21")
    assert public.parse(q, _raw(_sz()))["close"] == 0.831
    assert "txtStart" not in q["url"] and "txtEnd" not in q["url"]


@pytest.mark.parametrize(("symbol", "day", "previous"), [
    ("000300.SZ", DAY, PRIOR), ("159801.SZ", DAY, PRIOR), (ZZ, DAY, DAY), (ZZ, DAY, "2026-12-21"),
    (CNI, "2026-12-20", "2026-12-18"), (CNI, DAY, "20261222"),
])
def test_only_four_symbols_and_two_consecutive_verified_sessions(symbol, day, previous):
    with pytest.raises(ValueError):
        public.query(symbol, day, previous)


def test_duplicate_keys_and_wrong_source_cannot_be_replayed():
    q = _query(ZZ)
    with pytest.raises(ValueError, match="DUPLICATE_KEY"):
        public.parse(q, b'{"code":"200","code":"200"}')
    with pytest.raises(ValueError):
        public.parse(q, _raw(_cn()))
    with pytest.raises(ValueError):
        public.parse(q, b" " * (public.LIMIT + 1))


def test_fetch_checks_again_before_request_and_uses_actual_clock():
    events = []
    q = _query(ZZ)

    def send(req):
        assert str(req.url) == q["url"] and req.method == "GET"
        events.append("send")
        return httpx.Response(200, content=_raw(_cs()))

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        start = datetime.now(public.ZONE)
        raw, at = public.fetch(q, before_send=lambda: events.append("check"), client=client)
        assert start <= at <= datetime.now(public.ZONE)
        assert events == ["check", "send"] and raw == _raw(_cs())
        with pytest.raises(ValueError, match="DENIED"):
            public.fetch(q, before_send=lambda: False, client=client)
        with pytest.raises(ValueError, match="QUERY"):
            public.fetch({**q, "url": "https://example.org/"}, before_send=lambda: True, client=client)
        assert events == ["check", "send"]


@pytest.mark.parametrize(("status", "payload"), [(302, b"redirect"), (200, b""), (200, b"x" * (public.LIMIT + 1))],
                         ids=("redirect", "empty", "oversized"))
def test_no_redirects_no_retry_and_no_partial_responses(status, payload):
    seen = []

    def send(req):
        seen.append(str(req.url))
        return httpx.Response(status, headers={"Location": "https://example.org"}, content=payload)

    with httpx.Client(transport=httpx.MockTransport(send)) as client, pytest.raises(ValueError):
        public.fetch(_query(CNI), before_send=lambda: True, client=client)
    assert seen == [_query(CNI)["url"]]


CUTOFF = datetime.fromisoformat("2026-12-24T00:30:00+08:00")


def _receipt(tmp_path, monkeypatch, symbol, raw, at="2026-12-23T17:30:00+08:00"):
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(close, "HOME", tmp_path / ".local-runs" / "public")
    q, sha = _query(symbol), sha256(raw).hexdigest()
    item = dict(q, sha256=sha, received_at=at, owner_hash=digest("sample-owner"), grant=digest("sample-grant"))
    target = close.raw_path(sha)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    locator = close.Proofs(close.HOME).put("receipts", item)
    body = canonical(public.parse(q, raw))
    return dict(id=f"reference-quote:{symbol}:{sha}", url=q["url"], kind="MARKET_DATA", codes=["008888"],
                raw_path=str(target), raw_sha256=sha, source_hash=sha, receipt=locator,
                body=body, body_hash=digest(body), body_scope="VERIFIED_SOURCE_TRANSFORM",
                available_at=at, received_at=at, published_at=at, published_date=at[:10],
                visibility_basis="RECEIVED_BY")


@pytest.mark.parametrize(("symbol", "sample"), [(HS, _cs(HS)), (ZZ, _cs()), (ETF, _sz()), (CNI, _cn())])
def test_freeze_and_reading_require_the_same_issuer_original(tmp_path, monkeypatch, symbol, sample):
    raw = _raw(sample)
    doc = _receipt(tmp_path, monkeypatch, symbol, raw)
    row = public.parse(_query(symbol), raw)
    assert freeze._quote(doc, symbol, DAY, CUTOFF) == dict(
        source_ref=doc["id"], date=DAY, close=row["close"], previous_close=row["pre_close"],
        change_pct=row["pct_chg"], turnover_thousand_cny=row["amount"])
    evidence.validate_reading_evidence(dict(fund_code="008888", documents=[doc]),
                                       [dict(kind="DOCUMENT", ref=doc["id"])], CUTOFF)
    host = urlsplit(doc["url"]).hostname
    assert not evidence._price_matches(doc, raw, CUTOFF, host, "002112")
    # 新到件只有最迟可见时刻，没有单独的精确发布时间。
    doc.pop("published_at")
    assert evidence._price_matches(doc, raw, CUTOFF, host, "008888")


@pytest.mark.parametrize("change", ["receipt", "body", "date", "symbol", "source", "path", "timestamp", "late"])
def test_freeze_and_reading_reject_public_quote_substitution(tmp_path, monkeypatch, change):
    raw = _raw(_cn())
    doc = _receipt(tmp_path, monkeypatch, CNI, raw) if change != "late" else _receipt(
        tmp_path, monkeypatch, CNI, raw, "2026-12-24T00:31:00+08:00")
    if change == "receipt":
        doc["receipt"] = digest("other")
    if change in {"body", "date", "symbol"}:
        values = json.loads(doc["body"])
        values.update({"body": dict(amount=1), "date": dict(trade_date="20261222"), "symbol": dict(ts_code=HS)}[change])
        doc.update(body=canonical(values), body_hash=digest(canonical(values)))
    if change == "source":
        doc["url"] += "&another=1"
    if change == "path":
        doc["raw_path"] = str(close.HOME / "copy.json")
        (close.HOME / "copy.json").write_bytes(raw)
    if change == "timestamp":
        doc["published_at"] = "2026-12-23T15:00:00+08:00"
    assert not evidence._price_matches(doc, raw, CUTOFF, urlsplit(doc["url"]).hostname, "008888")
    with pytest.raises((ValueError, FileNotFoundError)):
        freeze._quote(doc, CNI, DAY, CUTOFF)
