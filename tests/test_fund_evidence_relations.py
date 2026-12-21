"""只测披露关系登记与反向查询。使用内存 SQLite，不连业务库。"""

import pytest
from app.models.fund_evidence_v1 import TABLES
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import add_relation, affected
from sqlalchemy import create_engine

DOMAIN = "fixture.exchange"
OWNER = digest("fixture-owner")
OTHER = digest("fixture-other")
CUTOFF = "2026-12-16T00:30:00+08:00"
DAY = "2026-12-15"
A = "fund:002112"
B = "fund:008888"
C = "fund:017437"
INDEX = "index:000300.SH"


@pytest.fixture
def conn():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as db:
            db.exec_driver_sql("PRAGMA foreign_keys=ON")
            for table in TABLES:
                table.create(db)
            yield db
    finally:
        engine.dispose()


def add(conn, subject, related, kind, **extra):
    fields = dict(domain=DOMAIN, subject=subject, related=related, kind=kind, valid_from="2026-12-01",
                  disclosed="2026-12-02T08:00:00+08:00")
    fields.update(extra)
    fields.setdefault("version", digest(fields))
    return add_relation(conn, **fields)


def look(conn, related, *, effective=DAY, cutoff=CUTOFF, domain=DOMAIN, owner_hash=None):
    return affected(conn, domain=domain, related=related, effective=effective, cutoff=cutoff, owner_hash=owner_hash)


def test_reverse_returns_only_the_fund_with_this_index_and_deduplicates_retries(conn):
    direct = add(conn, A, INDEX, "INDEX")
    assert add(conn, A, INDEX, "INDEX") == direct
    add(conn, B, "index:000905.SH", "INDEX")
    add(conn, C, "index:NDX.US", "INDEX")
    assert look(conn, INDEX) == {"002112": [direct]}
    assert look(conn, A) == {}
    assert look(conn, "company:unreported") == {}


def test_shared_target_company_industry_paths_and_unknown_holding(conn):
    target = add(conn, B, "fund:159995", "TARGET")
    holding = add(conn, "fund:159995", "company:chip", "HOLDING")
    sector = add(conn, "company:chip", "industry:semi", "INDUSTRY")
    second = add(conn, A, "company:chip", "HOLDING")
    add(conn, C, "company:other", "HOLDING")
    assert look(conn, "industry:semi") == {"008888": [target, holding, sector], "002112": [second, sector]}
    assert look(conn, "company:chip") == {"008888": [target, holding], "002112": [second]}
    assert look(conn, "fund:159995") == {"008888": [target]}
    assert look(conn, "industry:unknown") == {}


def test_parallel_product_and_direct_paths_prefer_shortest_route_without_cycles(conn):
    share = add(conn, A, "product:sample", "SHARE_PRODUCT")
    index = add(conn, "product:sample", INDEX, "BENCHMARK")
    manager = add(conn, "product:sample", "company:manager", "ISSUER")
    assert look(conn, INDEX) == {"002112": [share, index]}
    assert look(conn, "company:manager") == {"002112": [share, manager]}
    direct = add(conn, A, INDEX, "INDEX")
    target = add(conn, B, A, "TARGET")
    add(conn, A, B, "TARGET")
    assert look(conn, INDEX) == {"002112": [direct], "008888": [target, direct]}


def test_account_and_authorization_domains_cannot_be_joined_across_hops(conn):
    public = add(conn, "company:shared", "industry:shared", "INDUSTRY")
    mine = add(conn, A, "company:shared", "HOLDING", owner_hash=OWNER)
    theirs = add(conn, B, "company:shared", "HOLDING", owner_hash=OTHER)
    add(conn, C, "company:shared", "HOLDING", domain="separate")
    assert look(conn, "industry:shared") == {}
    assert look(conn, "industry:shared", owner_hash=OWNER) == {"002112": [mine, public]}
    assert look(conn, "industry:shared", owner_hash=OTHER) == {"008888": [theirs, public]}
    assert look(conn, "industry:shared", owner_hash=OWNER, domain="separate") == {}
    add(conn, B, "fund:159995", "TARGET", owner_hash=OWNER)
    add(conn, "fund:159995", "company:private", "HOLDING", owner_hash=OTHER)
    assert look(conn, "company:private", owner_hash=OWNER) == {}
    assert look(conn, "company:private", owner_hash=OTHER) == {}


def test_empty_explicit_owner_cannot_register_a_public_relation(conn):
    with pytest.raises(ValueError):
        add(conn, A, INDEX, "INDEX", owner_hash="")
    assert look(conn, INDEX) == {}


def test_empty_explicit_owner_cannot_silently_request_public_view(conn):
    add(conn, A, INDEX, "INDEX")
    with pytest.raises(ValueError):
        look(conn, INDEX, owner_hash="")


def test_disclosure_and_validity_boundaries_are_independent_across_time_zones(conn):
    item = add(conn, A, INDEX, "INDEX", valid_from=DAY, valid_until="2026-12-17",
               disclosed="2026-12-15T16:30:00Z")
    assert look(conn, INDEX, effective="2026-12-14") == {}
    assert look(conn, INDEX, cutoff="2026-12-16T00:29:59.999999+08:00") == {}
    assert look(conn, INDEX) == {"002112": [item]}
    assert look(conn, INDEX, effective="2026-12-16") == {"002112": [item]}
    assert look(conn, INDEX, effective="2026-12-17") == {}


def test_expired_or_future_middle_link_cannot_reach_fund(conn):
    add(conn, B, "fund:159995", "TARGET")
    add(conn, "fund:159995", "company:x", "HOLDING", valid_until=DAY)
    add(conn, "fund:159995", "company:y", "HOLDING", disclosed="2026-12-16T00:30:01+08:00")
    add(conn, "company:x", "industry:chips", "INDUSTRY")
    add(conn, "company:y", "industry:chips", "INDUSTRY")
    assert look(conn, "industry:chips") == {}
    assert set(look(conn, "industry:chips", effective="2026-12-14")) == {"008888"}
    assert set(look(conn, "industry:chips", cutoff="2026-12-16T00:30:01+08:00")) == {"008888"}


def test_correction_switches_only_when_both_disclosed_and_effective(conn):
    old = add(conn, C, "company:old", "HOLDING")
    corrected = add(conn, C, "company:new", "HOLDING", prior=old, valid_from=DAY, disclosed=CUTOFF)
    before = "2026-12-16T00:29:59+08:00"
    assert look(conn, "company:old", cutoff=before) == {"017437": [old]}
    assert look(conn, "company:new", cutoff=before) == {}
    assert look(conn, "company:old", effective="2026-12-14") == {"017437": [old]}
    assert look(conn, "company:new", effective="2026-12-14") == {}
    assert look(conn, "company:old") == {}
    assert look(conn, "company:new") == {"017437": [corrected]}
    with pytest.raises(ValueError):
        add(conn, C, "company:fork", "HOLDING", prior=old, valid_from=DAY, disclosed=CUTOFF)
    assert look(conn, "company:fork") == {}
    assert look(conn, "company:new") == {"017437": [corrected]}


@pytest.mark.parametrize("change", [
    {"domain": "unrelated"}, {"owner_hash": OTHER}, {"subject": B}, {"valid_from": "2026-11-30"},
    {"disclosed": "2026-12-02T07:59:59+08:00"}, {"kind": "POLICY", "related": "policy:sample"},
])
def test_correction_requires_same_scope_and_cannot_backdate(conn, change):
    first = add(conn, A, INDEX, "INDEX", owner_hash=OWNER)
    fields = dict(subject=A, related="index:000905.SH", kind="INDEX", owner_hash=OWNER, prior=first)
    with pytest.raises(ValueError, match="REVISION_SCOPE"):
        add(conn, **{**fields, **change})
    assert look(conn, INDEX, owner_hash=OWNER) == {"002112": [first]}


@pytest.mark.parametrize(("kind", "related"), [("POLICY", "policy:sample"), ("MACRO", "macro:usd"),
                                               ("PEER", "peer:active")])
def test_only_disclosed_members_connected_to_policy_macro_or_peer_group(conn, kind, related):
    left = add(conn, A, related, kind)
    right = add(conn, B, related, kind)
    add(conn, C, related + "-other", kind)
    assert look(conn, related) == {"002112": [left], "008888": [right]}


@pytest.mark.parametrize("change", [
    {"kind": "UNKNOWN"}, {"related": "industry:unrelated"}, {"subject": "fund:2112"},
    {"disclosed": "2026-12-10T12:00:00"}, {"valid_until": "2026-12-01"}, {"version": "invalid"},
])
def test_invalid_disclosures_never_become_routes(conn, change):
    fields = dict(subject=A, related=INDEX, kind="INDEX")
    with pytest.raises(ValueError):
        add(conn, **{**fields, **change})
    assert look(conn, INDEX) == {}
