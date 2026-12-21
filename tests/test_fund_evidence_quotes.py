"""隔离的本地指数原件和内存索引。无真实账号、外网或生产表。"""

import json
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.models.fund_evidence_v1 import TABLES, usage
from app.repositories import fund_evidence_index as repo
from app.services import fund_daily_evidence as evidence
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_supplements import DailySupplements, task_key
from app.services.fund_evidence_quotes import FIELDS, QuoteConsumer, parse_index_response
from sqlalchemy import create_engine, func, select

CODE = "002112"
SYMBOL = "000300.SH"
DAY = "2026-12-15"
CUTOFF = "2026-12-16T00:30:00+08:00"
CHECKED = "2026-12-16T00:35:00+08:00"
RECEIVED = "2026-12-15T16:30:00+08:00"
DOMAIN = "TEST_DOMAIN"


def _raw(symbol=SYMBOL, *, price=101):
    values = [symbol, "20261215", price, 100, price - 100, 500]
    return canonical({"code": 0, "data": {"has_more": False, "fields": list(FIELDS), "items": [values]}}).encode()


def _task(code=CODE, symbol=SYMBOL):
    return {"fund_code": code, "required_date": DAY, "field": "CLOSE:" + symbol, "information_cutoff": CUTOFF}


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    path = tmp_path / ".local-runs" / "market.json"
    path.parent.mkdir()
    path.write_bytes(_raw())
    db = create_engine("sqlite://")
    with db.begin() as conn:
        for table in TABLES:
            table.create(conn)
        case = SimpleNamespace(conn=conn, path=path, reads=[], grant={}, check={}, proof=None, versions={},
                               publications={}, publication_override=None)

        def register(symbol=SYMBOL, price=101):
            raw = _raw(symbol, price=price)
            checksum = sha256(raw).hexdigest()
            case.versions[checksum] = raw
            return index.register(
                conn, provider="TUSHARE_PRO_FUND", resource="index_daily", domain=DOMAIN, raw=raw,
                checksum=checksum, size=len(raw), locator=digest(["test", checksum]),
                parser="INDEX_DAILY_V1", rule="PRICE_V1", parse=parse_index_response,
                entity="index:" + symbol, field="CLOSE:" + symbol, market="CN", basis="PRICE", kind="INDEX",
                period=DAY, happened_at=DAY + "T15:00:00+08:00", url="https://api.tushare.pro",
            )

        def authorize(scope, source, fact, purpose):
            return {**{k: source[k] for k in ("domain_key", "provider", "resource")},
                    **{k: fact[k] for k in ("entity", "basis", "market", "period", "field")},
                    "purpose": purpose, "allowed": True, "version": digest("grant"), "owner_hash": digest("owner"),
                    "fund_code": scope.fund_code, "valid_from": "2026-12-01T00:00:00+08:00",
                    "expires_at": "2027-01-01T00:00:00+08:00", **case.grant}

        def recheck(scope, version, source):
            fact = repo.read_node(conn, version, "FACT")["data"]
            published = case.check.get("published_at", "2026-12-15T16:00:00+08:00")
            publication = canonical({"provider": source["provider"], "resource": source["resource"],
                                     "raw_sha256": source["raw_sha256"], "published_at": published}).encode()
            publication_id = sha256(publication).hexdigest()
            case.publications[publication_id] = publication
            v = {"status": "UNCHANGED", "binding": scope.keys(), "version": version,
                 "source_version_id": fact["source_version_id"], "raw_sha256": source["raw_sha256"],
                 "grant": digest("grant"), "purpose": "PREDICTION", "checked_at": CHECKED, "received_at": RECEIVED,
                 "available_at": RECEIVED, "published_at": published,
                 "published_version": source["raw_sha256"], "publication_proof": publication_id, **case.check}
            proof = case.proof or canonical(v).encode()
            return {**v, "check_sha256": sha256(proof).hexdigest(), "check_locator": digest(v)}, proof

        def read_raw(source):
            case.reads.append(source["raw_sha256"])
            return case.versions[source["raw_sha256"]]

        def read_publication(source, proof_hash):
            return case.publication_override or case.publications[proof_hash]

        case.register = register
        case.version = register()
        case.consumer = QuoteConsumer(
            conn, domain=DOMAIN, raw_path=lambda source: path, read_raw=read_raw,
            authorize=authorize, recheck=recheck, read_publication=read_publication,
            clock=lambda: datetime.fromisoformat(CHECKED))
        for code in (CODE, "008888"):
            index.add_relation(conn, domain=DOMAIN, subject="fund:" + code, related="index:" + SYMBOL,
                               kind="INDEX", disclosed="2026-10-27T10:00:00+08:00",
                               valid_from="2026-10-01", version=digest(["relationship", code]))

        def make(code=CODE, owner="owner", enabled=True):
            state = {"scope": [code], "scope_hash": digest([code]), "owner_user_id": owner,
                     "window": {"window_open_at": "2026-12-16T00:00:00+08:00", "base_nav_date": "2026-12-16",
                                "target_nav_date": "2026-12-17"},
                     "checked_at": CHECKED, "supplement_run_id": "job-" + code}
            return DailySupplements(tmp_path, state, {}, quote_consumer=case.consumer if enabled else None)

        case.make = make
        case.count = lambda: conn.scalar(select(func.count()).select_from(usage))
        yield case
    db.dispose()


def test_independent_authorization_same_fact_two_funds(sample):
    uses = []
    for code in ("008888", CODE, CODE):
        result = sample.make(code).acquire(_task(code), {}, {}, {}, {}, {})
        assert result["status"] == "REUSED_VERIFIED"
        ref = result["evidence_index_ref"]
        assert ref["fact_version_id"] == sample.version
        uses.append(ref["receipt_id"])
        evidence.validate_supplement_sources(result, code, datetime.fromisoformat(CUTOFF),
                                              sample.path, sample.path.read_bytes())
    assert uses[0] != uses[1] == uses[2] and sample.count() == 2
    with pytest.raises(ValueError, match="RECEIPT_SCOPE"):
        index.inspect_use(sample.conn, index.Scope(digest("owner"), CODE, "job-" + CODE, CUTOFF), uses[0])


@pytest.mark.parametrize("change", [
    {"published_at": None}, {"published_at": "2026-12-16T00:31:00+08:00"},
    {"checked_at": "2026-12-15T19:00:00+08:00"}, {"status": "CHANGED"},
    {"published_version": "a" * 64}, {"binding": {}},
])
def test_reject_without_an_independent_on_time_check(sample, change):
    sample.check = change
    service = sample.make()
    task = _task()
    service.previous[task_key(task)] = {"status": "REUSED_VERIFIED", "evidence_ref": str(sample.path)}
    assert service.previous_proof(task_key(task)) is None
    result = service.acquire(task, {}, {}, {}, {SYMBOL: {"date": DAY, "close": 101}}, {}, reuse_only=True)
    assert result["status"] == "REVIEW_REQUIRED" and "evidence_index_ref" not in result and sample.count() == 0


def test_old_or_foreign_authorization_precedes_original_read(sample):
    assert sample.make(owner="other").acquire(_task(), {}, {}, {}, {}, {})["status"] == "ACCESS_REQUIRED"
    sample.grant = {"purpose": "ADVICE"}
    assert sample.make().acquire(_task(), {}, {}, {}, {}, {})["status"] == "ACCESS_REQUIRED"
    sample.grant = {"expires_at": CHECKED}
    assert sample.make().acquire(_task(), {}, {}, {}, {}, {})["status"] == "ACCESS_REQUIRED"
    assert sample.reads == [] and sample.count() == 0


def test_proof_must_bind_all_fields_and_path_must_still_match(sample):
    sample.proof = b"unrelated proof"
    assert sample.make().acquire(_task(), {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    sample.proof = None
    sample.path.write_bytes(_raw(price=102))
    assert sample.make().acquire(_task(), {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    assert sample.count() == 0


@pytest.mark.parametrize("substitute_hash", [False, True])
def test_publication_bytes_must_identify_actual_source(sample, substitute_hash):
    sample.publication_override = canonical({"provider": "other", "resource": "index_daily",
                                            "raw_sha256": "f" * 64, "published_at": RECEIVED}).encode()
    if substitute_hash:
        sample.check["publication_proof"] = sha256(sample.publication_override).hexdigest()
    result = sample.make().acquire(_task(), {}, {}, {}, {}, {})
    assert result["status"] == "REVIEW_REQUIRED" and sample.count() == 0


def test_version_conflict_and_explicit_correction(sample):
    corrected = sample.register(price=102)
    service = sample.make()
    assert service.acquire(_task(), {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    assert sample.count() == 0
    index.correct(sample.conn, sample.version, corrected)
    sample.path.write_bytes(_raw(price=102))
    result = service.acquire(_task(), {}, {}, {}, {}, {})
    assert result["evidence_index_ref"]["fact_version_id"] == corrected
    assert result["observations"]["quote"]["close"] == 102


def test_disabled_or_other_security_keeps_existing_route(sample):
    assert sample.make(enabled=False).acquire(_task(), {}, {}, {}, {}, {}, reuse_only=True) is None
    assert sample.make().acquire(_task(symbol="600000.SH"), {}, {}, {}, {}, {}, reuse_only=True) is None
    assert not sample.reads


def test_process_rechecks_scope_and_does_not_reuse_cached_success(sample, monkeypatch):
    from app.services import fund_daily_rating_sources as ratings
    from app.services import fund_daily_supplements as supplements

    service = sample.make()
    state = service.discovery_state
    state["funds"] = {}
    service.profiles[CODE] = {}
    saved = {}
    monkeypatch.setattr(service, "check_storage", lambda: None)
    monkeypatch.setattr(service, "material_for_check", lambda *args: (None, {}))
    monkeypatch.setattr(supplements, "save_pending", lambda *args, **kwargs: [_task()])
    monkeypatch.setattr(supplements, "calendar", lambda: ([], "fixture"))
    monkeypatch.setattr(supplements, "funding_evidence", lambda *args: None)
    monkeypatch.setattr(supplements, "assert_daily_budget", lambda *args: None)
    monkeypatch.setattr(supplements, "save_fund_checklist", lambda *args, **kwargs: None)
    monkeypatch.setattr(supplements, "versioned_save", saved.__setitem__)
    monkeypatch.setattr(supplements, "save_listing", saved.__setitem__)
    monkeypatch.setattr(ratings, "published_inputs", lambda scope: {})
    assert service.process(state)["pending_item_count"] == 0
    path = service.root / "supplement-funds" / (CODE + ".json")
    first, = saved[path]["items"]
    assert first["evidence_index_ref"]["fact_version_id"] == sample.version
    assert first["evidence_ref"] == str(sample.path)
    sample.grant = {"allowed": False}
    assert service.process(state)["pending_item_count"] == 1
    second, = saved[path]["items"]
    assert second["status"] == "ACCESS_REQUIRED" and "evidence_index_ref" not in second
    with pytest.raises(ValueError, match="QUOTE_BATCH"):
        service.process({**state, "supplement_run_id": "another"})


def test_missing_cutoff_or_wrong_day_blocks_without_fallback(sample):
    service = sample.make()
    for changed in ({"information_cutoff": None}, {"information_cutoff": CHECKED}, {"required_date": "2026-12-14"}):
        assert service.acquire(_task() | changed, {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    service.discovery_state["owner_user_id"] = "another"
    assert service.acquire(_task(), {}, {}, {}, {}, {})["status"] == "REVIEW_REQUIRED"
    assert not sample.reads


@pytest.mark.parametrize("issue", ["truncated", "duplicate", "bad_price", "wrong_return", "bad_date", "boolean"])
def test_bad_raw_response(issue):
    value = json.loads(_raw())
    data = value["data"]
    if issue == "truncated":
        data["has_more"] = True
    elif issue == "duplicate":
        data["items"] *= 2
    else:
        column, val = {"bad_price": (2, 0), "wrong_return": (4, -1), "bad_date": (1, "20261213"),
                       "boolean": (2, True)}[issue]
        data["items"][0][column] = val
    with pytest.raises(ValueError):
        parse_index_response(canonical(value).encode())
