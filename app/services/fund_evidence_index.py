"""F02 版本化的来源、事实、关系及逐基金查变。调用方显式提供已授权的事务和受控原件读取器。"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from urllib.parse import urlsplit

from app.repositories import fund_evidence_index as repo
from app.repositories.fund_evidence_index import require
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_evidence import _check_original, reject_directory_evidence

HASH = re.compile("[0-9a-f]{64}")
ID = re.compile(r"[a-zA-Z0-9_.:-]{1,128}")
TYPES = {
    "SHARE_PRODUCT": ("fund", "product"), "TARGET": ("fund", "fund"), "INDEX": ("fund", "index"),
    "HOLDING": ("fund", "company"), "INDUSTRY": ("company", "industry"),
    "PEER": ("fund", "peer"), "POLICY": ("fund", "policy"), "MACRO": ("fund", "macro"),
    "ISSUER": ("product", "company"), "BENCHMARK": ("product", "index"),
}
PRIVATE = {"LEDGER", "FUNDING", "ADVICE", "PRIVATE_MATERIAL"}
PUBLIC = {"QUOTE", "INDEX", "NAV", "FX", "REPORT", "NOTICE", "COMPANY", "POLICY", "INDUSTRY", "DIVIDEND"}
PILOT = {"002112", "008888", "017437"}


def stamp(value):
    d = datetime.fromisoformat(value) if isinstance(value, str) else value
    require(isinstance(d, datetime) and d.tzinfo is not None and d.utcoffset() is not None, "TIMEZONE")
    return d.astimezone(UTC).isoformat(timespec="microseconds")


def day(value):
    require(isinstance(value, str) and len(value) == 10 and date.fromisoformat(value).isoformat() == value, "DAY")
    return value


def hashed(key):
    require(isinstance(key, str) and HASH.fullmatch(key), "SHA256_REQUIRED")
    return key


def label(name):
    require(isinstance(name, str) and ID.fullmatch(name) and name.casefold() not in {"latest", "current"}, "IDENTIFIER")
    return name


def original(raw, checksum, size):
    require(isinstance(raw, bytes) and 0 < len(raw) == size and sha256(raw).hexdigest() == hashed(checksum),
            "RAW_DIGEST")
    _check_original(raw)
    if raw.lstrip().startswith((b"{", b"[")):
        value = json.loads(raw)
        reject_directory_evidence(value)
        if isinstance(value, dict):
            tree = value.get("payload", value)
            require(not (isinstance(tree, dict) and {"items", "job_id"} <= tree.keys()), "CIRCULAR_LEDGER")
    return raw


@dataclass(frozen=True)
class Scope:
    owner_hash: str
    fund_code: str
    batch_id: str
    cutoff: str

    def keys(self):
        require(self.fund_code in PILOT, "FUND_SCOPE")
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", self.batch_id), "BATCH")
        return {"owner_hash": hashed(self.owner_hash), "fund_code": self.fund_code,
                "batch_id": label(self.batch_id), "cutoff": stamp(self.cutoff)}


def domain_key(domain, owner_hash=None):
    return digest([label(domain), hashed(owner_hash) if owner_hash is not None else "PUBLIC"])


def add_relation(conn, *, domain, subject, related, kind, valid_from, disclosed, version,
                 valid_until=None, prior=None, owner_hash=None):
    """仅登记有披露依据的关系。结束日期不含当天，更正不可改旧披露。"""
    require(kind in TYPES, "RELATION_KIND")
    for value, expected in zip((subject, related), TYPES[kind], strict=True):
        label(value)
        prefix, _, key = value.partition(":")
        require(prefix == expected and key and (prefix != "fund" or re.fullmatch("[0-9]{6}", key)), "RELATION_PAIR")
    values = dict(domain=domain_key(domain, owner_hash), subject=subject, related=related, kind=kind,
                  valid_from=day(valid_from), valid_until=day(valid_until) if valid_until else None,
                  disclosed=stamp(disclosed), version=hashed(version), supersedes=prior)
    require(not valid_until or valid_from < valid_until, "RELATION_DATES")
    if prior:
        repo.lock(conn, exclusive=True)
        old = repo.read_relation(conn, hashed(prior))
        require(all(old[k] == values[k] for k in ("domain", "kind", "subject")) and
                values["disclosed"] >= old["disclosed"] and values["valid_from"] >= old["valid_from"],
                "RELATION_REVISION_SCOPE")
    identity = repo.put_relation(conn, values)
    if prior:
        # 不影响更早的业务日。披露修订只沿确实使用原关系和相应业务日的路径传播。
        for key in repo.versions(conn, "ROUTE", prior):
            data = repo.read_node(conn, key, "ROUTE")["data"]
            if data["period"] >= valid_from and "invalidated_by" not in data:
                replacement = repo.put_node(conn, "ROUTE", prior, dict(data, invalidated_by=identity))
                repo.revise(conn, key, replacement)
    return identity


def affected(conn, *, domain, related, effective, cutoff, owner_hash=None):
    """沿披露时有效的反向关系查找，不遍历所有基金。未知持仓不会产生边。"""
    domains = [domain_key(domain)]
    if owner_hash is not None:
        domains.append(domain_key(domain, owner_hash))
    frontier = {label(related): []}
    visited, result = set(), {}
    for _ in range(12):
        if not frontier:
            return result
        visited.update(frontier)
        require(len(visited) <= repo.LIMIT, "RELATION_GRAPH_LIMIT")
        following = {}
        for row in repo.reverse(conn, domains, sorted(frontier), day(effective), stamp(cutoff)):
            parent = row["subject"]
            path = [row["id"], *frontier[row["related"]]]
            if parent in visited:
                continue
            if parent.startswith("fund:") and parent[5:] in PILOT:
                result.setdefault(parent[5:], path)
            following.setdefault(parent, path)
        frontier = following
    require(not frontier, "RELATION_DEPTH")
    return result


def fact_key(source, fields):
    return [source["domain_key"], source["provider"], source["resource"], fields["entity"], fields["market"],
            fields["field"], fields["basis"], fields["period"], fields["kind"]]


def register(conn, *, provider, resource, domain, raw, checksum, size, locator, parser, rule,
             parse, entity, market, field, basis, period, kind, happened_at, owner_hash=None, private_fund=None,
             url=None, business_version=None):
    """parse 是受信的版本化解析函数，输入整份响应，返回按实体和字段取值的字典。只索引该条事实。"""
    for name in (provider, resource, domain, parser, rule, entity, market, field, basis):
        label(name)
    require(kind in PUBLIC | PRIVATE, "FACT_KIND")
    if kind in PRIVATE:
        require(private_fund in PILOT and entity == "fund:" + private_fund and not url, "PRIVATE_SCOPE")
        hashed(owner_hash)
        hashed(business_version)
    else:
        require(owner_hash is None and private_fund is None and business_version is None, "PUBLIC_SCOPE")
        uri = urlsplit(url or "")
        require(uri.scheme == "https" and uri.hostname and not uri.username and not uri.password and not uri.fragment
                and not uri.query, "ORIGIN_URL")
    day(period)
    require(datetime.fromisoformat(stamp(happened_at)).astimezone(ZONE).date() >= date.fromisoformat(period),
            "EVENT_DATE")
    access = domain_key(domain, owner_hash)
    original(raw, checksum, size)
    # 定位符是共用下载请求摘要、归档键或业务版本。仅由受控读取器将其映射至原件。
    source = dict(provider=provider, resource=resource, domain=domain, domain_key=access,
                  raw_sha256=checksum, size=size, locator=hashed(locator), url=url, private_fund=private_fund,
                  owner_hash=owner_hash, business_version=business_version)
    source_id = repo.put_node(conn, "SOURCE", [access, provider, resource, url, private_fund, locator], source)
    parsed = parse(raw)
    require(isinstance(parsed, dict), "EXTRACTION")
    reject_directory_evidence(parsed)
    parsed_hash = digest(parsed)
    parse_key = [access, checksum, parser, rule]
    parsed_id = repo.put_node(conn, "PARSE", parse_key, {"key": parse_key, "parsed_hash": parsed_hash})
    item_key = digest([entity, market, field, basis, period])
    require(item_key in parsed and parsed[item_key] is not None, "FACT_NOT_IN_SOURCE")
    value = parsed[item_key]
    require(len(canonical(value).encode()) <= 8192, "FACT_TOO_LARGE")
    fact = dict(source_version_id=source_id, parsed_id=parsed_id, entity=entity, market=market, field=field,
                basis=basis, period=period, kind=kind, happened_at=stamp(happened_at),
                value_hash=digest(value), value=None if kind in PRIVATE else value)
    return repo.put_node(conn, "FACT", fact_key(source, fact), fact, [source_id, parsed_id])


def _load_fact(conn, version, scope, *, read_raw, parsers, domain):
    """按原版本重放，不以最新解析器或其他同名证券覆盖旧事实。"""
    keys = scope.keys()
    record = repo.read_node(conn, hashed(version), "FACT")
    fact = record["data"]
    source_id, parse_id = fact["source_version_id"], fact["parsed_id"]
    require(record["parents"] == sorted([source_id, parse_id]), "FACT_PARENTS")
    source = repo.read_node(conn, source_id, "SOURCE")["data"]
    private = fact["kind"] in PRIVATE
    if private:
        require(source["owner_hash"] == keys["owner_hash"] and source["private_fund"] == keys["fund_code"],
                "PRIVATE_SCOPE")
        hashed(source["business_version"])
    require(source["domain_key"] == domain_key(domain, keys["owner_hash"] if private else None), "ACCESS_DOMAIN")
    parsed = repo.read_node(conn, parse_id, "PARSE")["data"]
    access, checksum, parser, rule = parsed["key"]
    require(access == source["domain_key"] and checksum == source["raw_sha256"], "PARSE_BINDING")
    require((parser, rule) in parsers, "PARSER_VERSION_UNAVAILABLE")
    raw = original(read_raw(source), checksum, source["size"])
    content = parsers[parser, rule](raw)
    key = digest([fact[k] for k in ("entity", "market", "field", "basis", "period")])
    require(digest(content) == parsed["parsed_hash"] and key in content and digest(content[key]) == fact["value_hash"],
            "PARSE_MISMATCH")
    return source, fact, raw


def candidates(conn, *, domain, provider, resource, entity, market, field, basis, period, kind, owner_hash=None):
    """仅返回同口径候选 ID。调用者仍须取得本轮授权和独立查变回执。"""
    require(kind in PRIVATE | PUBLIC and (kind in PRIVATE) == bool(owner_hash), "CANDIDATE_SCOPE")
    return repo.versions(conn, "FACT", [domain_key(domain, owner_hash), provider, resource, entity, market, field,
                                       basis, day(period), kind])


def _check_access(scope, source, fact, grant, purpose, checked, *, replay=False):
    # 授权来自调用方的服务端授权读取器，不能采信待办或原件自报的许可。
    keys = scope.keys()
    require(grant and grant.get("allowed") is True and grant.get("domain_key") == source["domain_key"]
            and grant.get("provider") == source["provider"] and grant.get("resource") == source["resource"]
            and grant.get("purpose") == purpose and grant.get("owner_hash") == keys["owner_hash"]
            and grant.get("fund_code") == scope.fund_code and grant.get("field") == fact["field"]
            and grant.get("entity") == fact["entity"] and grant.get("basis") == fact["basis"]
            and grant.get("market") == fact["market"] and grant.get("period") == fact["period"], "PERMISSION")
    start = checked if replay else keys["cutoff"]
    require(stamp(grant["valid_from"]) <= start <= checked < stamp(grant["expires_at"]), "PERMISSION_TIME")
    return hashed(grant["version"])


def verify_publication(source, check, read_publication):
    """凭据读取器从已验证的披露记录提取原件与公开时间的绑定。不能以手填摘要代替。"""
    proof_hash = hashed(check["publication_proof"])
    require(callable(read_publication), "PUBLICATION_READER")
    raw = read_publication(source, proof_hash)
    expected = dict(provider=source["provider"], resource=source["resource"], raw_sha256=source["raw_sha256"],
                    published_at=check["published_at"])
    require(isinstance(raw, bytes) and sha256(raw).hexdigest() == proof_hash
            and raw == canonical(expected).encode(), "PUBLICATION_PROOF")


def certify(conn, scope, version, *, domain, purpose, read_raw, parsers, authorize, recheck, clock,
            read_publication=None):
    """每个消费方重新校验。时间凭据和查变响应由受控回调读回，不能由模型自报。"""
    keys = scope.keys()
    label(purpose)
    instant = stamp(clock)
    through = keys["cutoff"]
    require(instant >= through, "CHECK_BEFORE_BATCH")
    # 校验授权和账号通过后才允许业务读取器接触原文。
    fact = repo.read_node(conn, hashed(version), "FACT")["data"]
    source = repo.read_node(conn, fact["source_version_id"], "SOURCE")["data"]
    if fact["kind"] in PRIVATE:
        require((source["owner_hash"], source["private_fund"]) == (scope.owner_hash, scope.fund_code)
                and purpose in {"ADVICE", "ACCOUNT_REVIEW"}, "PRIVATE_SCOPE")
    require(source["domain_key"] == domain_key(domain, source["owner_hash"]), "ACCESS_DOMAIN")
    grant = authorize(scope, source, fact, purpose)
    grant_id = _check_access(scope, source, fact, grant, purpose, instant)
    require(not repo.changed_inputs(conn, version), "SUPERSEDED")
    if fact["entity"] == "fund:" + scope.fund_code:
        route = []
    else:
        route = affected(conn, domain=domain, related=fact["entity"], effective=fact["period"],
                         cutoff=through, owner_hash=scope.owner_hash).get(scope.fund_code)
        require(route, "NO_DISCLOSED_RELATION")
    source, fact, raw = _load_fact(conn, version, scope, read_raw=read_raw, parsers=parsers, domain=domain)
    check, proof = recheck(scope, version, source)
    require(isinstance(proof, bytes) and proof.strip() and sha256(proof).hexdigest() == check["check_sha256"]
            and check["check_sha256"] != source["raw_sha256"], "RECHECK_DIGEST")
    _check_original(proof)
    reject_directory_evidence(check)
    signed = {k: v for k, v in check.items() if k not in {"check_sha256", "check_locator"}}
    require(proof == canonical(signed).encode(), "RECHECK_BINDING")
    require(check.get("status") == "UNCHANGED" and check.get("binding") == keys
            and check.get("version") == version and check.get("source_version_id") == fact["source_version_id"]
            and check.get("raw_sha256") == source["raw_sha256"] and check.get("grant") == grant_id
            and check.get("purpose") == purpose, "INDEPENDENT_RECHECK")
    checked = stamp(check["checked_at"])
    at = datetime.fromisoformat(checked).astimezone(ZONE)
    require(through <= checked <= instant and at.date() == datetime.fromisoformat(through).astimezone(ZONE).date(),
            "STALE_RECHECK")
    received, available = stamp(check["received_at"]), stamp(check["available_at"])
    require(received <= available <= checked, "AVAILABILITY_ORDER")
    published = None
    if fact["kind"] in PRIVATE:
        require(check.get("business_version") == source["business_version"]
                and fact["happened_at"] <= min(received, through), "BUSINESS_VERSION")
    else:
        published = stamp(check["published_at"]) if check.get("published_at") else None
        require(published and check.get("published_version") == source["raw_sha256"]
                and fact["happened_at"] <= published <= min(received, through), "NOT_PUBLIC_BY_CUTOFF")
        verify_publication(source, check, read_publication)
        require(available <= through or grant.get("allow_late_verified") is True, "LATE_AVAILABILITY")
    # 相同可见性核验即相同回执。不同基金或批次不沿用他人的核查结果。
    fields = {**keys, "fact_id": version, "check_hash": digest([keys, version, check["check_sha256"]])}
    payload = dict(source_version_id=fact["source_version_id"], route=route, grant=grant_id,
                   domain=domain, purpose=purpose, checked_at=checked, received_at=received,
                   available_at=available, published_at=published, publication_proof=check.get("publication_proof"),
                   raw_sha256=sha256(raw).hexdigest(), check_sha256=check["check_sha256"],
                   check_locator=hashed(check["check_locator"]), business_version=source["business_version"],
                   expires_at=stamp(grant["expires_at"]))
    repo.lock(conn)
    require(not repo.changed_inputs(conn, version), "SUPERSEDED")
    if route:
        require(route == affected(conn, domain=domain, related=fact["entity"], effective=fact["period"],
                                  cutoff=through, owner_hash=scope.owner_hash).get(scope.fund_code), "RELATION_CHANGED")
    payload["route_versions"] = [repo.put_node(conn, "ROUTE", key, dict(relation_id=key, period=fact["period"]))
                                 for key in route]
    require(all(repo.current(conn, key) for key in payload["route_versions"]), "RELATION_CHANGED")
    return repo.put_use(conn, fields, payload)


def inspect_use(conn, scope, receipt_id):
    fields, proof = repo.read_use(conn, hashed(receipt_id), scope.keys())
    fact = repo.read_node(conn, fields["fact_id"], "FACT")["data"]
    source = repo.read_node(conn, fact["source_version_id"], "SOURCE")["data"]
    require(proof["source_version_id"] == fact["source_version_id"] and proof["raw_sha256"] == source["raw_sha256"]
            and fields["check_hash"] == digest([scope.keys(), fields["fact_id"], proof["check_sha256"]]), "USE_BINDING")
    for key, node_id in zip(proof["route"], proof["route_versions"], strict=True):
        repo.read_relation(conn, key)
        require(repo.read_node(conn, node_id, "ROUTE")["data"] == dict(relation_id=key, period=fact["period"]),
                "ROUTE_BINDING")
    return {"source_version_id": fact["source_version_id"], "fact_version_id": fields["fact_id"],
            "receipt_id": receipt_id}, proof


def record_result(conn, scope, *, receipts, name, calculation, result_hash, inputs=()):
    """为计算结果登记确实引用的事实和上游计算，不传播给仅有同一基金标签的其他结果。"""
    keys = scope.keys()
    require(receipts or inputs, "EMPTY_RESULT")
    parents = set()
    for receipt in receipts:
        ref, proof = inspect_use(conn, scope, receipt)
        parents.update(proof["route_versions"])
        parents.add(ref["fact_version_id"])
    for upstream in inputs:
        other = repo.read_node(conn, hashed(upstream), "RESULT")["data"]
        require(other["scope"] == keys, "RESULT_SCOPE")
        parents.add(upstream)
    repo.lock(conn)
    require(all(not repo.changed_inputs(conn, p) for p in parents), "SUPERSEDED")
    return repo.put_node(conn, "RESULT", [keys, label(name)],
                         dict(scope=keys, name=name, calculation=label(calculation), result_hash=hashed(result_hash),
                              receipts=sorted(set(receipts))), parents)


def correct(conn, old, new):
    """旧节点和旧发布保持不变。修订边即持久化待重算标记，按需返回受影响的结果和批次。"""
    before = repo.read_node(conn, old)
    require(before["kind"] in {"FACT", "RESULT"}, "CORRECTION_KIND")
    repo.revise(conn, old, new)
    return [child for child in repo.successors(conn, old)
            if repo.read_node(conn, child)["kind"] in {"RESULT", "MANIFEST"}]
