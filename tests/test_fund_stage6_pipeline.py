"""T18 前半段。真实适配器只接合成响应与隔离数据库，受限冻结与完整合成样例分别验收。"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.commands.fund_daily_f03_review import example, gap
from app.db import session as database
from app.services import fund_exposure_common as originals
from app.services import fund_f03_impact as impact
from app.services import fund_f03_nav as nav
from app.services import fund_f03_nav_source as feeds
from app.services import fund_f03_rating as rating
from app.services import fund_ready_runtime as runtime
from app.services import fund_stage4_rating_pages as pages
from app.services import fund_stage4_runtime as maintenance
from app.services import prediction_trial_v2 as trial
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_us_sample import sample_input
from app.services.fund_rating_reviewed_snapshot import BASIS
from app.services.fund_ready_overseas_access import OverseasAccess
from app.services.prediction_window_v2 import window as midnight_window

from test_fund_f03_nav import DIV, NAV, ts
from test_fund_f03_rating import _archive, _record
from test_fund_stage5_funds import RAW_TEXT, WINDOW, _TrialConnection
from test_fund_stage5_funds import case as case
from test_fund_stage5_funds import controlled as controlled
from test_fund_stage5_funds import linked as linked
from test_fund_stage5_funds import sample as sample

END = "2026-11-30"
SUMMARY = {
    "002112": ("转股后的样例股票收盘上涨", "利率上行可能抵消股价上涨", "重核转股后仓位和债券久期",
               "fixture:B.SH", "fixture:bonds"),
    "008888": ("穿透后的样例公司 A 上涨", "样例公司 B 同期下跌，已知贡献相抵", "重核目标基金权重和经营数据",
               "fixture:A.SZ", "fixture:B.SH"),
    "017437": ("样例纳指收盘上涨", "样例公司 BBB 同期下跌", "重核公开收盘与汇率",
               "sample:NDX.US2026-12-16", "sample:BBB.US2026-12-16"),
}


def positive(scope, rating_result):
    """独立完整合成事实重算 F03，单独传递样例审阅。不得将其并入原受限冻结。"""
    code, cutoff = scope.fund_code, datetime.fromisoformat(scope.cutoff)
    planning = midnight_window(cutoff)
    # 跨年远期日期仅属于合成正例，不用作正式日历或历史到期核对。
    ends = {"T1": planning["target_nav_date"], "T5_V1": "2026-12-24", "T20_V1": "2027-01-15", "M6_V1": "2027-06-18"}
    raw = sample_input() if code == "017437" else example(code)
    facts = impact.public_facts(code, raw)
    rows = [gap("next_nav", "FUTURE", {p: "LOWER" for p in PERIODS}, status="NOT_PUBLISHED"),
            gap("outcome_nav", "DUE", {"outcome": "BLOCK"}, status="NOT_PUBLISHED")]
    assessed = impact.evaluate(code, cutoff, facts, rows)
    primary, counter, condition, support_ref, counter_ref = SUMMARY[code]
    assert {support_ref, counter_ref} <= set(assessed["specialty"]["evidence_refs"])
    payload = dict(facts=facts, items=rows, version=impact.VERSION, batch_id=scope.batch_id, fund_code=code,
                   cutoff=scope.cutoff, analysis_hash=digest(assessed), binding=digest(scope.keys()))
    data = dict(fund_code=code, batch_id=scope.batch_id, information_cutoff=scope.cutoff, f03_research=payload)
    reviews = {}
    for key in PERIODS:
        reason = f"{key} 样例核对，{primary}，但{counter}。"
        reviews[key] = dict(
            fund_code=code, horizon=key, decision="UP", output_kind="DATED_ANALYSIS",
            summary=reason, primary_reason=primary, counter_reason=counter, change_conditions=[condition],
            limitations=["仅作隔离流程核验，未来净值尚未公布"], start_date=planning["target_nav_date"],
            end_date=ends[key], estimated_end_date=None,
            period_assessment=dict(counter_tradeoff=reason, missing_effect="未来净值未公布，不计入已发生事实"),
            sensitivity_cases=[], fund_analysis=dict(confidence="LOW"),
            factors=[dict(id="support", role="SUPPORT_UP", quotes=[support_ref]),
                     dict(id="counter", role="SUPPORT_DOWN", quotes=[counter_ref])],
            strongest_counter=["counter"], counter_search_result="FOUND",
        )
    cases = [dict(analysis=dict(review=row)) for row in reviews.values()]
    checked = impact.readback(data, cases, job_id=scope.batch_id)
    assert checked["formal_count"] == 4 and not checked["outputs"]["outcome"]["eligible"]
    assert all(value["official"] and value["counter"] == ["counter"] for value in checked["periods"].values())
    assert rating_result["read_back"] and rating_result["state"] == "PUBLISHED_READBACK"
    impact.verify_rating(rating_result["coverage"], assessed)
    packet = dict(fixture_only=True, production_accepted=0, fund_code=code, owner_hash=scope.owner_hash,
                  batch_id=scope.batch_id, cutoff=scope.cutoff, binding=digest(scope.keys()), window=planning,
                  data=data, reviews=reviews, periods=checked["periods"], formal_count=checked["formal_count"],
                  research_hash=checked["packet_hash"], rating=rating_result)
    return dict(packet, packet_hash=digest(packet))


def _options(code):
    dates = ["2026-11-27", END]
    known = dict(nav=dates)
    if code == "002112":
        known["equity_index"] = dates
    return dict(month_end=END, sessions=dates, available=known,
                peers=["012630", "012970"] if code == "008888" else [])


def _rating(s, source, options, receipt):
    code, cutoff = s.code, datetime.fromisoformat(s.scope.cutoff)
    bundle = rating._example(code)
    report = _archive(source, dict(content=code + " 隔离报告"))
    legal_name = code + " 隔离测试C"
    identity = _archive(source, dict(identity_verified=True, code=code, title=legal_name, source=report,
                                     published_on="2026-10-28", pages=[code + " 隔离管理人"]))
    bundle.update(verified_at="2026-12-01T11:00:00+08:00", basis=BASIS,
                  identity=dict(legal_name=legal_name, manager_name="隔离管理人"),
                  research_format="single", research_archive=_archive(source, bundle["reviewed_document"]),
                  original_report_archive=report, identity_archive=identity)
    entry = {k: v for k, v in bundle.items() if k not in {"basis", "reviewed_document"}}
    ref = _archive(source, dict(basis=BASIS, entries=[entry]))
    checked = rating.rating_input(dict(owner_user_id="owner", scope=[code], checked_at=s.scope.cutoff,
                                       f03_rating={code: dict(options, dossier_ref=ref)}), code, root=source)
    assert checked["plan_hash"] == receipt["plan_hash"] and checked["record"]["batch_id"] is None
    calculated = rating.calculate_rating(code, cutoff.date(), bundle, frozen_at=cutoff, root=source)
    record = _record(bundle, calculated)
    prior = s.reports["rating"]
    record["batch_id"] = prior["batch_id"]
    publication = source / "isolated-prior.json"
    if not publication.exists():
        save(publication, record)

    def build(plan, inputs):
        assert digest(plan) == inputs["plan_hash"] == checked["plan_hash"]
        assert inputs["rating_published"] is False and inputs["frozen_changed"] is False
        return checked["record"]["bundle"]

    got = rating.prepare_rating(code, cutoff.date(), frozen_at=cutoff, root=source, **options,
                                collect=lambda _: receipt, build_bundle=build,
                                readback=lambda fund, end: read(publication) if (fund, end) == (code, END) else None)
    assert got["read_back"] and got["public"] == prior["value"]
    assert got["input_hash"] == digest(bundle) and got["batch_id"] != s.scope.batch_id
    assert sum(int(v) for k, v in got["coverage"].items() if k.endswith("_pct")) == 100
    assert got["batch_id"] == record["batch_id"]
    return dict({k: got[k] for k in ("state", "read_back", "input_hash", "batch_id", "as_of", "coverage", "public")},
                valid_until=read(publication)["valid_until"])


def _sources(s, service, patch):
    """使用同一份隔离分页仓库。无网络传输，不提交净值、分红或评分业务表。"""
    cutoff = datetime.fromisoformat(s.scope.cutoff)
    symbol = s.code + ".OF"
    clock = service.clock
    grant = feeds.Grant(feeds.TS, frozenset(feeds.FIELDS), cutoff - timedelta(days=5), 120, 365, "stage6")
    transport_calls = []

    class Transport:
        def __init__(self, budget, *, verify_grant):
            self.budget, self.verify_grant = budget, verify_grant

        def __call__(self, current, api, params):
            self.budget()
            assert self.verify_grant(current, api)
            selected = params["ts_code"]
            transport_calls.append((api, selected))
            if api == "fund_nav":
                values = [dict(NAV, ts_code=symbol, nav_date="20261216", ann_date="20261216")]
            elif api == "fund_div":
                values = [dict(DIV, ts_code=symbol)] if selected == symbol else []
            else:
                assert api == "fund_manager" and selected == symbol
                values = [dict(ts_code=symbol, name="隔离经理", begin_date="20260101",
                               ann_date="20260101", end_date="--")]
            return ts(api, *values, has_more=False), 200, clock()

        def close(self):
            pass

    patch.setattr(feeds, "now", clock)
    patch.setattr(feeds, "ROOT", s.directory / "feed-archive")
    patch.setattr(originals, "ROOT", feeds.ROOT)
    patch.setattr(database, "get_engine", lambda: pytest.fail("unexpected external database"))
    patch.setattr(pages, "Transport", Transport)
    patch.setattr(pages, "get_engine", lambda: None)
    patch.setattr(pages, "_registration", lambda engine, code: (code + ".OF", grant))
    patch.setattr(pages, "_current_grant", lambda engine, g, api: grant == g and api in g.apis)
    guard = service.guard
    sources = feeds.Pages(s.directory / "feeds", cutoff, {feeds.TS: grant},
                          Transport(guard, verify_grant=lambda g, api: g == grant and api in g.apis), guard)
    day = date(2026, 12, 16)
    snapshot = nav.Snapshot(symbol, sources.grants, {}, [], (), None)
    result, staged, dividends = nav._collect(snapshot, sources, [(day, day)], [day], s.code)
    assert result["status"] == "SUCCEEDED" and staged[feeds.TS] and dividends
    assert all(not item["observed_by_cutoff"] for item in result["receipts"])
    market = dict(scope=[s.code], items=[result], information_cutoff=s.scope.cutoff, checked_at=clock().isoformat())
    checks = service.maintain_sources(market)
    requests = list(transport_calls)
    replay = service.maintain_sources(market)
    assert requests == transport_calls
    assert all(r["reused"] for r in replay["parts"]["rating"]["checks"].values())
    market["maintenance"] = checks
    path = s.directory / ("market-" + digest(market)[:16] + ".json")
    if not path.exists():
        save(path, market)
    assert maintenance.checked(s.scope, read(path))["receipt"] == checks["receipt"]
    assert checks["scope"] == digest(s.scope.keys()) and not checks["approved"]
    if s.code == "017437":
        treasury = checks["parts"]["treasury"]
        assert treasury["status"] == "PENDING" and treasury["requests"] == 0
    observed = checks["parts"]["rating"]["checks"]
    if s.code == "008888":
        assert all(observed["dividend:" + p]["status"] == "EMPTY_UNRESOLVED" for p in ("012630", "012970"))
    else:
        assert observed["manager_history"]["issues"] == {"end_date_invalid": 1}
    assert len(transport_calls) == len(set(transport_calls))
    return checks, dict(result, repeat_requests=len(transport_calls) - len(requests))


def _blocked(s, service):
    code = s.code
    prepared = service.prepare_review(code, s.request)
    assert prepared["preparation_status"] == "READ_AND_JUDGE"
    comparison = prepared["f04_comparison"]
    proof = read(s.trial.parent / "comparison-check.json")
    assert digest(proof) == comparison["check_hash"] and proof["equivalence"]["exact"]
    view = service.lookup(code, comparison["path"], model_preview=True, packet_hash=proof["packet_hash"])
    assert digest(view) == proof["preview_hash"] and RAW_TEXT not in canonical(view)
    assert view["decision"]["active_input"] == "FULL" and not view["decision"]["switch_approved"]
    entry, = read(s.trial / "manifest.json")["selection"]
    original, data = trial.checked_input(s.trial, entry)
    assert original == read(s.trial / "inputs" / (code + ".json"))
    assert data == s.inputs["T1"]["input"] and RAW_TEXT in canonical(data)
    assert prepared["prepared_input"] == str(s.trial / "inputs" / (code + ".json"))
    manifest, restored, replayed = s.plan.replay(s.frozen)
    assert data == replayed and restored["packets"] == s.inputs
    assert s.frozen["funds"][0]["packet_hashes"] == {k: digest(v) for k, v in restored["packets"].items()}
    audit = impact.report(data)
    periods = {}
    for key in PERIODS:
        review = dict(horizon=key, fund_code=code, decision="BLOCKED")
        result = impact.review_period(data, review)
        effect = result["impact"]
        assert effect == audit["outputs"][key] and not effect["eligible"] and effect["blocked"]
        with pytest.raises(ValueError, match="DIRECTION_BLOCKED:" + key):
            impact.review_period(data, dict(review, decision="UP"))
        periods[key] = dict(eligible=False, official=result["official"], blocked=effect["blocked"],
                            weaker=effect["weaker"], impact_hash=digest(effect))
    summary = {k: proof[k] for k in ("packet_hash", "preview_hash", "equivalence", "decision")}
    return manifest, periods, summary


def collect(linked):
    """向联合演练交接有限摘要。只有另列的隔离正例含模拟方向。"""
    s = linked
    store, scope = s.plan.plan.store, s.scope
    assert scope.owner_hash == digest("owner") and scope.fund_code == s.code
    assert scope.cutoff == "2026-12-17T" + ("07:00" if s.code == "017437" else "00:30") + ":00+08:00"
    options = _options(s.code)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("FUND_DAILY_F04_COMPARE", "1")
        patch.setattr(runtime, "LOCAL", s.directory.parent)
        service = runtime.ReadyPreparation(s.directory, clock=store.clock)
        service.scope, service.window = scope, WINDOW
        service.opened_scope, service.shadow = scope.keys(), s.reader
        service.readers = SimpleNamespace(positions=s.reader.positions)
        service.guard = lambda: None
        service._options = {s.code: options}
        service.adapters = SimpleNamespace(store=store, overseas=OverseasAccess(
            store.conn, directory=s.directory, clock=store.clock, budget=service.guard))
        service.conn = SimpleNamespace(begin=store.conn.begin_nested)
        with pytest.MonkeyPatch.context() as source_patch:
            checks, market = _sources(s, service, source_patch)
        source = s.directory / "ratings"
        source.mkdir(exist_ok=True)
        assessed = _rating(s, source, options, checks["parts"]["rating"])
        service.conn = _TrialConnection(store.conn)
        manifest, periods, comparison = _blocked(s, service)
    receipt = s.row["evidence_index_ref"]["receipt_id"]
    assert store.verify(scope, receipt) == s.row["evidence_index_ref"]
    return dict(fund_code=s.code, scope=scope.keys(), binding=digest(scope.keys()), fund_batch=scope.batch_id,
                cutoff=scope.cutoff, manifest=manifest, input_hashes=s.frozen["funds"][0]["packet_hashes"],
                maintenance=checks, market=dict(status=market["status"], receipts=len(market["receipts"]),
                    dates=market["nav_dates"], field=s.row["field"], evidence_receipt=receipt,
                    repeat_requests=market["repeat_requests"]),
                rating=assessed, comparison=comparison, periods=periods, approved=False,
                positive=positive(scope, assessed))


def test_same_fund_pipeline_preserves_blocked_and_positive_samples(linked):
    collected = collect(linked)
    assert not collected["approved"] and collected["maintenance"]["scope"] == collected["binding"]
    assert len(collected["periods"]) == 4 and all(not v["official"] for v in collected["periods"].values())
    assert collected["comparison"]["decision"]["status"] == "FULL_REQUIRED"
    complete = collected["positive"]
    assert complete["packet_hash"] == digest({k: v for k, v in complete.items() if k != "packet_hash"})
    assert complete["binding"] == collected["binding"] and complete["formal_count"] == 4
    assert complete["production_accepted"] == 0 and complete["fixture_only"]
    assert complete["rating"]["public"] == linked.reports["rating"]["value"]
    with pytest.raises(ValueError, match="READBACK_BATCH"):
        impact.readback(complete["data"], [], job_id="another")
