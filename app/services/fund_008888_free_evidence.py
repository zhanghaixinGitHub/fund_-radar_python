"""官网首收和本批在线查变分开验。正式与隔离共用原件、解析器和判定规则。"""

from datetime import date, datetime, time
from hashlib import sha256

from app.repositories import fund_evidence_index as repo
from app.services import fund_008888_free_close as free
from app.services import fund_008888_quotes as chip
from app.services import fund_evidence_index as index
from app.services import fund_ready_sources_receipts as sources
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_sources import Route
from app.services.fund_ready_sources_receipts import Proofs, check

CODEC = ("008888_PUBLIC_CLOSE_V1", "PREVIOUS_SESSION_V1")


def _entity(symbol):
    return "fund:159995" if symbol == chip.TARGET else "index:" + symbol


def parse(raw):
    pointer = read(Proofs(free.HOME).path("by-content", sha256(raw).hexdigest()))
    item, original = free.original(pointer["receipt"])
    check(raw == original, "VERSION_CHANGED")
    symbol, day = item["symbol"], item["day"]
    values = free.public.parse(free.request(symbol, day), raw)
    key = digest([_entity(symbol), "CN", "CLOSE:" + symbol, "PRICE", day])
    return {key: {k: str(v) for k, v in values.items()}}


def _origin(source):
    item, raw = free.original(source["locator"])
    check(source["domain"] == free.DOMAIN and source["raw_sha256"] == item["sha256"]
          and source["url"] == item["url"].split("?")[0] and source["resource"] == item["api"]
          and source["provider"] == item["source_code"], "VERSION_CHANGED")
    return item, raw


def raw(source):
    return _origin(source)[1]


def publication(source, key):
    item, _ = _origin(source)
    value = dict(provider=item["source_code"], resource=item["api"], raw_sha256=item["sha256"],
                 published_at=stamp(item["received_at"]))
    check(key is None or key == digest(value), "VERSION_CHANGED")
    return canonical(value).encode()


def _first(scope, field, day):
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)
    symbol = field.removeprefix("CLOSE:")
    check(scope.fund_code == chip.CODE and scope.owner_hash == chip._owner() and cutoff.time() == time(0, 30)
          and symbol in free.public.SOURCES and field == "CLOSE:" + symbol
          and sources.required_session(cutoff) == day, "DENIED")
    return free.first(symbol, day, now(), scope.owner_hash, cutoff=cutoff)


def authorize(scope, source, fact, purpose):
    check(purpose == "PREDICTION" and source["domain_key"] == index.domain_key(free.DOMAIN)
          and fact["market"] == "CN" and fact["basis"] == "PRICE", "DENIED")
    item, _, grant, expires = _first(scope, fact["field"], fact["period"])
    symbol = item["symbol"]
    check(_origin(source)[0] == item and fact["entity"] == _entity(symbol)
          and fact["kind"] == ("QUOTE" if symbol == chip.TARGET else "INDEX"), "DENIED")
    return dict(allowed=True, domain_key=source["domain_key"], provider=item["source_code"], resource=item["api"],
                purpose=purpose, owner_hash=scope.owner_hash, fund_code=chip.CODE, field=fact["field"],
                entity=fact["entity"], basis="PRICE", market="CN", period=fact["period"],
                valid_from=grant["valid_from"], expires_at=expires, version=grant["version"])


def _path(root, key, suffix):
    path = root / (hashed(key) + suffix)
    check(path.resolve() == path)
    return path


def read_check(root, key):
    path = _path(root, key, ".check")
    if not path.exists():
        return None
    value = read(path)
    if value.get("domain") != free.DOMAIN:
        return None
    check(digest(value) == key and "replay" not in value, "VERSION_CHANGED")
    item, original = free.original(value["original_receipt"])
    q = free.request(item["symbol"], item["day"])
    binding = value["binding"]
    check(value["grant"] == item["grant"] == free.grant(item["symbol"], binding["cutoff"])["version"]
          and binding["owner_hash"] == item["owner_hash"] and binding["fund_code"] == chip.CODE
          and value["received_at"] == value["published_at"] == value["available_at"] == stamp(item["received_at"])
          and value["raw_sha256"] == item["sha256"] and value["received_at"] < binding["cutoff"]
          <= value["started_at"] <= value["observed_at"] <= value["checked_at"] <= stamp(now())
          and datetime.fromisoformat(value["checked_at"]).astimezone(ZONE).date()
          == datetime.fromisoformat(binding["cutoff"]).astimezone(ZONE).date(), "VERSION_CHANGED")
    if value["observed_sha256"] == item["sha256"]:
        observed = original
    else:
        path = _path(root, value["observed_sha256"], ".public")
        check(0 < path.stat().st_size <= free.public.LIMIT, "TRUNCATED")
        observed = path.read_bytes()
    check(sha256(observed).hexdigest() == value["observed_sha256"]
          and free.public.parse(q, observed) == free.public.parse(q, original), "CONFLICT")
    return canonical(value).encode()


def _sign(root, scope, version, source_id, source, item, original, grant, guard):
    q = free.request(item["symbol"], item["day"])
    cutoff = datetime.fromisoformat(scope.cutoff).astimezone(ZONE)

    def before():
        guard()
        at = now()
        check(cutoff <= at and at.date() == cutoff.date(), "LATE")

    started = now()
    fresh, seen, parsed = free.download(q, scope.owner_hash, grant, root=root, guard=before, wait_local=True)
    check(parsed == free.public.parse(q, original), "CONFLICT")
    observed = sha256(fresh).hexdigest()
    if fresh != original:
        path = _path(root, observed, ".public")
        # 个人用途与首收共用限流目录，首次查变时本轮凭据目录可能尚未创建。
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("xb") as stream:
                stream.write(fresh)
        check(path.read_bytes() == fresh, "VERSION_CHANGED")
    first = stamp(item["received_at"])
    value = dict(domain=free.DOMAIN, binding=scope.keys(), version=version, source_version_id=source_id,
                 grant=grant["version"], status="UNCHANGED", purpose="PREDICTION", started_at=stamp(started),
                 checked_at=stamp(now()), observed_sha256=observed, observed_at=stamp(seen),
                 received_at=first, published_at=first, available_at=first, raw_sha256=item["sha256"],
                 published_version=item["sha256"], original_receipt=digest(item), visibility_basis="RECEIVED_BY",
                 publication_proof=sha256(publication(source, None)).hexdigest())
    key = digest(value)
    save(_path(root, key, ".check"), value, share_materials=False)
    return dict(value, check_sha256=key, check_locator=key), read_check(root, key)


def _relation(scope, symbol):
    if symbol != chip.TARGET:
        return dict(sources.reference(chip.CODE, symbol), domain=free.DOMAIN)
    roster = chip._roster(datetime.fromisoformat(scope.cutoff))
    check(symbol in roster["symbols"], "WRONG_SHARE")
    return dict(domain=free.DOMAIN, subject="fund:" + chip.CODE, related=_entity(symbol), kind="TARGET",
                valid_from=roster["as_of"], disclosed=max(stamp(r["received_at"]) for r in roster["reports"].values()),
                version=digest(roster))


def routes(store, root, guard):
    def permit(scope, task, operation):
        return operation == "lookup" and free.authorization(task["field"][6:], at=scope.cutoff)

    def lookup(scope, task):
        from app.services.fund_008888_auto_quotes import _close

        field, day = task["field"], task["required_date"]
        item, original, grant, _ = _first(scope, field, day)
        symbol = item["symbol"]
        conn = store.conn
        index.add_relation(conn, **_relation(scope, symbol))
        params = dict(provider=item["source_code"], domain=free.DOMAIN, resource=item["api"], entity=_entity(symbol),
                      market="CN", field=field, basis="PRICE", period=day,
                      kind="QUOTE" if symbol == chip.TARGET else "INDEX")
        version = index.register(conn, **params, raw=original, checksum=item["sha256"], size=len(original),
                                 locator=digest(item), parser=CODEC[0], rule=CODEC[1], parse=parse,
                                 url=item["url"].split("?")[0],
                                 happened_at=datetime.combine(date.fromisoformat(day), time(15), ZONE))
        check([v for v in index.candidates(conn, **params) if not repo.changed_inputs(conn, v)] == [version],
              "AMBIGUOUS")
        fact = repo.read_node(conn, version, "FACT")["data"]
        source_id = fact["source_version_id"]
        source = repo.read_node(conn, source_id, "SOURCE")["data"]
        authorize(scope, source, fact, "PREDICTION")
        signed = _sign(root, scope, version, source_id, source, item, original, grant, guard)
        key = index.certify(conn, scope, version, domain=free.DOMAIN, purpose="PREDICTION", read_raw=raw,
                            parsers={CODEC: parse}, authorize=authorize, recheck=lambda *_: signed,
                            read_publication=publication, clock=now())
        ref, _ = index.inspect_use(conn, scope, key)
        row = _close((item, original, grant, item, None), symbol, day, public_query=free.request(symbol, day))
        return dict(row, fund_code=chip.CODE, field=field, required_date=day, evidence_index_ref=ref)

    return {"CLOSE:" + symbol: [Route(provider, provider, permit, lookup)]
            for symbol, (provider, *_) in free.public.SOURCES.items()}
