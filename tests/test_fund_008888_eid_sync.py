"""同一份额的信披净值与公告回执。隔离网络、登记与原件，保留收件和入库时间。"""

from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from app.integrations import fund_008888_eid_div as div
from app.integrations import fund_008888_eid_nav as nav
from app.services import fund_008888_eid as eid
from app.services import fund_008888_quotes as chip
from app.services import fund_daily_execution as execution
from app.services import fund_f03_nav as market
from app.services import fund_f03_nav_source as src
from app.services import fund_ready_index_precision as precision
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import blob

from test_fund_008888_eid_div import _pages, _payload, _raw, _row
from test_fund_008888_eid_nav import page, raw

DAY = date(2026, 12, 23)
AT = datetime.fromisoformat("2026-12-24T00:30:00+08:00")
SEEN = AT + timedelta(seconds=15)
OWNER = digest("account")
SOURCE = eid.SOURCE


@pytest.fixture
def local(tmp_path, monkeypatch):
    from app.services import fund_exposure_common as files

    monkeypatch.setattr(precision, "owner_id", lambda: "account")
    monkeypatch.setattr(chip, "_owner", lambda: OWNER)
    for mod in (src, eid, files):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    for mod in (src, eid, market):
        monkeypatch.setattr(mod, "now", lambda: SEEN)
    monkeypatch.setattr(eid, "HOME", tmp_path / "eid")
    sid, verified = uuid4(), AT - timedelta(days=2)
    row = SimpleNamespace(source_id=sid, source_code=SOURCE, source_kind=eid.KIND, enabled=True,
                          authorization_verified_at=verified, license_scope=eid._scope(OWNER, sid, verified),
                          rate_limit_per_minute=eid.RATE, retention_days=eid.DAYS, authorized_api_names=list(eid.APIS))
    # 授权核查用真实时钟，只替换测试例的校验时刻。
    from app.repositories import fund_sync

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return SEEN.astimezone(tz)

    monkeypatch.setattr(fund_sync, "datetime", Clock)
    row.authorization_verified_at = Clock.fromisoformat(verified.isoformat())
    grant = market._grant(row)
    assert grant
    state = SimpleNamespace(row=row, grant=grant, calls=[], docs=_pages(), nav=page([DAY]))
    state.before = market.Snapshot("008888.OF", {SOURCE: grant}, {SOURCE: sid}, [], (), None)

    def get(g, api, args):
        assert g == grant
        state.calls.append(api)
        if api == "fund_nav":
            assert nav.validate_params(args) == (DAY, DAY, 0)
            return raw(state.nav), 200, SEEN
        code, kind, *_ = div.validate_params(args)
        return _raw(_payload(state.docs[code, kind])), 200, SEEN

    state.pages = lambda: src.Pages(tmp_path / "proofs", AT, state.before.grants, get, lambda: None)
    state.collect = lambda: market._collect(state.before, state.pages(), [(DAY, DAY)], [DAY], "008888")
    return state


@pytest.mark.parametrize(("field", "value"), [
    ("source_id", uuid4()), ("source_kind", "OTHER"), ("enabled", False), ("retention_days", 999),
    ("rate_limit_per_minute", 100), ("authorized_api_names", ["fund_nav", "fund_div", "daily"]),
    ("license_scope", "PUBLIC"),
])
def test_revocation_and_wider_scope(local, field, value):
    setattr(local.row, field, value)
    assert not eid.valid(local.row) and market._grant(local.row) is None


def test_owner_and_old_grant_do_not_cross_cutoff(local, monkeypatch):
    monkeypatch.setattr(precision, "owner_id", lambda: "other")
    assert not eid.valid(local.row)
    pages = local.pages()
    pages.cutoff = AT - timedelta(days=3)
    with pytest.raises(src.SourceIssue, match="NO_PERMISSION"):
        eid.fetch_nav(pages, "008888.OF", DAY, DAY)
    with pytest.raises(src.SourceIssue, match="WRONG_SHARE"):
        eid.fetch_nav(pages, "008887.OF", DAY, DAY)
    assert not local.calls


def test_collect_replay_and_readback(local):
    item, stage, events = local.collect()
    assert [v.nav_date for v in stage[SOURCE]] == [DAY] and not events
    assert item["message"] == "DIVIDEND_EMPTY_UNRESOLVED" and not item["dividends_verified_at"]
    assert not any(r["observed_by_cutoff"] for r in item["receipts"])
    assert local.calls == ["fund_nav"] + ["fund_div"] * 6
    replay, _, _ = local.collect()
    assert len(local.calls) == 7 and all(r["reused"] for r in replay["receipts"])
    row, = stage[SOURCE]
    stored = SimpleNamespace(nav_date=DAY, unit_nav=row.unit_nav, accumulated_nav=row.accumulated_nav,
                             content_hash=row.content_hash, ann_date=None, source_published_at=None, created_at=SEEN)
    session = MagicMock()
    session.scalars.return_value = [stored]
    eid.bind_receipts(session, local.before, [row], item)
    assert stored.source_published_at == SEEN
    changed = deepcopy(item)
    changed["receipts"][0]["sha256"] = blob(b"{}", "json")[0]
    with pytest.raises(ValueError):
        eid.bind_receipts(session, local.before, [row], changed)
    assert stored.source_published_at == SEEN


def test_announcements_not_credited_as_implemented(local):
    local.docs["008887", div.DIV].append(_row(777777, div.DIV, "华夏国证半导体芯片ETF联接分红公告",
                                               "2026-12-23", "2026-12-23"))
    item, _, events = local.collect()
    assert item["distribution_review"]["flags"] == [777777]
    assert item["message"] == "DIVIDEND_NOTICE_REVIEW" and not events and not item["dividends_verified_at"]


def test_execution_distinguishes_access_from_coverage(local):
    item, _, _ = local.collect()
    original = deepcopy(item)
    refresh = dict(status="PARTIAL_SUCCESS", scope=[eid.CODE], information_cutoff=AT.isoformat(), items=[item])
    record = dict(market=digest(refresh))
    refresh["maintenance"] = dict(record, receipt=digest(record))
    summary = dict(status="FAILED", dividend_check="PENDING", latest_nav_date=str(DAY),
                   maintenance=dict(receipt=digest(record)))
    result = execution._refresh_summary(summary, refresh, eid.CODE, AT.isoformat())
    assert item == original and result["dividend_check"] == "PENDING"
    assert result["eid_review"] == dict(queries=6, through=str(AT.date()), reports_through=None)
    assert eid.notice_summary(item["distribution_review"], item["receipts"][2:], AT.isoformat()) is None


@pytest.mark.parametrize("status", [401, 403, 429, 451])
def test_transport_stops_both_queries_on_refusal(local, monkeypatch, status):
    factory = httpx.Client
    calls = []

    def deny(req):
        calls.append(req.url.host)
        return httpx.Response(status, headers={"Retry-After": "172800"})

    monkeypatch.setattr(httpx, "Client", lambda **kw: factory(transport=httpx.MockTransport(deny), **kw))
    transport = src.Transport(lambda: None, verify_grant=lambda *a: True)
    with pytest.raises(src.SourceIssue):
        transport(local.grant, "fund_nav", nav.params(DAY, DAY, 0))
    with pytest.raises(src.SourceIssue, match="DENIED"):
        transport(local.grant, "fund_div", div.params("008888", div.DIV, DAY))
    assert calls == ["eid.csrc.gov.cn"]
    assert not eid.access(local.grant, SEEN + timedelta(days=1))
