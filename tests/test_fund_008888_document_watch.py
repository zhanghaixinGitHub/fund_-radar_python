"""只使用隔离账户和样本。目录、授权状态、原件回读和换季均不访问外部服务。"""

import json
from datetime import datetime, timedelta
from functools import partial
from unittest.mock import Mock

import pytest
from app.services import fund_008888_document_content as content
from app.services import fund_008888_document_ledger as ledger
from app.services import fund_008888_document_watch as watch
from app.services import simulation_recovery as recovery
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import read

OWNER = digest("隔离账户")
AT = datetime(2027, 1, 23, 7, 1, tzinfo=ZONE)
STOCKS = [f"60000{i}.SH" for i in range(10)]
NEXT = [*STOCKS[1:], "600010.SH"]
BASE = dict(as_of="2026-09-30", top10=[dict(code=c) for c in STOCKS])
GROUP = "EASTMONEY_STOCK:" + STOCKS[1]
VERIFY_SAVED = content.verify_saved


def row(key="1", *, group=GROUP, kind="NOTICE", period=None, **extra):
    source, entity = group.split(":")
    return dict(dict(doc_id=key, entity=entity, source=source, published_on="2027-01-22", published_at=None,
                     title="测试公告", url="https://example.org/test", version=None, revision=False, kind=kind,
                     period=period, evidence_eligible=False), **extra)


def report(code, key=None, **kwargs):
    return row(key or code, group="EASTMONEY_FUND:" + code, kind="FUND_REPORT", period="2026-12-31", **kwargs)


def original(item, **kwargs):
    code = item["entity"]
    facts = {k: item[k] for k in ("doc_id", "entity", "kind", "period", "published_on")}
    if item["kind"] == "FUND_REPORT":
        facts.update(target="159995", target_fund_pct="90", full_disclosure=False,
                     holdings=[dict(stockCode=s, stockName="公司" + s, weightPct="0.2" if code == "008888" else "5")
                               for s in NEXT])
    return dict(status="VERIFIED", facts=facts, receipt=dict(sha256=digest(item), received_at=AT.isoformat()))


class Fixture:
    def __init__(self, root):
        self.root = root
        self.at = AT
        self.rows = {GROUP: [row()]}
        self.scans = []
        self.bad = {}
        self.permissions = Mock(return_value="grant")
        self.permissions.version = "1"
        self.process = Mock(side_effect=original)
        self.options = dict(home=root, clock=lambda: self.at, owner_check=lambda: OWNER, storage=lambda: None,
                            permissions=lambda who: self.permissions, baseline=lambda at: BASE, discover=self.scan,
                            process=self.process, verify=lambda *a, **k: True)

    def scan(self, symbols, *, only, anchors, guard, deadline):
        self.scans.append((symbols, only, anchors))
        for name in only:
            guard()
            err = self.bad.get(name)
            yield dict(group=name, page=1, rows=[] if err else self.rows.get(name, []), more=False,
                       coverage="UNVERIFIED" if err else "ANCHOR_FOUND", status=err or "OK")

    def run(self, minutes=0, **options):
        self.at += timedelta(minutes=minutes)
        return watch.run(**dict(self.options, **options))

    def state(self):
        return read(self.root / OWNER / "ledger.json")

    def daily(self):
        return read(self.root / OWNER / "daily" / (str(watch._timing(self.at)[1].date()) + ".json"))


@pytest.fixture
def case(tmp_path, monkeypatch):
    x = Fixture(tmp_path)
    monkeypatch.setattr(watch, "HOME", tmp_path)
    monkeypatch.setattr(watch, "_owner", lambda: OWNER)
    monkeypatch.setattr(watch, "_permits", lambda *a: x.permissions)
    monkeypatch.setattr(content, "verify_saved", lambda *a, **kw: True)
    return x


def test_no_position_stopped_login_and_reserved_windows(case, tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "PROJECT", tmp_path)
    monkeypatch.delenv("FUND_RECOVERY_LOGON", raising=False)
    assert watch.after_recovery() is None
    monkeypatch.setenv("FUND_RECOVERY_LOGON", "123")
    path = tmp_path / ".local-runs/workspace-runtime/recovery-manual-stop.txt"
    path.parent.mkdir(parents=True)
    path.write_text("123", encoding="utf-8")
    assert watch.after_recovery() is None
    assert case.run(owner_check=lambda: None)["status"] == "NO_POSITION"
    for h, m in [(0, 23), (1, 33), (16, 59), (17, 4)]:
        assert case.run(clock=lambda h=h, m=m: AT.replace(hour=h, minute=m))["status"] == "RESERVED"
    assert not case.scans


def test_cold_start_weekend_deferred_grant_and_same_version(case):
    case.rows[GROUP] += [row("old", published_on="2023-01-01"), row("future", published_on="2027-04-01")]
    case.permissions.return_value = None
    summary = case.run()
    assert (summary["processed"], summary["pending"], case.daily()["new"]) == (0, 1, 0)
    assert case.daily()["items"][0]["status"] == "RESTRICTED"
    assert case.run(5)["status"] == "NOT_DUE" and len(case.scans) == 1
    case.permissions.return_value = "new grant"
    case.permissions.version = "2"
    assert case.run(610)["processed"] == 1
    assert case.run(120)["processed"] == 0
    assert case.process.call_count == 1 and len(case.state()["entries"]) == 1
    assert len(list((case.root / OWNER / "changes").glob("*.json"))) == 2
    assert not case.daily()["evidence_eligible"]


def test_anchor_failed_group_and_retry_only_one(case):
    case.run()
    case.bad[GROUP] = "ERROR"
    assert case.run(610)["gaps"] == 1
    assert case.state()["sources"][GROUP]["anchors"] == ["1"]
    assert case.run(29)["status"] == "NOT_DUE"
    case.bad.clear()
    case.rows[GROUP].insert(0, row("2"))
    assert case.run(1)["gaps"] == 0
    assert case.scans[-1][1:] == ([GROUP], {GROUP: ["1"]})
    assert case.daily()["new"] == 1 and case.process.call_count == 2


def test_conflicting_title_does_not_reuse_old_original(case):
    case.run()
    case.rows[GROUP] = [row(title="同编号新标题")]
    assert case.run(610)["processed"] == 0
    assert case.daily()["revised"] == 1
    assert case.daily()["items"][0]["reason"] == "VERSION_UNCONFIRMED"
    case.rows[GROUP] = [row(title="同编号新标题", version="2")]
    assert case.run(120)["processed"] == 1


def test_budget_and_limited_retries(case):
    case.rows[GROUP] = [row(str(i)) for i in range(9)]
    case.process.side_effect = TimeoutError()
    assert case.run()["processed"] == 6
    assert case.run(5)["processed"] == 3
    assert case.run(25)["processed"] == 6
    assert case.run(5)["processed"] == 3
    assert case.run(610)["processed"] == 0
    assert {e["attempts"] for e in case.state()["entries"].values()} == {2}


def test_late_publication_recheck_and_next_cutoff(case):
    case.process.side_effect = [dict(status="DOWNLOADED", receipt={"sha256": "hash"}), original(row())]
    assert case.run()["pending"] == 1
    assert case.run(610)["processed"] == 0
    assert case.run(830)["processed"] == 1
    assert case.daily()["verified"] == 1 and case.daily()["new"] == 0
    assert len(list((case.root / OWNER / "daily").glob("*.json"))) == 2


@pytest.mark.parametrize("failure", ["account", "storage", "manual"])
def test_scope_guard_preserves_old_snapshot(case, failure):
    case.run()
    before = case.state()
    opts = {"account": dict(owner_check=Mock(side_effect=[OWNER, None])),
            "storage": dict(storage=Mock(side_effect=[None, recovery.StorageStop()])),
            "manual": dict(enabled=lambda: False)}
    with pytest.raises((recovery.ScopeChanged, recovery.StorageStop)):
        case.run(610, **opts[failure])
    assert before == case.state()


def test_pair_required_then_new_roster_and_original_rechecked(case, monkeypatch):
    case.rows["EASTMONEY_FUND:008888"] = [report("008888")]
    case.run()
    assert case.daily()["portfolio"]["status"] == "PAIR_PENDING" and case.state()["book"] == BASE
    case.rows["EASTMONEY_FUND:159995"] = [report("159995")]
    case.run(610)
    assert case.daily()["portfolio"]["changed"] and case.daily()["portfolio"]["period"] == "2026-12-31"
    assert case.run(5)["gaps"] == 0
    assert case.scans[-1][1] == ["EASTMONEY_STOCK:" + NEXT[-1]]
    assert watch.active_book(case.at) is None
    at = AT.replace(hour=17) + timedelta(days=1)
    book = watch.active_book(at)
    assert [r["code"] for r in book["top10"]] == NEXT
    assert watch.as_portfolio(book, at)["coverage_pct"] == book["covered_pct"]
    monkeypatch.setattr(content, "verify_saved", lambda *a, **kw: False)
    with pytest.raises(ValueError, match="BOOK_REVIEW"):
        watch.active_book(at)


def test_cancel_pending_correction_without_rewriting_old_history(case):
    for code in ledger.FUNDS:
        case.rows["EASTMONEY_FUND:" + code] = [report(code)]
    case.run()
    assert watch.active_book(AT) is None
    assert watch.active_book(AT.replace(hour=17))["as_of"] == "2026-12-31"
    case.at = AT.replace(hour=19)
    case.rows["EASTMONEY_FUND:008888"].insert(0, report("008888", "v2", published_on="2027-01-23", revision=True))
    case.run()
    assert case.daily()["portfolio"]["status"] == "CURRENT"
    case.rows["EASTMONEY_FUND:008888"].insert(0, report("008888", "v3", published_on="2027-01-23", revision=True))
    case.run(180)
    assert case.daily()["portfolio"]["status"] == "PAIR_PENDING"
    at = case.at.replace(hour=17) + timedelta(days=1)
    assert watch.active_book(at)["reports"]["008888"]["version"] == digest(report("008888"))
    assert case.state()["book"] == watch.active_book(at)


def test_latest_values_restated_single_quarter_and_stale_blocked():
    from app.services.fund_008888_operations_watch import FLOW_ROWS

    entries = {}
    def add(key, period, amount, previous, revision=False, status="VERIFIED"):
        r = row(key, kind="COMPANY_REPORT", period=period, revision=revision,
                published_on="2027-01-23" if revision else "2027-01-22")
        result = original(r)
        result["facts"]["flows"] = {k: dict(current_cny=str(amount), previous_cny=str(previous), page=1)
                                   for k in FLOW_ROWS}
        entries[key] = dict(row=r, status=status, result=result)
    add("old", "2025-12-31", 100, 90)
    add("h1", "2026-06-30", 50, 20)
    add("q3", "2026-09-30", 80, 30)
    state = dict(entries=entries, derived={"untouched": 123})
    def calc():
        ledger.recalculate(state, entries, lambda e: True)
        assert state["derived"]["untouched"] == 123
        return state["derived"][STOCKS[1]]["financials"]
    assert calc()["trailing_profit_cny"] == "150"
    assert calc()["quarter"]["flows"]["netProfit"]["current_cny"] == "30"
    add("corrected", "2026-09-30", 83, 30, revision=True)
    assert calc()["quarter"]["flows"]["netProfit"]["current_cny"] == "33"
    add("latest", "2026-12-31", 120, 100, status="RESTRICTED")
    assert calc() == {}


def test_pending_correction_stops_only_affected_company(case):
    case.rows[GROUP] = [row(kind="COMPANY_REPORT", period="2026-12-31")]
    case.permissions.return_value = None
    case.run()
    ctx = dict(owner_hash=OWNER, weights=dict.fromkeys(STOCKS))
    assert watch.alerts_for(ctx, AT)[0]["code"] == STOCKS[1]
    assert watch.alerts_for(ctx, AT.replace(hour=0, minute=30)) == []
    assert watch.alerts_for(dict(ctx, owner_hash=digest("other")), AT) == []


def test_catalog_version_of_policy_notice_never_suppresses_actual_report_alerts():
    title = "兆易创新:兆易创新关于统一采用中国企业会计准则编制财务报告及境外审计机构辞任的公告"
    rows = [
        row("notice", kind="COMPANY_REPORT", title=title),
        row("marked", kind="COMPANY_REPORT", title=title, revision=True),
        row("dated", kind="COMPANY_REPORT", title=title, period="2026-09-30"),
        row("q3", kind="COMPANY_REPORT", title="第三季度报告修订公告", revision=True),
        row("drift", kind="COMPANY_REPORT", title="财务报告"),
    ]
    state = dict(base=BASE, entries={r["doc_id"]: dict(row=r, previous=digest("older")) for r in rows})
    before = digest(state)
    alerts = list(watch._alerts(state, STOCKS))
    assert {item["id"] for item in alerts} == {"marked", "dated", "q3", "drift"}
    assert digest(state) == before


def test_partial_coverage_never_moves_previous_anchor():
    state = dict(entries={}, sources={GROUP: dict(anchors=["old"])})
    for page in (1, 2):
        ledger.observe(state, dict(group=GROUP, page=page, rows=[row(str(page))], more=page == 1,
                                   status="PARTIAL", coverage="ANCHOR_MISSING"), AT, {})
    assert state["sources"][GROUP]["anchors"] == ["old"]
    assert "complete_at" not in state["sources"][GROUP]


@pytest.mark.parametrize("failure,exit_code", [(None, 0), (TimeoutError, 0), (ValueError, 0),
                                               (OSError, 3), (recovery.StorageStop, 3)])
def test_account_lock_finishes_first_and_storage_stop_wins(case, monkeypatch, capsys, failure, exit_code):
    from app.commands import simulation_recovery as command
    from app.services import fund_daily_resource_watch as resources

    events = []
    monkeypatch.setattr(recovery, "run_cycle", lambda: events.append("account") or dict(as_of="now", market={}))
    monkeypatch.setattr(resources, "after_recovery", lambda: events.append("resource"))
    monkeypatch.setenv("FUND_RECOVERY_LOGON", "9999")
    monkeypatch.setattr(watch, "PROJECT", case.root)
    def check(*, enabled):
        assert enabled()
        events.append("documents")
        if failure:
            raise failure("private details")
        return dict(status="CHECKED")
    monkeypatch.setattr(watch, "run", check)
    assert command.main(["--apply"]) == exit_code
    assert events == ["account", "resource", "documents"]
    assert "private details" not in capsys.readouterr().out


def test_disclosed_scope_round_trip_after_rotation(case):
    from app.services import fund_008888_daily_scope as scope

    for code in ledger.FUNDS:
        case.rows["EASTMONEY_FUND:" + code] = [report(code)]
    case.run()
    cutoff = AT.replace(hour=0, minute=30) + timedelta(days=1)
    profile = dict(name="华夏国证半导体芯片ETF联接C", target_funds=["159995"],
                   market_references={scope.quotes.TARGET: scope.quotes.URL})
    packet = scope._verified(profile, cutoff)
    assert packet["as_of"] == "2026-12-31" and [s["security"] for s in packet["watch"]] == NEXT
    assert packet["reports"]["159995"]["id"] == digest(report("159995"))


def test_directory_to_shared_body_and_change_summary(case, monkeypatch):
    from app.services import fund_008888_document_catalog as catalog
    from tests.test_fund_008888_document_catalog import _stock
    from tests.test_fund_008888_document_content import ORDER_BODY, _raw

    symbol = STOCKS[1][:6]
    doc = _stock(symbol)
    doc["data"]["list"][0].update(title="关于收到设备订单的公告", notice_date="2027-01-22",
                                  display_time="2027-01-21 19:10:00:000")
    one, = catalog._parse(json.dumps(doc).encode(), source="EASTMONEY_STOCK", key=STOCKS[1], page=1, meta={})
    case.rows[GROUP] = [one]
    raw = _raw(one, ORDER_BODY.replace("688498", symbol))
    download = Mock(return_value=raw)
    monkeypatch.setattr(content.store, "ROOT", case.root / "originals")
    monkeypatch.setattr(content.store, "now", lambda: case.at)
    monkeypatch.setattr(content, "_get", lambda *_: pytest.fail("unexpected network"))
    # 保留原读取与比对代码，仅替换网络传输和测试账户许可。
    case.options.update(process=partial(content.process, download=download), verify=VERIFY_SAVED)
    assert case.run()["processed"] == 1
    assert case.daily()["items"][0]["impact"] == "已核环节 收到订单、交付"
    assert case.run(610)["processed"] == 0
    assert download.call_count == 1
    assert len(list((case.root / "originals/raw").glob("*.json"))) == 1


def test_policy_scope_and_stale_items_do_not_trigger_bulk_download(case):
    case.rows.clear()
    policy = dict(group="GOV:gov", entity="POLICY", section="gov", kind="POLICY")
    case.rows["GOV:gov"] = [row("a", **policy, title="集成电路新规"), row("b", **policy, title="农业补贴"),
                            row("c", **policy, title="半导体政策", published_on="2025-01-01")]
    case.run()
    assert [x["row"]["doc_id"] for x in case.state()["entries"].values()] == ["a"]
    assert case.run(610)["processed"] == 0


@pytest.mark.parametrize(("quarter", "complete", "period"), [
    ("2026年第二季度报告", "2026年中期报告", "2026-06-30"),
    ("2026年第四季度报告", "2026年年度报告", "2026-12-31")
])
def test_same_end_date_requires_same_report_type_and_no_unresolved_revision(quarter, complete, period):
    def entry(code, title, day):
        r = dict(report(code, title=title, published_on=day), period=period)
        return dict(row=r, status="VERIFIED", result=original(r))
    q = entry("008888", quarter, "2027-01-20")
    full = entry("008888", complete, "2027-03-20")
    assert ledger.latest_report([q, full]) == full
    with pytest.raises(ValueError, match="REPORT_PERIOD_OR_TARGET"):
        ledger.combine({"008888": full, "159995": entry("159995", quarter, "2027-01-20")})
    corrected = entry("008888", quarter + "更正公告", "2027-03-30")
    assert ledger.latest_report([q, full, corrected]) is None


def test_full_portfolio_preserves_decimals_without_expanding_market_scope():
    pair = {}
    for code in ledger.FUNDS:
        r = report(code, title="2026年年度报告")
        result = original(r)
        result["facts"]["full_disclosure"] = True
        pair[code] = dict(row=r, result=result, status="VERIFIED")
    direct = pair["008888"]["result"]["facts"]["holdings"]
    direct[0]["weightPct"] = "0.200000000000000018"
    direct.append(dict(stockName="其他股票", stockCode="830001.BJ", weightPct="0.0001"))
    book = ledger.combine(pair)
    portfolio = watch.as_portfolio(book, AT)
    assert [h["security"] for h in portfolio["watch"]] == NEXT
    assert portfolio["watch"][0]["combined_pct"] == "4.700000000000000018"
    direct[-1]["weightPct"] = "5"
    with pytest.raises(ValueError, match="UNSUPPORTED_TOP10_MARKET"):
        ledger.combine(pair)
