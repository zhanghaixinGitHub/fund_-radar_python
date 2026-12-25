"""只在 008888 新正式批次的冻结副本中衔接已换日的对照行情。"""

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_auto_receipts import FIRST
from app.services.fund_008888_daily_scope import CODE, INDICES, active, trading_day
from app.services.fund_008888_quotes import TARGET, URL
from app.services.fund_daily_evidence import _original_path, _public_quote_row, _raw_bytes, reject_directory_evidence
from app.services.fund_daily_scope import single_run_name
from app.services.fund_evidence_index import day, stamp
from app.services.fund_evidence_quotes import _unique
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_impact import require
from app.services.fund_f03_preparation import scope_of
from app.services.fund_information_contracts import time_context
from app.services.fund_prediction_market_recovery import FIELDS, quote_row


def _quote(doc, symbol, period, cutoff):
    """旧登记行和新签收行都逐值对回单日原件。只认交易日期，收件时间不当作交易日期。"""
    reject_directory_evidence(doc)
    path, checksum = _original_path(doc)
    require(doc["kind"] == "MARKET_DATA" and doc["body_scope"] == "VERIFIED_SOURCE_TRANSFORM"
            and doc["codes"] == [CODE] and doc["source_hash"] == checksum
            and doc["id"] == f"reference-quote:{symbol}:{checksum}"
            and doc["body_hash"] == digest(doc["body"])
            and stamp(period + "T15:00:00+08:00") <= stamp(doc["published_at"])
            <= stamp(doc["received_at"]) <= stamp(doc["available_at"]) <= stamp(cutoff)
            and period <= day(doc["published_date"]) <= cutoff.date().isoformat(), "MARKET_DOCUMENT")
    original = _raw_bytes(path, checksum)
    if doc["url"] == URL:
        raw = json.loads(original, object_pairs_hook=_unique)
        require(raw["data"]["has_more"] is False, "MARKET_TRUNCATED")
        values = quote_row(raw, symbol, period, "fund_daily" if symbol == TARGET else "index_daily")
    else:
        values = _public_quote_row(doc, original, cutoff, CODE)
        require(values["ts_code"] == symbol and values["trade_date"] == period.replace("-", ""), "MARKET_DATE")
    require(values["amount"] is not None and digest(json.loads(doc["body"], object_pairs_hook=_unique))
            == digest(values), "MARKET_BODY")
    return dict(source_ref=doc["id"], date=period, close=values["close"], previous_close=values["pre_close"],
                change_pct=values["pct_chg"], turnover_thousand_cny=values["amount"])


def _current(records, quotes, cutoff, period):
    market, docs = {}, {}
    for key, (row, proof) in quotes.items():
        symbol = row["field"].removeprefix("CLOSE:")
        record = records[key]
        fact = record["fact"]
        if symbol not in (*INDICES, TARGET):
            # 前十持股的个股行情只进入专项事实，不得在日期重算后另添对照指数。
            require(fact["kind"] == "QUOTE" and fact["entity"] == "company:" + symbol, "MARKET_SYMBOL")
            continue
        reject_directory_evidence(row)
        expected = ("QUOTE", "fund:159995") if symbol == TARGET else ("INDEX", "index:" + symbol)
        require(symbol not in market and record["ref"] == row["evidence_index_ref"]
                and record["raw_sha256"] == row["evidence_sha256"] == proof["raw_sha256"]
                and proof["purpose"] == "PREDICTION" and proof["publication_proof"]
                and stamp(row["information_cutoff"]) == stamp(cutoff)
                <= stamp(proof["checked_at"]) <= stamp(row["attempted_at"])
                and stamp(proof["published_at"]) == stamp(record["published_at"])
                and (fact["kind"], fact["entity"]) == expected and fact["basis"] == "PRICE"
                and fact["market"] == "CN" and fact["field"] == row["field"]
                and fact["period"] == row["required_date"] == period, "MARKET_RECEIPT")
        source, = row["public_sources"]
        require(source["raw_sha256"] == record["raw_sha256"] and source.get("codes", [CODE]) == [CODE]
                and source.get("publication_proof", proof["publication_proof"]) == proof["publication_proof"]
                and all(stamp(source.get(k, proof[k])) == stamp(proof[k])
                        for k in ("available_at", "published_at", "received_at")), "MARKET_SOURCE")
        doc = dict(source, title=f"{symbol} {period} 收盘与成交原始回执", codes=[CODE],
                   published_date=datetime.fromisoformat(proof["published_at"]).astimezone(ZONE).date().isoformat(),
                   published_at=proof["published_at"], publication_proof=proof["publication_proof"],
                   body_truncated=True)
        doc["date"] = doc["published_date"]
        market[symbol] = _quote(doc, symbol, period, cutoff)
        values = json.loads(doc["body"])
        require(all(values[k] == fact["value"][k] for k in FIELDS[:2])
                and all(Decimal(str(values[k])) == Decimal(fact["value"][k]) for k in FIELDS[2:]), "MARKET_VALUE")
        docs[doc["id"]] = doc
    return market, docs


def _fact(refs, docs):
    quotes = [docs[ref]["body"] for ref in refs]
    sources = [dict(title=docs[r]["title"], url=docs[r]["url"], publishedDate=docs[r]["published_date"])
               for r in refs]
    return dict(category="市场行情", source_refs=refs, quotes=quotes, text="\n".join(quotes),
                source=sources[0], sources=sources)


def _replace(data, market, docs, cutoff, period):
    prior, facts = data["market"], dict(data["facts"])
    old = {d["id"]: d for d in data["documents"]}
    require(prior.keys() <= market.keys() and market and len(old) == len(data["documents"]), "MARKET_COVERAGE")
    # 不能以换日为由覆盖同日冲突，也不能把待核或无原件的旧行静默移除。
    sessions = calendar()[0]
    history = data.get("source_manifest", {}).get("same_run_update", {})
    refs, retained = set(), set()
    for symbol, row in prior.items():
        when, ref = day(row["date"]), row["source_ref"]
        require(when <= period and date.fromisoformat(when) in sessions and ref in old
                and digest(row) == digest(_quote(old[ref], symbol, when, cutoff))
                and (when < period or digest(row) == digest(market[symbol])), "INDEX_CONFLICT")
        refs.add(ref)
        # 旧清单还按原截止时间指向当时的报价。保持历史引用可读，不改签为今天的版本。
        if when < period and history.get("verified", {}).get(symbol) == ref:
            require(history["price_date"] == when and stamp(old[ref]["available_at"])
                    <= stamp(history["cutoff"]) < stamp(cutoff), "MARKET_HISTORY")
            retained.add(ref)
        require(facts["current_reference_quote:" + symbol] == _fact([ref], old), "MARKET_FACT")
    current = facts["current_market"]
    coverage = data["comprehensive_coverage"]["MARKET"]
    require(len(coverage["source_refs"]) == len(current["source_refs"]) == len(refs)
            and set(coverage["source_refs"]) == set(current["source_refs"]) == refs
            and current == _fact(current["source_refs"], old), "MARKET_FACT")
    for symbol, row in market.items():
        key = "current_reference_quote:" + symbol
        require(symbol in prior or key not in facts, "MARKET_FACT")
        facts[key] = _fact([row["source_ref"]], docs)
    updated = sorted(docs)
    facts["current_market"] = _fact(updated, docs)
    require(not any(refs.difference(docs).intersection(f["source_refs"]) for f in facts.values())
            and not (docs.keys() & old.keys()) - refs, "MARKET_REFERENCE")
    replaced = refs - retained
    documents = [d for d in data["documents"] if d["id"] not in replaced] + [docs[r] for r in updated]
    result = dict(data, market=market, documents=documents, facts=facts)
    result["time_context"] = context = time_context(result)
    # 凌晨的估值基准可能是今天。已收盘日行情不证明今天的收盘、净值或全部持仓齐备。
    status = coverage["status"] if context["baseline_complete"] else "MISSING"
    result["comprehensive_coverage"] = dict(data["comprehensive_coverage"],
                                            MARKET=dict(coverage, source_refs=updated, status=status))
    return result


def prepare(directory, scope, window, quotes):
    """只接正式单基金清单。重放仍先走 ResearchPlan.build 的授权、原件、用途和查变检查。"""
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
    if cutoff.date().isoformat() < FIRST or not active(scope.fund_code, window):
        return None

    def current(data, records):
        from app.services.fund_ready_runtime import BINDING, REV

        root = Path(directory)
        require(root == PROJECT / ".local-runs" / single_run_name(cutoff, CODE)
                and root.resolve() == root, "MARKET_DIRECTORY")
        state = read(root / "run.json")
        runtime = state["research_runtime"]
        require(scope_of(state) == scope and state["window"] == window == data["window"]
                and runtime["version"] == BINDING and runtime["schema"] == REV
                and runtime["binding"] == digest([scope.keys(), window])
                and state.get("scheduled_market_refresh", {}).get("formal") is not False
                and data.get("forecast_calendar_verified") is True
                and data["time_context"] == time_context(data), "MARKET_SCOPE")
        period = trading_day(window, cutoff)
        market, docs = _current(records, quotes, cutoff, period)
        return _replace(data, market, docs, cutoff, period)

    return current
