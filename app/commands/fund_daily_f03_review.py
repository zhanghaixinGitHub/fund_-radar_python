"""F03 可重演的隔离验收。所有价格、持仓、权限、时点和评分只用作测试。"""

import json
from collections import Counter
from datetime import datetime
from hashlib import sha256

from app.commands.fund_daily_candidate_check import BASE
from app.services import fund_f03_domestic as domestic
from app.services import fund_f03_nav, fund_f03_rating, fund_f03_us
from app.services.direction_1d_protocol import calendar, canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import now
from app.services.fund_f03_impact import OUTPUTS, VERSION, evaluate, impacts, readback, require
from app.services.prediction_trial_v2 import storage_check

CUT = datetime.fromisoformat("2026-12-17T00:30:00+08:00")
PUBLISHED = "2026-12-16T19:00:00+08:00"
DAY = "2026-12-16"


def example(code):
    """同一核准日历的两只合成小样本。标记仅由测试调用，绝不能作为补件原件。"""
    days = [str(d) for d in calendar()[0] if "2026-11-30" <= str(d) <= DAY]

    def fact(label, **fields):
        return dict(ref="fixture:" + label, published_at=PUBLISHED, **fields)

    def series(name, basis, values):
        return fact(name + basis, code=name, basis=basis, dividends_verified=True,
                    points=[dict(date=d, value=values[i % len(values)]) for i, d in enumerate(days)])

    def quote(symbol, close):
        return fact(symbol, code=symbol, session="REGULAR_CLOSE", date=DAY, close=close,
                    previous_close=100, status="TRADED", turnover=3000)

    share = domestic.T_CLASS[code]
    clause = f"新增T类份额{share}，仅适用该份额"
    notice = fact("notice", product=domestic.PRODUCTS[code], event_id="new-share",
                  body=clause + "。适用于本基金全部份额：更新托管人信息。",
                  clauses=[dict(id="fee", text=clause, scope="SHARE", share=share),
                           dict(id="product", text="更新托管人信息", scope="PRODUCT", effective=DAY,
                                scope_quote="适用于本基金全部份额")])
    data = dict(fund_code=code, calendar=dict(sessions=days, month_ends=[days[0]], last_completed=days[-1]),
                notices=[notice], notices_checked=True)
    if code == "002112":
        indices = {k: series(k, "INDEX_CLOSE", [3000, 3002]) for k in domestic.INDICES}
        indices["CBA00203"].update(identity_confirmed=True, identity_ref="fixture:mapping")
        data.update(indices=indices, peer_group=["000001"],
                    navs={c: series(c, "ADJUSTED_NAV", [1, 1.01]) for c in (code, "000001")},
                    assets=fact("report", total=100, net=98, stock=45, bond=45, cash=10, as_of="2026-09-30"),
                    bonds=fact("bonds", rate_change_bp=10, spread_bp=5, duration=2, liquidity_days=3),
                    assumptions={h: dict(basis="样例压力条件", refs=["fixture:report"], equity_return_pct=1,
                                         bond_return_pct=-1) for h in PERIODS},
                    positions=[fact("old", code="A.SH", weight_pct=5,
                                    event=fact("conversion", type="CONVERTED", effective=DAY,
                                               successor="B.SH", ratio=2))], quotes={"B.SH": quote("B.SH", 101)})
    else:
        data.update(nav=series(code, "ADJUSTED_NAV", [100, 90, 120, 114]),
                    benchmark=dict(series(code, "CONTRACT_BENCHMARK", [100, 99, 102, 94]), contract_version="test-v1"),
                    chain=fact("chain", fund=code, target="159995", index="980017", target_pct=90,
                               fund_as_of="2026-09-30", etf_as_of="2026-09-30",
                               direct={"A.SZ": 1, "B.SH": 2}, etf={"A.SZ": 10, "B.SH": 20}),
                    quotes={"A.SZ": quote("A.SZ", 110), "B.SH": quote("B.SH", 95)},
                    flow=fact("shares", code="159995", previous=days[-2], date=DAY, prior=100, shares=105,
                              exchange_price=1.11, unit_nav=1.1),
                    operations={k: {s: fact(k + s, company=k, verified=True) for s in sorted(domestic.STAGES)}
                                for k in ("A.SZ", "B.SH")})
    return data


def gap(name, phase, effects, *, status="REVIEW_REQUIRED"):
    return dict(id=name, field=name, status=status, phase=phase, reason="隔离缺项", next="查原披露",
                recheck="取得同版时点凭据", event_at="2026-12-17T15:00:00+08:00" if phase == "FUTURE" else PUBLISHED,
                effects={k: dict(priority="A" if effects.get(k) in {"BLOCK", "UNKNOWN"} else "C",
                                 effect=effects.get(k, "NONE"), reason="按样本明确影响范围") for k in OUTPUTS})


def packet():
    facts = example("002112")
    items = [gap("profit", "OCCURRED", {"T5_V1": "UNKNOWN"}),
             gap("community", "AUXILIARY", {"T20_V1": "LOWER"}, status="ACCESS_REQUIRED"),
             gap("next_nav", "FUTURE", {"T1": "LOWER"}, status="NOT_PUBLISHED"),
             gap("outcome_nav", "DUE", {"outcome": "BLOCK"}, status="NOT_PUBLISHED")]
    result = evaluate("002112", CUT, facts, items)
    payload = dict(facts=facts, items=items, version=VERSION, batch_id="trial", fund_code="002112",
                   cutoff=CUT.isoformat(), analysis_hash=digest(result))
    return dict(fund_code="002112", batch_id="trial", information_cutoff=CUT.isoformat(), f03_research=payload)


def cases():
    result = []
    for h in PERIODS:
        review = dict(fund_code="002112", horizon=h, decision="BLOCKED" if h == "T5_V1" else "UP",
                      period_assessment=dict(counter_tradeoff=h + " 同窗相反证据", missing_effect="隔离核查"),
                      change_conditions=["条件改变"], sensitivity_cases=[], fund_analysis=dict(confidence="LOW"),
                      factors=[dict(id="up", role="SUPPORT_UP", quotes=["sample-up"]),
                               dict(id="down", role="SUPPORT_DOWN", quotes=["sample-down"])],
                      strongest_counter=["down"], counter_search_result="FOUND")
        result.append(dict(analysis=dict(review=review)))
    return result


def review():
    us = fund_f03_us.self_check()
    value, chip = (domestic.analyze(example(c), cutoff=CUT) for c in ("002112", "008888"))
    require(us["ready"] and value["ready"] and chip["ready"], "SPECIALTY_TEST")
    require(all(row["confidence_cap"] == "LOW" for row in value["metrics"]["periods"].values()), "REVERSAL")
    require(chip["metrics"]["known_contribution_pp"] == "0.000000", "WEIGHT")
    require(all([not r["metrics"]["notices"][0]["affects_c"] and r["metrics"]["notices"][1]["affects_c"]
                 for r in (value, chip)]), "SHARE")
    decisions = readback(packet(), cases(), job_id="trial")
    require(decisions["formal_count"] == 3 and not decisions["outputs"]["outcome"]["eligible"], "OUTPUTS")
    return dict(version="F03_ACCEPTANCE_V1", fixture_only=True, production_accepted=0, evidence_eligible=False,
                T10=fund_f03_nav.self_check(),
                T12=dict(summary_hash=digest(value), stress=value["metrics"]["exposures"],
                         index_gaps=value["metrics"]["index_missing"], security=value["metrics"]["securities"]),
                T13=dict(summary_hash=digest(chip), risk=chip["metrics"]["risk"],
                         coverage=chip["metrics"]["covered_pct"],
                         flow=chip["metrics"]["flow"]),
                T14=dict(summary_hash=digest(us), public_refs=len(us["evidence_refs"]),
                         advice_refs=len(us["advice_evidence_refs"]), periods=len(us["metrics"]["periods"])),
                T15=fund_f03_rating.self_check(), T16=dict(outputs=decisions["outputs"],
                                                           trial_only_directions=decisions["formal_count"]))


def historical():
    return mapped_history()[0]


def mapped_history():
    """按原键逐项检查旧 203 行加 13 项的影响分派。全部隔离，只演练缺口，不改旧状态。"""
    from app.commands.fund_daily_f01_inventory import _expand
    from app.commands.fund_daily_f02_replay import verify

    def original(file):
        path = BASE / file
        require(path.resolve() == path and 0 < path.stat().st_size < 2_000_000, "HISTORY_PATH")
        return json.loads(path.read_bytes())

    old = original("inventory-audit.json")
    inventory = original("f01-inventory.json")
    receipts = original("f02-replay.json")
    require(digest(old) == inventory["inventory_hash"] and verify(receipts)
            and digest(inventory) == "4f99a8a1100d41e6b7bcb9553ea6b53441662722f9f98ec3f4a98ed5f28c5c86",
            "HISTORY_VERSION")
    mapped, keys, by_fund = [], set(), {}
    conversions = {"不直接影响": "NONE", "缺此依据阻断对应正式项": "BLOCK", "影响待核": "UNKNOWN",
                   "降低把握": "LOWER", "到期再核": "BLOCK"}
    for topic, name in ((False, "rows"), (True, "topics")):
        for n, (_, level, _, index) in enumerate(inventory[name], start=1):
            row = _expand(inventory, old, n, topic=topic)
            key = tuple(row["key"])
            require(key not in keys, "HISTORY_KEY")
            keys.add(key)
            effects = {k: conversions[v] for k, v in zip(OUTPUTS, inventory["effects"][index], strict=True)}
            phase = "DUE" if level == "到期 A" else "AUXILIARY" if level == "C" else "OCCURRED"
            diagnostic = gap(digest(key), phase, effects)
            diagnostic.update(field=key[1], reason=row["reference"], next=row["next_step"], event_at=None)
            for item in diagnostic["effects"].values():
                if item["effect"] != "NONE":
                    item["priority"] = level[-1]
            mapped.append(diagnostic)
            by_fund.setdefault(key[0], []).append(diagnostic)
    require(len(mapped) == 216 and len(old["rows"]) == 203 and len(inventory["topics"]) == 13, "HISTORY_COUNT")
    require(all((r["fund_code"], r["field"], r["required_date"]) in keys for r in receipts["rows"]),
            "RECEIPT_KEY")
    counts = Counter(r["fund_code"] for r in old["rows"])
    require(counts == inventory["original_counts"], "HISTORY_SCOPE")
    return dict(original_counts=dict(counts), original_status=dict(Counter(r["old_status"] for r in old["rows"])),
                additional=13, mapped=len(mapped), output_cells=len(mapped) * len(OUTPUTS),
                old_reuse_matched=len(receipts["rows"]), inventory_sha256=digest(inventory),
                gap_scenario_sha256=digest(impacts(mapped, CUT)), production_accepted=0,
                scope="原键和原状态只读，逐行模拟缺件影响，不重新批准任何历史结果。"), by_fund


def main():
    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    result = {"isolated": review(), "history": historical(), "production_accepted": 0, "evidence_eligible": False}
    raw = canonical(result).encode()
    path = BASE / "f03-review.json"
    require(path.resolve() == path and len(raw) < 32_768, "REPORT_PATH")
    if not path.exists():
        with path.open("xb") as handle:
            handle.write(raw)
    require(path.stat().st_size == len(raw) and path.read_bytes() == raw, "REPORT_CHANGED")
    print(canonical(dict(size=len(raw), sha256=sha256(raw).hexdigest(), production_accepted=0)))


if __name__ == "__main__":
    main()
