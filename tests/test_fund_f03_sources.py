"""T10 按字段选源。隔离索引、真实回读逻辑与模拟供应商，不访问外网和正式库。"""

import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_evidence_index as index
from app.services import fund_exposure_quotes, material_file_access
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_quotes import FIELDS
from app.services.fund_f03_sources import (
    FieldSources,
    Route,
    Unavailable,
    index_route,
    parse_market,
    read_announcements,
    verify_indexed,
)

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, DAY, DOMAIN, SYMBOL, _raw, _task
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import trial as trial

SCOPE = index.Scope(digest("owner"), CODE, "job-" + CODE, CUTOFF)
AT = datetime.fromisoformat(CUTOFF)


def _allow(*args):
    return True


def _row(value=101):
    return dict(fund_code=CODE, field=_task()["field"], required_date=DAY, status="REUSED_VERIFIED", price=value,
                evidence_index_ref={"receipt_id": digest("receipt"), "fact_version_id": digest(value)})


def _route(name="PRIMARY", *, origin=None, lookup=None, permit=_allow, fetch=None):
    return Route(name, origin or name, permit, lookup or (lambda *_: _row()), fetch)


def _sources(*routes, task=None, verify=None, budget=None):
    return FieldSources(scope=SCOPE, routes={(task or _task())["field"]: routes},
                        verify=verify or (lambda scope, task, route, row: row["price"]),
                        budget=budget or (lambda: None), clock=lambda: CHECKED)


def _fail(reason):
    def raise_error(*args):
        raise reason if isinstance(reason, Exception) else Unavailable(reason)

    return raise_error


def _run(*routes):
    return _sources(*routes).consume(_task(), scope=SCOPE)


def test_primary_and_independent_backup_must_agree():
    primary = _route()
    backup = _route("BACKUP")
    ok = _run(primary, backup)
    assert ok["observations"]["route"] == "PRIMARY" and ok["observations"]["independent_sources"] == 2
    assert _run(primary, _route("MIRROR", origin="PRIMARY"))["observations"]["independent_sources"] == 1
    conflict = _run(primary, replace(backup, lookup=lambda *_: _row(102)))
    assert conflict["status"] == "MISMATCH" and conflict["observations"]["isolated"] is True
    assert "price" not in conflict and conflict["observations"]["reason"] == "CONFLICT"


@pytest.mark.parametrize(("reason", "status"), [
    ("DENIED", "ACCESS_REQUIRED"), ("NO_PERMISSION", "ACCESS_REQUIRED"), ("EXPIRED", "ACCESS_REQUIRED"),
    ("NETWORK_ERROR", "TEMPORARY_FAILURE"), ("TRUNCATED", "TEMPORARY_FAILURE"),
    ("RATE_LIMITED", "TEMPORARY_FAILURE"), ("LATE", "REVIEW_REQUIRED"), ("WRONG_SHARE", "REVIEW_REQUIRED"),
    ("WRONG_BASIS", "REVIEW_REQUIRED"), ("UNIMPLEMENTED", "REVIEW_REQUIRED"), ("EMPTY", "REVIEW_REQUIRED"),
    ("PROGRAM_ERROR", "REVIEW_REQUIRED"), ("UNKNOWN", "REVIEW_REQUIRED"),
])
def test_failure_is_visible_and_an_independent_verified_backup_can_recover(reason, status):
    primary = _route(lookup=_fail(reason))
    assert _run(primary)["status"] == status
    result = _run(primary, _route("BACKUP"))
    assert result["observations"]["route"] == "BACKUP"
    assert result["observations"]["source_checks"][0]["reason"] == reason
    assert _run(primary, _route("MIRROR", origin="PRIMARY"))["status"] == "REVIEW_REQUIRED"


@pytest.mark.parametrize("reason", ["NOT_PUBLISHED", "SUSPENDED", "CONFLICT", "VERSION_CHANGED", "AMBIGUOUS"])
def test_conflict_wait_and_suspension_stop_before_any_backup(reason):
    result = _run(_route(lookup=_fail(reason)), _route("BACKUP", lookup=lambda *_: pytest.fail("unexpected backup")))
    assert result["observations"]["reason"] == reason and "evidence_index_ref" not in result


def test_permission_and_budget_precede_read_or_fetch():
    calls = []
    route = _route(lookup=lambda *_: calls.append("lookup"), fetch=lambda *_: calls.append("fetch"),
                   permit=lambda *_: False)
    assert _run(route)["status"] == "ACCESS_REQUIRED" and calls == []
    route = replace(route, permit=lambda scope, task, op: op == "lookup")
    assert _run(route)["status"] == "ACCESS_REQUIRED" and calls == ["lookup"]
    with pytest.raises(TimeoutError):
        _sources(route, budget=_fail(TimeoutError())).consume(_task(), scope=SCOPE)
    assert calls == ["lookup"]


def test_budget_failure_after_fetch_stops_before_replay_or_backup():
    calls = []

    def budget():
        if "fetch" in calls:
            raise TimeoutError("budget")

    primary = _route(lookup=lambda *_: calls.append("lookup"), fetch=lambda *_: calls.append("fetch"))
    backup = _route("BACKUP", lookup=lambda *_: None, fetch=lambda *_: pytest.fail("unexpected backup"))
    with pytest.raises(TimeoutError, match="budget"):
        _sources(primary, backup, budget=budget).consume(_task(), scope=SCOPE)
    assert calls == ["lookup", "lookup", "fetch"]


def test_unknown_program_error_is_sanitized_and_storage_errors_are_not_reclassified():
    result = _run(_route(lookup=_fail(ValueError("secret provider response"))))
    assert result["observations"]["reason"] == "PROGRAM_ERROR" and "secret" not in str(result)
    assert _run(_route(lookup=_fail(TimeoutError())))["status"] == "TEMPORARY_FAILURE"
    with pytest.raises(OSError, match="storage"):
        _run(_route(lookup=_fail(OSError("storage"))))


def test_foreign_scope_is_rejected_before_route_and_identity_rechecked():
    sources = _sources(_route(lookup=lambda *_: pytest.fail("unexpected read")))
    assert sources.supports(CODE, _task()["field"]) and not sources.supports("008888", _task()["field"])
    for scope in (replace(SCOPE, owner_hash=digest("other")), replace(SCOPE, fund_code="008888"),
                  replace(SCOPE, batch_id="other"), replace(SCOPE, cutoff=CHECKED)):
        with pytest.raises(Unavailable, match="WRONG_SHARE"):
            sources.consume(_task(), scope=scope)
    with pytest.raises(Unavailable, match="WRONG_SHARE"):
        sources.consume(dict(_task(), information_cutoff=CHECKED), scope=SCOPE)
    assert sources.consume(_task(symbol="000905.SH"), scope=SCOPE)["observations"]["reason"] == "UNIMPLEMENTED"
    with pytest.raises(Unavailable, match="WRONG_BASIS"):
        _sources(_route(), _route())


def test_fetch_once_recheck_each_time_and_do_not_ignore_existing_backup():
    pulled, verified = [], []
    primary = _route(lookup=lambda *_: _row() if pulled else None, fetch=lambda *_: pulled.append("fetch"))
    assert _run(primary, _route("BACKUP"))["observations"]["route"] == "BACKUP" and not pulled

    def verify(scope, task, route, row):
        verified.append(row["price"])
        return row["price"]

    sources = _sources(primary, verify=verify)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: sources.consume(_task(), scope=SCOPE), range(2)))
    assert pulled == ["fetch"] and verified == [101, 101]
    assert {r["observations"]["source_checks"][-1]["action"] for r in results} == {"lookup", "fetch"}
    pulled.clear()
    assert sources.consume(_task(), scope=SCOPE)["observations"]["reason"] == "EMPTY" and not pulled


@pytest.fixture
def routed(trial, monkeypatch):
    """复用 F02 的实际授权、查变和发布凭据。仅将取件替换为本地样本。"""
    s = trial
    s.requests, s.remembered, s.receipt_changes = [], [], {}
    monkeypatch.setattr(fund_exposure_quotes, "ROOT", s.path.parent)
    monkeypatch.setattr(material_file_access, "original_bytes", lambda path: path.read_bytes())

    def query(api, params, fields):
        s.requests.append((api, params, fields))
        raw = _raw(params["ts_code"])
        s.path.write_bytes(raw)
        checksum = sha256(raw).hexdigest()
        s.versions[checksum] = raw
        receipt = dict(api=api, params=params.copy(), fields=list(fields), file=s.path.name, sha256=checksum)
        receipt.update(s.receipt_changes)
        return json.loads(raw), receipt

    def remember(receipt):
        s.remembered.append(receipt)
        return digest(receipt)

    s.route = index_route(s.consumer, permit=_allow, provider=SimpleNamespace(query=query), remember=remember)
    s.verify = verify_indexed(s.store)
    s.source = lambda task: _sources(s.route, task=task, verify=s.verify)
    return s


def test_reuse_replay_and_revoked_authorization(routed):
    s = routed
    sources = s.source(_task())
    for _ in range(2):
        result = sources.consume(_task(), scope=s.scope)
        assert result["status"] == "REUSED_VERIFIED" and result["evidence_index_ref"]["receipt_id"] == s.receipt
    assert not s.requests and s.count() == 1
    s.grant["allowed"] = False
    assert sources.consume(_task(), scope=s.scope)["status"] == "ACCESS_REQUIRED"
    assert not s.requests


def test_only_a_missing_index_is_fetched_then_replayed(routed):
    s = routed
    symbol = "000905.SH"
    task = _task(symbol=symbol)
    index.add_relation(s.conn, domain=DOMAIN, subject="fund:" + CODE, related="index:" + symbol, kind="INDEX",
                       disclosed="2026-10-27T10:00:00+08:00", valid_from="2026-10-01", version=digest(symbol))
    first = s.source(task).consume(task, scope=s.scope)
    second = s.source(task).consume(task, scope=s.scope)
    assert first["status"] == second["status"] == "REUSED_VERIFIED"
    assert first["evidence_index_ref"] == second["evidence_index_ref"]
    assert s.requests == [("index_daily", {"ts_code": symbol, "trade_date": "20261215"}, list(FIELDS))]
    assert len(s.remembered) == 1 and s.count() == 2


@pytest.mark.parametrize("changes", [
    {"api": "other"}, {"params": {}}, {"fields": []}, {"file": "../foreign.json"}, {"sha256": "0" * 64},
])
def test_bad_provider_receipt_never_registers_the_download(routed, changes):
    s = routed
    s.receipt_changes.update(changes)
    task = _task(symbol="000905.SH")
    result = s.source(task).consume(task, scope=s.scope)
    assert result["status"] in {"REVIEW_REQUIRED", "MISMATCH"} and not s.remembered
    assert s.route.lookup(s.scope, task) is None


@pytest.mark.parametrize("change", ["fund", "field", "day", "sha", "price", "body", "receipt"])
def test_verification_replays_the_exact_row(routed, change):
    s = routed
    row = deepcopy(s.route.lookup(s.scope, _task()))
    if change == "price":
        row["observations"]["quote"]["close"] = 103
    elif change == "body":
        row["public_sources"][0]["body"] = "{}"
    elif change == "receipt":
        row["evidence_index_ref"]["receipt_id"] = digest("forged-receipt")
    else:
        row[{"fund": "fund_code", "field": "field", "day": "required_date", "sha": "evidence_sha256"}[change]] = "other"
    with pytest.raises(ValueError):
        s.verify(s.scope, _task(), s.route, row)


def _notice(entries, *, known=None, pages=(1,), last=1, total=1, body=b"002112 class C"):
    calls = []

    def validate(raw):
        if raw != b"002112 class C":
            raise Unavailable("WRONG_SHARE")

    def announcement(code, entry, *, validate):
        calls.append(entry["id"])
        validate(body)
        return body, {"sha256": sha256(body).hexdigest()}

    result = read_announcements(SimpleNamespace(announcement=announcement), CODE, entries, pages=pages, last=last,
                                total=total, known=known or (lambda _: None), validate=validate, guard=lambda: None)
    return result, calls


NOTICE = dict(id="doc-A", title="示例申购公告", published=DAY)


def test_notice_revision_exact_copy_and_share_applicability():
    rows, calls = _notice([NOTICE])
    assert calls == ["doc-A"] and not rows[0]["reused"]
    stored = {rows[0]["key"]: (b"002112 class C", {"sha256": rows[0]["ref"]})}
    reused, calls = _notice([NOTICE], known=stored.get)
    assert not calls and reused[0]["reused"]
    revised, calls = _notice([dict(NOTICE, revision=2)], known=stored.get)
    assert calls == ["doc-A"] and revised[0]["key"] != rows[0]["key"]
    with pytest.raises(Unavailable, match="WRONG_SHARE"):
        _notice([NOTICE], body=b"031931 class T")
    with pytest.raises(Unavailable, match="VERSION_CHANGED"):
        _notice([NOTICE], known=lambda _: (b"changed", {"sha256": rows[0]["ref"]}))
    with pytest.raises(Unavailable, match="WRONG_SHARE"):
        _notice([NOTICE], known=lambda _: (b"wrong", {"sha256": sha256(b"wrong").hexdigest()}))


def test_missing_or_duplicate_notice_page_is_rejected_before_download():
    with pytest.raises(Unavailable, match="TRUNCATED"):
        _notice([NOTICE], pages=(1, 3), last=3)
    with pytest.raises(Unavailable, match="TRUNCATED"):
        _notice([NOTICE, NOTICE], total=2)
    assert _notice([], total=0) == ([], [])


def market_data(*, date="20261215", more=False, kind="daily"):
    from app.integrations.fund_pilot_authorized import FIELDS as allowed

    fields = ["ts_code", "trade_date", *allowed[kind]]
    values = [SYMBOL, date, *range(1, len(allowed[kind]) + 1)]
    return dict(code=0, data=dict(has_more=more, fields=fields, items=[values]))


def _market(payload, session=DAY, kind="daily"):
    return parse_market(kind, canonical(payload).encode(), cutoff=AT, securities=[SYMBOL], session=session)


def test_authorized_daily_and_flow_normalize_their_own_units():
    assert _market(market_data()) == [dict(security=SYMBOL, trade_date=DAY, change_pct=1, amount_1000_cny=2,
                                           volume_lots=3)]
    flow = _market(market_data(kind="moneyflow"), kind="moneyflow")
    assert flow[0]["net_mf_amount_10k_cny"] == 1
    assert flow[0]["sell_elg_amount_10k_cny"] == 5


@pytest.mark.parametrize("change", ["more", "missing", "duplicate", "wrong_date", "future", "column", "bad_volume"])
def test_authorized_market_rows_are_complete_unique_and_already_published(change):
    payload = market_data(more=change == "more")
    data = payload["data"]
    if change == "missing":
        data["items"] = []
    elif change == "duplicate":
        data["items"] *= 2
    elif change in {"wrong_date", "future"}:
        data["items"][0][1] = "20261217"
    elif change == "column":
        data["fields"][1] = "ts_code"
    elif change == "bad_volume":
        data["items"][0][-1] = -1
    with pytest.raises(ValueError):
        _market(payload, "2026-12-17" if change == "future" else DAY)


def test_official_chip_index_cannot_be_replaced_by_a_proxy():
    timestamp = int(datetime.fromisoformat(DAY + "T15:00:00+08:00").timestamp() * 1000)
    raw = dict(data=dict(indexCode="980017", indexName="国证芯片", item=["timestamp", "close", "percent", "amount"],
                         data=[[timestamp, 120, 0.02, 500]]))
    assert parse_market("980017", canonical(raw).encode(), cutoff=AT)[0]["change_pct"] == 2
    raw["data"]["indexCode"] = "159995"
    with pytest.raises(ValueError, match="INDEX_IDENTITY"):
        parse_market("980017", canonical(raw).encode(), cutoff=AT)
