"""个人公开日线准入、拒绝和限流。隔离账户与登记，不访问正式库和外网。"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from app.services import fund_008888_free_close as free
from app.services import fund_008888_personal_sources as policy
from app.services.direction_1d_protocol import digest

AT = datetime.fromisoformat("2026-12-24T14:30:00+08:00")
OWNER = digest("self")
HS = "000300.SH"
ZZ = "000905.SH"


@pytest.fixture
def registry(tmp_path, monkeypatch):
    state = SimpleNamespace(clock=AT, rows={}, calls=[])
    monkeypatch.setattr(free, "HOME", tmp_path / "close")
    monkeypatch.setattr(free, "now", lambda: state.clock)
    monkeypatch.setattr(free.chip, "owner_id", lambda: "self")
    monkeypatch.setattr(free.chip, "_owner", lambda: OWNER)
    session = state.session = MagicMock()
    session.__enter__.return_value = session
    monkeypatch.setattr(free.chip, "_session", lambda: session)

    def select_row(stmt):
        provider, = stmt.compile().params.values()
        result = MagicMock()
        result.mappings.return_value.first.return_value = state.rows.get(provider)
        return result

    def add(row):
        assert row.source_code not in state.rows
        state.rows[row.source_code] = {c.name: getattr(row, c.name) for c in policy.SourceRegistry.__table__.c}

    session.connection.return_value.execute.side_effect = select_row
    session.add.side_effect = add
    assert policy._register(session, OWNER, AT) == dict.fromkeys(policy.POLICIES, "ADDED")
    return state


def test_registration_cannot_grant_old_cutoff_or_other_account(registry, monkeypatch):
    assert len(registry.rows) == 3
    assert policy._register(registry.session, OWNER, AT + timedelta(hours=1)) == dict.fromkeys(
        policy.POLICIES, "UNCHANGED")
    for symbol, (provider, api, _) in free.public.SOURCES.items():
        scope = json.loads(registry.rows[provider]["license_scope"])
        assert scope["fund_code"] == "008888" and symbol in scope["symbols"] and scope["resource"] == api
        assert scope["raw_export"] is scope["provider_api_contract"] is False
        assert scope["rules_hash"] == digest(free.public.RULES[provider])
        assert free.grant(symbol, AT)["personal"] is True
        assert not free.authorization(symbol, at=AT - timedelta(microseconds=1))
    monkeypatch.setattr(free.chip, "owner_id", lambda: "other")
    assert not free.authorization(HS, at=AT)


@pytest.mark.parametrize(("key", "wrong"), [
    ("enabled", False), ("rate_limit_per_minute", 20), ("retention_days", 999),
    ("authorized_api_names", ["index-perf", "bulk"]), ("license_scope", policy.LICENSE),
    ("source_id", "replaced"), ("authorization_verified_at", AT - timedelta(seconds=1)),
    ("source_kind", "MARKET_DATA"),
])
def test_existing_registration_cannot_be_overwritten_or_widened(registry, key, wrong):
    row = registry.rows["CSINDEX"]
    row[key] = wrong
    assert not free.authorization(HS, at=AT) and not free.authorization(ZZ, at=AT)
    assert free.authorization("980017.SZ", at=AT)
    with pytest.raises(ValueError):
        policy._register(registry.session, OWNER, AT)
    assert row[key] == wrong


@pytest.mark.parametrize("status", [401, 403, 429, 451, 503])
def test_denial_stops_both_codes_across_modes(registry, monkeypatch, tmp_path, status):
    def reply(request):
        registry.calls.append(request.url)
        return httpx.Response(status, headers={"Retry-After": "172800"})

    fetch = free.public.fetch
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(free.public, "fetch", lambda q, **kw: fetch(q, client=client, **kw))
        allowed = free.grant(HS, AT)
        for symbol in (HS, ZZ):
            with pytest.raises(ValueError, match="DENIED"):
                free.download(free.request(symbol, "2026-12-23"), OWNER, allowed, root=tmp_path / symbol,
                              guard=lambda: None)
    assert len(registry.calls) == 1
    registry.clock += timedelta(hours=25)
    assert not free.authorization(HS, at=registry.clock)
    registry.clock += timedelta(days=1)
    assert free.authorization(ZZ, at=registry.clock) == (status in (429, 503))


def test_rate_shared_when_probe_and_production_use_different_roots(registry, monkeypatch, tmp_path):
    def capture(q, *, before_send):
        before_send()
        registry.calls.append(q["symbol"])
        raise httpx.ConnectTimeout("offline")

    monkeypatch.setattr(free.public, "fetch", capture)
    for n, symbol in enumerate((HS, ZZ, HS)):
        with pytest.raises(httpx.ConnectTimeout if n < 2 else ValueError, match="offline" if n < 2 else "RATE_LIMITED"):
            free.download(free.request(symbol, "2026-12-23"), OWNER, free.grant(symbol, AT),
                          root=tmp_path / str(n), guard=lambda: None)
    assert registry.calls == [HS, ZZ]


@pytest.mark.parametrize("revoked", [False, True])
def test_before_midnight_cutoff_consumed_last_slot(registry, monkeypatch, tmp_path, revoked):
    symbol = "159995.SZ"
    registry.clock = datetime.fromisoformat("2026-12-25T00:29:55+08:00")
    q = free.request(symbol, "2026-12-24")
    allowed = free.grant(symbol, registry.clock)

    def fetch(query, *, before_send):
        before_send()
        registry.calls.append(registry.clock)
        raise httpx.ConnectTimeout("offline")

    def advance(seconds):
        assert seconds == 45
        registry.clock += timedelta(seconds=seconds)
        if revoked:
            registry.rows["SZSE"]["enabled"] = False

    monkeypatch.setattr(free, "sleep", advance)
    monkeypatch.setattr(free.public, "fetch", fetch)
    with pytest.raises(httpx.ConnectTimeout):
        free.download(q, OWNER, allowed, root=tmp_path / "first", guard=lambda: None)
    registry.clock += timedelta(seconds=15)
    with pytest.raises(ValueError if revoked else httpx.ConnectTimeout,
                       match="NO_PERMISSION" if revoked else "offline"):
        free.download(q, OWNER, allowed, root=tmp_path / "sign", guard=lambda: None, wait_local=True)
    assert len(registry.calls) == (1 if revoked else 2)
    assert registry.clock == registry.calls[0] + timedelta(minutes=1)


def test_no_personal_intraday_request(registry, tmp_path, monkeypatch):
    def fetch(query, *, before_send):
        before_send()
        pytest.fail("日线首收窗口未开")

    monkeypatch.setattr(free.public, "fetch", fetch)
    with pytest.raises(ValueError, match="LATE"):
        free.download(free.request(HS, "2026-12-24"), OWNER, free.grant(HS, AT),
                      root=tmp_path, guard=lambda: None)
