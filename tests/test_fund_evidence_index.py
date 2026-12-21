"""F02 同版本、同来源分离、账户权限和两条指数试验。"""

from hashlib import sha256

import pytest
from app.commands import fund_daily_f02_transfer as trial
from app.models.fund_evidence_v1 import TABLES, node
from app.repositories import fund_evidence_index as repo
from app.services import fund_evidence_index as idx
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_quotes import parse_index_response
from sqlalchemy import create_engine, func, select

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, DAY, DOMAIN, SYMBOL, _raw


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for table in TABLES:
            table.create(conn)
        yield conn
    engine.dispose()


def register(conn, raw=None, **changes):
    raw = raw or _raw()
    args = dict(provider="test", resource="index_daily", domain=DOMAIN, raw=raw,
                checksum=sha256(raw).hexdigest(), size=len(raw), locator=digest("same-request"),
                parser="v1", rule="price", parse=parse_index_response, entity="index:" + SYMBOL,
                field="CLOSE:" + SYMBOL, market="CN", basis="PRICE", kind="INDEX",
                period=DAY, happened_at=DAY + "T15:00:00+08:00", url="https://test.invalid")
    return idx.register(conn, **(args | changes))


def test_identity_separates_access_domain_and_source_preserves_same_day_revision(db):
    first = register(db)
    assert register(db) == first
    different = register(db, provider="other")
    private_domain = register(db, domain="second")
    changed = register(db, _raw(price=102))
    rule = register(db, rule="official")
    assert len({first, changed, different, rule, private_domain}) == 5
    counts = dict(db.execute(select(node.c.kind, func.count()).group_by(node.c.kind)).all())
    assert counts == {"SOURCE": 4, "PARSE": 4, "FACT": 5}
    assert idx.correct(db, first, changed) == []
    assert repo.changed_inputs(db, first) == [first]
    assert repo.changed_inputs(db, different) == []
    assert repo.read_node(db, first)["data"]["value"]["close"] == "101"
    with pytest.raises(ValueError, match="CORRECTION_KIND"):
        idx.correct(db, repo.read_node(db, first)["data"]["source_version_id"],
                    repo.read_node(db, changed)["data"]["source_version_id"])


def test_same_parser_version_cannot_change_result(db):
    register(db)
    with pytest.raises(ValueError, match="CONFLICTING_IMMUTABLE"):
        register(db, parse=lambda _: {"arbitrary": 1})


@pytest.mark.parametrize("raw,reason", [
    ({"kind": "DISCOVERY"}, "DIRECTORY"), ({"payload": {"items": [], "job_id": "same"}}, "CIRCULAR_LEDGER"),
    ({"metadata": {"raw_path": "daily-directory-samples/dump.txt"}}, "DIRECTORY"),
    ({"body": {"kind": "DIRECTORY"}}, "DIRECTORY"), ({"evidence_eligible": False}, "DIRECTORY"),
])
def test_discovery_or_self_reference_never_a_verified_original(db, raw, reason):
    with pytest.raises(ValueError, match=reason):
        register(db, canonical(raw).encode())
    assert db.scalar(select(func.count()).select_from(node)) == 0


@pytest.mark.parametrize("bad", [
    {"checksum": "0" * 64}, {"size": 3}, {"url": "https://example.invalid?token=secret"},
    {"happened_at": DAY}, {"happened_at": DAY + "T15:30:00"}, {"parser": "latest"},
    {"kind": "LEDGER"}, {"owner_hash": digest("private")},
])
def test_unverifiable_source_never_enters_index(db, bad):
    with pytest.raises(ValueError):
        register(db, **bad)
    assert db.scalar(select(func.count()).select_from(node)) == 0


def test_account_business_version_and_pre_read_denial(db):
    assert trial.private_trial(db) == dict(same_account_verified=True, unauthorized_reads=0,
                                          rejected=["F02_PRIVATE_SCOPE", "F02_PRIVATE_SCOPE", "F02_BUSINESS_VERSION"])
    assert "synthetic-private-value" not in "".join(db.scalars(select(node.c.payload)))


def test_two_indices_end_to_end_in_memory():
    rows, raws = [], {}
    for symbol in (SYMBOL, "000905.SH"):
        raw = _raw(symbol)
        identity = sha256(raw).hexdigest()
        raws[identity] = raw
        value = next(iter(parse_index_response(raw).values()))
        rows.append(dict(source="test", api="index_daily", symbol=symbol, field="CLOSE:" + symbol, fund_code="008888",
                         target_fund_code=CODE, required_date=DAY, received_at=CHECKED, available_at=CHECKED,
                         published_at=None, cutoff=CUTOFF, url="https://test.invalid",
                         facts=value, fact_hash=digest(value),
                         sha256=identity, size=len(raw), request_hash=digest(symbol), receipt_hash=digest(raw),
                         authorization_verified=False, change_verified=False))
    result = trial.review(rows, raws.__getitem__)
    assert result["trial_receipts"] == 4 and result["trial_impacted"] == 2
    assert result["trial_unrelated_impacted"] == result["production_accepted"] == 0
    assert all(row["historical_status"] == "PENDING" for row in result["indices"])
    rows[0]["fact_hash"] = digest("modified")
    with pytest.raises(ValueError, match="INDEX_EXTRACT"):
        trial.review(rows, raws.__getitem__)
