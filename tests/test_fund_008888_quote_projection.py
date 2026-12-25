"""模拟发布方首收，验证正式提问、桌面演练和短查的输出边界。"""

import json
from copy import deepcopy

import pytest
from app.services import fund_008888_auto_quotes as auto
from app.services import fund_008888_free_close as free
from app.services import fund_008888_joint as joint
from app.services import fund_008888_local as local
from app.services import fund_008888_quote_projection as projection
from app.services import fund_008888_sandbox_review as review
from app.services.direction_1d_protocol import canonical, digest

from test_fund_008888_free_evidence import CHECK, CUTOFF, DAY, OWNER, _prefetch
from test_fund_008888_free_evidence import site as site
from test_fund_008888_public_quotes import ETF


@pytest.fixture
def context(site):
    _prefetch(site)
    data = dict(documents=[], market={})
    evidence = {"fin000001": dict(kind="ISSUER_FINANCIAL", title="经营", published=DAY,
                                   ref="issuer-000001", start=0, text="本期经营现金流为123456元。")}
    for symbol in site.docs:
        item, raw, *_ = free.first(symbol, DAY, CHECK, OWNER, cutoff=CUTOFF)
        row = free.public.parse(free.request(symbol, DAY), raw)
        ref = f"reference-quote:{symbol}:{item['sha256']}"
        data["market"][symbol] = dict(source_ref=ref)
        data["documents"].append(dict(id=ref, url=item["url"], receipt=digest(item), body=canonical(row)))
        key = "etf1224" if symbol == ETF else "index" + symbol[:6]
        evidence[key] = dict(kind="MARKET_DATA", title="收盘原件", published=DAY, ref=ref, start=0, text=canonical(row))
    prior = "2026-12-23"
    market = dict(etf=json.loads(evidence["etf1224"]["text"]), trade_day=DAY,
                  etf_periods={"1": dict(base=prior, through=DAY, return_pct=-2.76775, turnover_cny=494002000)})
    return dict(cutoff=CUTOFF.isoformat(), evidence=evidence, batch=digest(data), **projection.bindings(data, evidence),
                periods={}, measures=dict(breadth=dict(observed=1), top_ten={}), input_layout="TABLE_V1",
                comparisons=dict(market=market, five_day=dict(daily=[[DAY, 5, 5]], etf_daily_pct=[-2.76775])),
                signals=dict(premium_pct="0.001234", market=[[DAY, -2.76775, 5, 5]]),
                target_prices=dict(rows=[[prior, "0.831", "0.8309", "0.01204"], [DAY, "0.808", "0.8081", "-0.0124"]],
                                   changes={"1": dict(close_pct="-2.76775", nav_pct="-2.74456")}))


def test_formal_and_desktop_replay_only_send_derived_evidence(context, site):
    original = deepcopy(context)
    text = joint.question(context)
    desktop = review.prompt(context)
    payload = json.loads(text.rsplit("\n", 1)[1])
    assert payload == json.loads(desktop.rsplit("\n", 1)[1])
    assert context == original and len(site.calls) == 4
    assert set(payload["evidence"]) == set(context["evidence"])
    assert "本机程序核验" in payload["quote_scope"]
    assert "弱于沪深300" in payload["evidence"]["index980017"]["text"]
    assert "下跌不足1%" in payload["evidence"]["index000300"]["text"]
    assert payload["comparisons"]["market"]["etf"]["ref"] == "etf1224"
    assert "123456元" in desktop and "0.8081" in desktop and "-2.74456" in desktop
    for wire in (text, desktop, *joint.transport_parts(text)):
        for raw in ("3929.45", "6485.18", "11921.3611", "12271.7963", '"0.808"', '"0.831"', "494002",
                    "-2.76775", "pre_close", "official_quotes", "0.001234"):
            assert raw not in wire
    assert all(r["end"] == len(item["text"]) for r, item in
               zip(review.readings(context["evidence"]), original["evidence"].values(), strict=True))


@pytest.mark.parametrize("mutate", [
    lambda c: c.pop("official_quotes"),
    lambda c: c["evidence"].pop("etf1224"),
    lambda c: c["evidence"]["index000300"].update(text=c["evidence"]["index000905"]["text"]),
    lambda c: c["official_quotes"]["index000300"].update(receipt=c["official_quotes"]["etf1224"]["receipt"]),
    lambda c: c["comparisons"]["market"]["etf"].update(amount=0),
    lambda c: c.update(another_copy=c["evidence"]["etf1224"]["text"]),
    lambda c: c.update(extra=dict(ts_code=ETF, trade_date=DAY, close=0.808, pre_close=0.831)),
    lambda c: c.update(quote_scope="模型已阅读原件"),
    lambda c: c.update(cutoff=DAY + "T16:30:00+08:00"),
])
def test_missing_tampered_or_extra_copy_stops_before_transmission(context, mutate):
    mutate(context)
    with pytest.raises(ValueError, match="FRESH_QUOTE"):
        joint.question(context)


def test_short_query_protects_only_public_etf_output(context, monkeypatch):
    market = context["comparisons"]["market"]
    old = deepcopy(market)
    monkeypatch.setattr(local, "analyze", lambda *_: {"market": dict(brief=market, details={}, sources={}, missing=[])})
    result = local.daily(None, None, None, "market")
    assert result["formal"] is False and result["summary"]["etf"]["change"] == "下跌1%至不足3%"
    assert "494002" not in canonical(result) and market == old
    market["etf"].pop("pre_close_basis")
    market["etf"].pop("pct_precision")
    market["etf"].pop("amount_unit")
    assert local.daily(None, None, None, "market")["summary"]["etf"] == market["etf"]


def test_checklist_summary_and_premium_do_not_reveal_local_price(site, monkeypatch):
    _prefetch(site)
    for symbol in site.docs:
        item, raw, grant, _ = free.first(symbol, DAY, CHECK, OWNER, cutoff=CUTOFF)
        result = auto._close((item, raw, grant, item, None), symbol, DAY, public_query=free.request(symbol, DAY))
        assert "仅本机核验" in result["summary"]
        assert str(result["observations"]["quote"]["close"]) not in result["summary"]
    refs = dict(etf_quote=dict(url=free.request(ETF, DAY)["url"]))
    part = dict(brief=dict(etf_premium_pct="0.001234", scenario={"count": 10}), sources=refs, gaps=[])
    monkeypatch.setattr(local, "analyze", lambda *_: {"valuation": part})
    result = local.daily(None, None, None, "valuation")["summary"]
    assert result["scenario"] == {"count": 10} and "0.001234" not in canonical(result)
    assert part["brief"]["etf_premium_pct"] == "0.001234"
