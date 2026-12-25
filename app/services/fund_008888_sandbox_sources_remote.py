"""独立批次按已核授权逐只联网查变。仅保存本次响应，原首收和共用行情登记只读。"""

import json
from datetime import datetime
from hashlib import sha256

import httpx

from app.core.config import get_settings
from app.integrations import tushare_access
from app.services import fund_008888_quotes as chip
from app.services import fund_008888_sandbox_replay as replay
from app.services import fund_ready_sources_receipts as indices
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_evidence_quotes import _unique, parse_index_response
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_sources_receipts import check


def _grant(api, cutoff):
    # 每次另开只读事务，避免在 14 次访问中沿用首个数据库快照里的旧授权。
    with chip._session() as session:
        conn = session.connection()
        return indices.permission(conn, cutoff) if api == indices.API else chip._grant(conn, api, cutoff)


def _body(client, query, token, *, rate, before_send):
    try:
        tushare_access.reserve_free(query["api"], query["params"], rate)
        before_send()
        with client.stream("POST", chip.URL, json=dict(api_name=query["api"], token=token,
                           params=query["params"], fields=",".join(query["fields"]))) as resp:
            resp.raise_for_status()
            raw = bytearray()
            for part in resp.iter_bytes():
                check(len(raw) + len(part) <= chip.LIMIT, "TRUNCATED")
                raw.extend(part)
    except tushare_access.TushareAccessDenied as error:
        raise Unavailable(str(error)) from error
    except httpx.HTTPError:
        raise Unavailable("NETWORK_ERROR") from None
    try:
        doc = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, UnicodeError):
        raise Unavailable("TRUNCATED") from None
    check(isinstance(doc, dict) and type(doc.get("code")) is int and doc["code"] == 0, "PROVIDER_REJECTED")
    data = doc.get("data")
    check(isinstance(data, dict) and data.get("fields") == query["fields"] and data.get("has_more") is False
          and isinstance(data.get("items"), list) and len(data["items"]) <= 1, "TRUNCATED")
    check(data["items"], "EMPTY")
    # 不保存拒绝响应、回显凭据或未解析的异常字段。
    check(token.encode() not in raw and set(doc) <= {"code", "msg", "data", "request_id", "detail"}
          and set(data) <= {"fields", "items", "has_more", "count"}, "UNVERIFIED")
    return bytes(raw)


def _compare(first, old, fresh, raw, binding):
    query = {k: first[k] for k in ("api", "params", "fields")}
    check(all(fresh[k] == v for k, v in query.items())
          and sha256(raw).hexdigest() == fresh["sha256"] and sha256(old).hexdigest() == first["sha256"],
          "VERSION_CHANGED")
    if query["api"] != indices.API:
        chip._row(raw, query)
        chip._unchanged(old, raw)
        return None
    # 与正式 same_response 的精度例外完全一致。新原文来自本次独立仓，不能登记到共享路径。
    parsed = [parse_index_response(x) for x in (old, raw)]
    bodies = [json.loads(x, object_pairs_hook=_unique) for x in (old, raw)]
    for doc in bodies:
        if "request_id" in doc:
            check(isinstance(doc.pop("request_id"), str))
    detail = None if parsed[0] == parsed[1] else indices._chip_precision(first, fresh, binding, parsed, bodies)
    check(digest(bodies[0]) == digest(bodies[1]), "VERSION_CHANGED")
    return detail


def _path(root, key, suffix):
    path = root / (hashed(key) + suffix)
    check_object_path(root, path)
    return path


def fetch(client, root, scope, first, grant, guard):
    """只取已核首收所对应的 API、证券、日期和列，单次请求不会回写生产行情。"""
    query = {k: first[k] for k in ("api", "params", "fields")}
    cfg = get_settings()
    token = cfg.tushare_token.get_secret_value()
    check(cfg.tushare_api_url == chip.URL and token.strip(), "NO_PERMISSION")
    guard()
    started = None

    def before_send():
        nonlocal started
        check(chip._owner() == scope.owner_hash and _grant(first["api"], scope.cutoff) == grant, "DENIED")
        guard()
        started = now()
        check(started.date().isoformat() == scope.cutoff[:10] and stamp(started) >= scope.keys()["cutoff"], "LATE")

    raw = _body(client, query, token, rate=min(45, grant["rate"]), before_send=before_send)
    received = now()
    check(_grant(first["api"], received) == grant and chip._owner() == scope.owner_hash, "DENIED")
    guard()
    check(started <= received and started.date() == received.date(), "LATE")
    observation = dict(**query, sha256=sha256(raw).hexdigest(), started_at=stamp(started), received_at=stamp(received),
                       binding=scope.keys(), grant=grant["version"], first=digest(first))
    key = digest(observation)
    path = _path(root, key, ".raw")
    with path.open("xb") as stream:
        stream.write(raw)
    save(_path(root, key, ".json"), observation, share_materials=False)
    return observation


def observed(root, key, first, binding, grant, checked_at, *, source=None):
    fresh = read(_path(root, key, ".json"))
    check(digest(fresh) == key and fresh["first"] == digest(first) and fresh["binding"] == binding
          and fresh["grant"] == grant and stamp(first["received_at"]) < binding["cutoff"]
          <= fresh["received_at"] <= stamp(checked_at) <= stamp(now())
          and datetime.fromisoformat(fresh["received_at"]).astimezone(ZONE).date()
          == datetime.fromisoformat(binding["cutoff"]).astimezone(ZONE).date(), "VERSION_CHANGED")
    if "replay" in fresh:
        expected, raw = replay.resolve(root, source, binding, first, grant)
        check(fresh == expected and fresh["replay"]["checked_at"] <= stamp(checked_at), "VERSION_CHANGED")
    else:
        check(binding["cutoff"] <= fresh["started_at"] <= fresh["received_at"], "LATE")
        path = _path(root, key, ".raw")
        check(0 < path.stat().st_size <= chip.LIMIT, "TRUNCATED")
        raw = path.read_bytes()
    old = chip.original_bytes(indices.path_for(first["sha256"]), expected_hash=first["sha256"])
    comparison = _compare(first, old, fresh, raw, binding)
    return fresh, comparison


def read_check(root, key, *, source=None):
    value = read(_path(root, key, ".check"))
    check(digest(value) == key, "VERSION_CHANGED")
    first = indices.receipt(value["original_receipt"])
    grant = _grant(first["api"], value["binding"]["cutoff"])
    fresh, comparison = observed(root, value["observation"], first, value["binding"],
                                 grant["version"], value["checked_at"], source=source)
    check(value["grant"] == grant["version"] and value["raw_sha256"] == first["sha256"]
          and value["observed_sha256"] == fresh["sha256"] and value["observed_at"] == fresh["received_at"]
          and value["received_at"] == value["available_at"] == value["published_at"] == stamp(first["received_at"])
          and value.get("comparison") == comparison and value.get("replay") == fresh.get("replay"), "VERSION_CHANGED")
    return canonical(value).encode()


def sign(root, scope, version, source_id, first, observation, access, publication, *, source=None):
    seen = stamp(first["received_at"])
    checked = stamp(now())
    fresh, comparison = observed(root, digest(observation), first, scope.keys(), access["version"], checked,
                                 source=source)
    value = dict(binding=scope.keys(), version=version, grant=access["version"], status="UNCHANGED",
                 purpose="PREDICTION", checked_at=checked, source_version_id=source_id, raw_sha256=first["sha256"],
                 received_at=seen, published_at=seen, available_at=seen, published_version=first["sha256"],
                 visibility_basis="RECEIVED_BY", original_receipt=digest(first), observation=digest(fresh),
                 observed_sha256=fresh["sha256"], observed_at=fresh["received_at"],
                 publication_proof=sha256(publication).hexdigest())
    if comparison:
        value["comparison"] = comparison
    check("replay" not in fresh, "PAID_API_DISABLED")
    key = digest(value)
    save(_path(root, key, ".check"), value, share_materials=False)
    return {**value, "check_sha256": key, "check_locator": key}, read_check(root, key, source=source)
