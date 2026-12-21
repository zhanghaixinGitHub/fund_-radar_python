"""T11 同版指数在隔离数据库交接。真实凭据与合成的准入测试始终分栏。"""

from hashlib import sha256

from sqlalchemy import create_engine, func, select

from app.commands.fund_daily_f02_replay import BASE, index_evidence, now, read_index_bytes, storage_check
from app.models.fund_evidence_v1 import TABLES, node, usage
from app.repositories import fund_evidence_index as repo
from app.repositories.fund_evidence_index import require
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import (
    Scope,
    add_relation,
    candidates,
    certify,
    correct,
    inspect_use,
    record_result,
    register,
)
from app.services.fund_evidence_quotes import parse_index_response

DOMAIN = "T11_ISOLATED"
CLOCK = "2026-12-16T12:20:00+08:00"
PARSER = ("INDEX_DAILY_V1", "PRICE_V1")
OWNER = digest("T11-synthetic-account")


def trial_grant(scope, source, fact, purpose):
    return dict(allowed=True, owner_hash=scope.owner_hash, fund_code=scope.fund_code, purpose=purpose,
                version=digest([DOMAIN, scope.fund_code, purpose]), valid_from="2026-12-01T00:00:00+08:00",
                expires_at="2026-12-31T00:00:00+08:00", allow_late_verified=True,
                **{k: source[k] for k in ("domain_key", "provider", "resource")},
                **{k: fact[k] for k in ("entity", "market", "field", "basis", "period")})


def attestation(fields):
    raw = canonical(fields).encode()
    checksum = sha256(raw).hexdigest()
    return dict(fields, check_locator=checksum, check_sha256=checksum), raw


def _denial(expected, action):
    try:
        action()
    except ValueError as error:
        require(str(error) == "F02_" + expected, "UNEXPECTED_DENIAL")
        return str(error)
    raise ValueError("F02_EXPECTED_DENIAL")


def private_trial(conn):
    """内部版本仅由本账户使用。校验拒绝发生在读取账户原件之前。"""
    scope = Scope(OWNER, "002112", "test-private", "2026-12-16T00:30:00+08:00")
    key = digest(["fund:002112", "CN", "BALANCE", "CONFIRMED", "2026-12-15"])
    raw = canonical({"test_record_version": 1}).encode()
    checksum = sha256(raw).hexdigest()
    version = digest([DOMAIN, "business", 1])
    accesses = []

    def parse(data):
        require(data == raw, "PRIVATE_SOURCE")
        return {key: "synthetic-private-value"}

    fact_id = register(conn, provider="TEST_LEDGER", resource="CONFIRMED", domain=DOMAIN, raw=raw, checksum=checksum,
                       size=len(raw), locator=version, parser="account-v1", rule="r1", parse=parse,
                       entity="fund:002112",
                       market="CN", field="BALANCE", basis="CONFIRMED", period="2026-12-15", kind="LEDGER",
                       happened_at="2026-12-15T09:00:00+08:00", owner_hash=OWNER, private_fund="002112",
                       business_version=version)
    fact = repo.read_node(conn, fact_id, "FACT")["data"]
    require(fact["value"] is None, "PRIVATE_REDACTION")

    def attempt(consumer, business=version):
        fields = dict(binding=consumer.keys(), version=fact_id, source_version_id=fact["source_version_id"],
                      raw_sha256=checksum, purpose="ACCOUNT_REVIEW", checked_at=CLOCK, status="UNCHANGED",
                      grant=digest([DOMAIN, consumer.fund_code, "ACCOUNT_REVIEW"]), business_version=business,
                      received_at="2026-12-15T10:00:00+08:00", available_at="2026-12-15T10:05:00+08:00")
        return certify(conn, consumer, fact_id, domain=DOMAIN, purpose="ACCOUNT_REVIEW",
                       read_raw=lambda source: accesses.append(source["locator"]) or raw,
                       parsers={("account-v1", "r1"): parse}, authorize=trial_grant,
                       recheck=lambda *_: attestation(fields), clock=CLOCK)

    other = Scope(digest("stranger"), scope.fund_code, scope.batch_id, scope.cutoff)
    sibling = Scope(OWNER, "008888", scope.batch_id, scope.cutoff)
    rejected = [_denial("PRIVATE_SCOPE", lambda s=s: attempt(s)) for s in (other, sibling)]
    require(not accesses, "PRIVATE_READ_BEFORE_ACCESS")
    rejected.append(_denial("BUSINESS_VERSION", lambda: attempt(scope, digest("wrong-version"))))
    require(inspect_use(conn, scope, attempt(scope))[0]["fact_version_id"] == fact_id, "PRIVATE_READBACK")
    return dict(same_account_verified=True, unauthorized_reads=0, rejected=rejected)


def _exercise(conn, row, read):
    """只向试验库写入。所有关系、账户、市场时刻、许可和查变信息均为模拟值。"""
    symbol = row["symbol"]
    raw = read(row["sha256"])
    require(row["fund_code"] == "008888" and row["target_fund_code"] == "002112"
            and row["required_date"] == "2026-12-15" and row["field"] == "CLOSE:" + symbol, "HISTORICAL_SCOPE")
    require(row["authorization_verified"] is False and row["change_verified"] is False
            and row["published_at"] is None, "HISTORICAL_REVIEW_REQUIRED")
    basis = dict(provider=row["source"], resource=row["api"], domain=DOMAIN, entity="index:" + symbol,
                 market="CN", field=row["field"], basis="PRICE", period=row["required_date"], kind="INDEX")
    params = dict(**basis, raw=raw, checksum=row["sha256"], size=row["size"], locator=row["request_hash"],
                  parser=PARSER[0], rule=PARSER[1], parse=parse_index_response,
                  happened_at="2026-12-15T15:00:00+08:00", url=row["url"])
    version = register(conn, **params)
    fact = repo.read_node(conn, version, "FACT")["data"]
    require(fact["value_hash"] == row["fact_hash"] and fact["value"] == row["facts"], "INDEX_EXTRACT")
    source = repo.read_node(conn, fact["source_version_id"], "SOURCE")["data"]
    publication = canonical(dict(provider=row["source"], resource=row["api"], raw_sha256=row["sha256"],
                                 published_at="2026-12-15T16:00:00+08:00")).encode()
    scopes = [Scope(OWNER, code, "test-" + code, row["cutoff"]) for code in ("008888", "002112")]
    for scope in scopes:
        add_relation(conn, domain=DOMAIN, subject="fund:" + scope.fund_code, related=basis["entity"], kind="INDEX",
                     valid_from="2026-12-01", disclosed="2026-12-01T12:00:00+08:00", version=digest([DOMAIN, symbol]))
    require(candidates(conn, **basis) == [version], "INDEX_LOOKUP")

    def attempt(scope, *, grant_changes=None, check_changes=None):
        purpose = "PREDICTION"
        grant = trial_grant(scope, source, fact, purpose) | (grant_changes or {})
        fields = dict(binding=scope.keys(), version=version, source_version_id=fact["source_version_id"],
                      raw_sha256=row["sha256"], grant=grant["version"], purpose=purpose, checked_at=CLOCK,
                      received_at=row["received_at"], available_at=row["available_at"], status="UNCHANGED",
                      published_at="2026-12-15T16:00:00+08:00", published_version=row["sha256"],
                      publication_proof=sha256(publication).hexdigest())
        return certify(conn, scope, version, domain=DOMAIN, purpose=purpose, read_raw=lambda s: read(s["raw_sha256"]),
                       parsers={PARSER: parse_index_response}, authorize=lambda *_: grant,
                       read_publication=lambda *_: publication,
                       recheck=lambda *_: attestation(fields | (check_changes or {})), clock=CLOCK)

    first, second = scopes
    denied = {}
    for reason, change in (
        ("PERMISSION", {"grant_changes": {"allowed": False}}),
        ("NOT_PUBLIC_BY_CUTOFF", {"check_changes": {"published_at": row["published_at"]}}),
        ("LATE_AVAILABILITY", {"grant_changes": {"allow_late_verified": False}}),
        ("INDEPENDENT_RECHECK", {"check_changes": {"binding": first.keys()}}),
        ("STALE_RECHECK", {"check_changes": {"checked_at": "2026-12-15T23:00:00+08:00"}}),
    ):
        denied[reason] = _denial(reason, lambda change=change: attempt(second, **change))
    denied["wrong_version"] = _denial("NOT_PUBLIC_BY_CUTOFF", lambda: attempt(
        second, check_changes={"published_version": digest("wrong")}))
    receipts = [attempt(s) for s in scopes]
    require(len(set(receipts)) == 2 and all(inspect_use(conn, s, key)[0]["fact_version_id"] == version
            for s, key in zip(scopes, receipts, strict=True)), "SHARING")
    denied["cross_account"] = _denial("RECEIPT_SCOPE", lambda: inspect_use(
        conn, Scope(digest("stranger"), second.fund_code, second.batch_id, second.cutoff), receipts[1]))
    results = [record_result(conn, s, receipts=[key], name="t11-" + symbol, calculation="trial-1",
                             result_hash=digest([key, "trial"])) for s, key in zip(scopes, receipts, strict=True)]
    return (dict(symbol=symbol, raw_sha256=row["sha256"], receipt_hash=row["receipt_hash"],
                 fact_hash=row["fact_hash"], received_at=row["received_at"], cutoff=row["cutoff"],
                 published_at=None, authorization_verified=False, change_verified=False,
                 historical_status="PENDING", trial=dict(denied=denied, shared_fact=version, receipts=receipts)),
            params, version, results)


def review(rows=None, read=read_index_bytes):
    rows = index_evidence() if rows is None else rows
    require(sorted(r["symbol"] for r in rows) == ["000300.SH", "000905.SH"], "INDEX_PAIR")
    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        with engine.begin() as conn:
            for table in TABLES:
                table.create(conn)
            trials = [_exercise(conn, row, read) for row in sorted(rows, key=lambda r: r["symbol"])]
            counts = dict(conn.execute(select(node.c.kind, func.count()).group_by(node.c.kind)).all())
            count = conn.scalar(select(func.count()).select_from(usage))
            require(counts == {"SOURCE": 2, "PARSE": 2, "FACT": 2, "ROUTE": 4, "RESULT": 4} and count == 4,
                    "INDEX_COUNTS")
            _, params, old, downstream = trials[0]
            changed = register(conn, **dict(params, rule="PRICE_V2_TEST"))
            impacted = correct(conn, old, changed)
            require(impacted == sorted(downstream) and not set(impacted).intersection(trials[1][3]), "CASCADE")
            return dict(format="F02_T11_V1", production_accepted=0, indices=[t[0] for t in trials],
                        trial_counts_before_revision=counts, trial_receipts=count, trial_impacted=len(impacted),
                        trial_unrelated_impacted=0, trial_private=private_trial(conn), evidence_eligible=False,
                        scope="两个指数按原始字节重算。历史凭据不足，全部留待复核。"
                              "trial 中的授权、时间证明、关系、账户、查变和更正均为隔离测试。")
    finally:
        engine.dispose()


def main():
    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    result = review()
    path = BASE / "f02-transfer.json"
    require(path.resolve() == path, "TRANSFER_PATH")
    raw = canonical(result).encode()
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    require(path.stat().st_size == len(raw) and path.read_bytes() == raw, "TRANSFER_CHANGED")
    print(canonical(dict(sha256=sha256(raw).hexdigest(), size=len(raw), trial_receipts=result["trial_receipts"],
                         related=result["trial_impacted"], production_accepted=0)))


if __name__ == "__main__":
    main()
