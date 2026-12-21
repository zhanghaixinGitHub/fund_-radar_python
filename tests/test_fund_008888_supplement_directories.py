"""目录筛选只做定位，不传原文、数值、作者或链接，不把目录改成正式证据。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from app.services import fund_008888_supplement_directories as dirs
from app.services.direction_1d_protocol import canonical

AT = datetime.fromisoformat("2026-12-21T00:30:00+08:00")
END = AT + timedelta(minutes=4)
SYMBOL = "688256"
WATCH = {SYMBOL: dict(symbol=SYMBOL, name="测试公司", quote_id="1." + SYMBOL, security=SYMBOL + ".SH")}


def _sample(group, url, rows):
    return dict(rows=rows, group=group, status="SAMPLE", observed_at=END.isoformat(), response_sha256="a" * 64,
                timing_counts={}, excluded_ids=[], url=url)


def _report(number, published, earnings, **kwargs):
    article = "AP" + str(number).zfill(14)
    return dict(dict(article_id=article, symbol=SYMBOL, published_date=published, timing="CANDIDATE",
                     institution="机构甲", authors="不应回传的作者姓名", institution_id="12345678",
                     eps_by_year={"2027": earnings}, url=f"https://data.eastmoney.com/report/info/{article}.html"),
                **kwargs)


def _reports(*rows):
    return {"report_" + SYMBOL: _sample("research", dirs.events.report_url(SYMBOL, AT, False), list(rows))}


def test_research_same_stock_institution_year_and_day_resolution():
    old = _report(1, "2026-11-01", "10.05399")
    new = _report(2, "2026-12-04", "11.097738")
    other = _report(3, "2026-11-10", "9", institution_id="45678")
    previous_year = _report(4, "2026-11-12", "7", eps_by_year={"2026": "1"})
    samples = _reports(old, old, new, other, previous_year, _report(5, "2026-12-21", "100"),
                       _report(6, "2026-12-01", "3", authors=""), _report(7, "2026-12-01", "3", symbol="002371"))
    result = dirs._research(samples, AT, WATCH)
    assert result["stock_reports"] == 4 and result["duplicates"] == 1
    assert result["comparable_groups"] == result["changed_candidates"] == 1
    assert result["by_symbol"] == {SYMBOL: 1} and not result["confirmed_revision"]
    assert not any(x in canonical(result) for x in ["姓名", "机构甲", "https", "11.097738", "12345678"])


@pytest.mark.parametrize("issue", ["same_day", "org_mismatch", "same_id", "excluded_id", "float", "changed_source"])
def test_research_conflicts_and_incomplete_data_do_not_yield_pairs(issue):
    a, b = _report(1, "2026-11-01", "1"), _report(2, "2026-12-04", "2")
    samples = _reports(a, b)
    item = samples["report_" + SYMBOL]
    if issue == "same_day":
        item["rows"].append(_report(3, "2026-12-04", "3"))
    if issue == "org_mismatch":
        b["institution"] = "另一家机构"
    if issue == "same_id":
        item["rows"].append(dict(b, eps_by_year={"2027": "3"}))
    if issue == "excluded_id":
        item["excluded_ids"].append(b["article_id"])
    if issue == "float":
        a["eps_by_year"]["2027"] = "NaN"
    if issue == "changed_source":
        item["url"] = dirs.events.report_url("002371", AT, False)
    result = dirs._research(samples, AT, WATCH)
    assert result["comparable_groups"] == result["changed_candidates"] == 0


def _event(num, published, **kwargs):
    doc_id = "2026-" + str(num).zfill(5)
    url = f"https://www.federalregister.gov/documents/{published.replace('-', '/')}/{doc_id}/sample"
    return dict(dict(document_id=doc_id, url=url, agency="BIS", kind="Rule", title_hint="semiconductors",
                     published_date=published, effective_on=None, timing="CANDIDATE"), **kwargs)


def test_policy_local_publication_day_is_distinct_from_effective_date_and_scope():
    rows = [_event(1, "2026-12-20"), _event(2, "2026-12-16", effective_on="2027-01-01"),
            _event(3, "2026-12-16", effective_on="2026-12-19"), _event(4, "2026-12-16", agency="other"),
            _event(5, "2026-12-10"), _event(5, "2026-12-10"), _event(6, "2026-12-11"),
            _event(6, "2026-12-11", kind="Notice")]
    result = dirs._policy({"bis": _sample("policy", dirs.events.BIS, rows)}, AT)
    assert result["duplicates"] == result["conflicts"] == 1
    assert result["bis"] == dict(invalid_identity=1, published_candidates=3, rules=3, topic_hits=3,
                                 date_elapsed=1, date_pending=1, time_pending=1, effective_unknown=1)
    assert not result["applicability_verified"]


def _article(num, site, title, when):
    identifier = str(num).zfill(16) + ".html"
    host = "finance" if site == "finance" else "fund"
    row = dict(directory=site, title_hint=title, published_at=when, url=f"https://{host}.eastmoney.com/a/{identifier}")
    return dict(key="eastmoney:" + identifier, occurrences=[row])


def test_reposts_reject_conflicting_or_late_times_and_distinguish_sector_from_stock():
    when = "2026-12-18T09:10:00+08:00"
    one = _article(1, "finance", "测试公司", when)
    copy = _article(1, "headlines", "测试公司", when)
    other = _article(2, "headlines", "半导体", when)
    conflict = _article(3, "headlines", "芯片", when)
    late = _article(3, "finance", "芯片", "2026-12-21T09:10:00+08:00")
    pending = _article(4, "finance", "芯片", None)
    excluded = _article(5, "headlines", "芯片", when)
    data = dict(candidates=[one, copy, other, conflict, late, excluded], time_pending=[pending],
                excluded_late=[excluded["key"]], details=dict(samples={}))
    result, _ = dirs._articles(data, AT, WATCH, {"headlines", "finance"})
    assert result["holding_links"] == result["duplicate_links"] == result["topic_only"] == 1
    assert result["matched_symbols"] == [SYMBOL] and result["time_pending"] == result["conflicting_links"] == 2
    assert not result["original_verified"]


def test_community_keeps_unknown_times_and_access_stops():
    board = dict(board="of008888", author_verified=False, publication="UNKNOWN", timing="TIME_PENDING",
                 heat="NO_COMPARABLE_BASELINE", counts={"基金吧": 2}, filtered=dict(other_board=3, promotion=4))
    blocked = dict(group="discussion", status="ACCESS_STOPPED", url="https://guba.eastmoney.com/list,688256.html")
    samples = dict(community_008888=_sample("discussion", dirs.public.SOURCES["008888"], [board]),
                   community_159995=_sample("discussion", dirs.public.SOURCES["159995"], [board]), board_688256=blocked)
    result = dirs._discussion(samples, WATCH)
    assert result["boards"] == 1 and result["removed"] == dict(other_board=3, promotion=4)
    assert result["status"] == dict(ACCESS_STOPPED=1, time_pending=2) and not result["sentiment_verified"]
    board["filtered"]["personal"] = 1
    with pytest.raises(ValueError, match="COMMUNITY_COUNTS"):
        dirs._discussion(samples, WATCH)


@pytest.fixture
def bound(monkeypatch, tmp_path):
    watch = [dict(symbol=str(688000 + i), security=f"{688000 + i}.SH", quote_id=f"1.{688000 + i}", name="公司")
             for i in range(9)] + list(WATCH.values())
    portfolio = dict(watch=watch, reports={}, basis="DISCLOSED_ONLY", coverage_pct=80, target_fund_pct=90)
    samples = _reports(_report(1, "2026-12-17", "1"), _report(2, "2026-12-18", "1.0"))
    details = dict(portfolio=portfolio, samples=samples, sample_only=True, evidence_eligible=False)
    doc = dict(identity="one", fund_code="008888", cutoff=AT.isoformat(), observed_at=END.isoformat(),
               evidence_eligible=False, details=details, sources=[], candidates=[], time_pending=[], excluded_late=[])
    tab = {"run.json": "one", "discovery.json": doc, "fund-profiles.json": {"008888": {"market_portfolio": portfolio}}}
    monkeypatch.setattr(dirs.local, "identity", lambda state: state)
    monkeypatch.setattr(dirs, "scope_of", lambda state: SimpleNamespace(fund_code="008888", cutoff=AT.isoformat()))
    monkeypatch.setattr(dirs, "_holdings", lambda *args: None)
    for mod in (dirs.local, dirs):
        monkeypatch.setattr(mod, "read", lambda path: tab[path.name])
    return doc, lambda: dirs.review(tmp_path, AT, END)


@pytest.mark.parametrize("issue", ["identity", "future", "profile", "eligible", "clock", "sample"])
def test_review_recomputes_identity_timestamp_and_profile_before_use(bound, issue):
    doc, run = bound
    result = run()
    assert set(result) == {"discovery_research"}
    row = result["discovery_research"]
    assert row["comparable_groups"] == 1 and row["changed_candidates"] == 0 and not row["evidence_eligible"]
    if issue == "identity":
        doc["identity"] = "two"
    elif issue == "future":
        doc["observed_at"] = (END + timedelta(seconds=1)).isoformat()
    elif issue == "clock":
        doc["observed_at"] = (END - timedelta(seconds=1)).isoformat()
    elif issue == "sample":
        doc["details"]["sample_only"] = False
    elif issue == "profile":
        doc["details"]["portfolio"] = dict(doc["details"]["portfolio"], coverage_pct=77)
    elif issue == "eligible":
        doc["evidence_eligible"] = True
    assert run() == {}
