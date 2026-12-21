"""授权采集器交付两次共用下载回执和独立公开凭据。这里只登记摘要和查变，不做网络请求。"""

import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from app.integrations.fund_pilot_markets import FX, PRICE, REAL
from app.repositories import fund_evidence_index as repo
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_overseas_access import DOMAIN, FORMATS
from app.services.fund_ready_overseas_sources import LIMIT, identity, register_response, require
from app.services.original_downloads import _identities, read_original_receipt


def _locator(request, provider, field, period):
    """请求使用既有共享下载器的 URL、版本及无额外参数的固有身份。"""
    url = request["url"]
    if provider == "TENCENT":
        symbol = field.removeprefix("CLOSE:").removesuffix(".US")
        ticker = "us.NDX" if symbol == "NDX" else f"us{symbol}.OQ"
        found = re.fullmatch(re.escape(PRICE + ticker) + r",day,([0-9-]{10}),([0-9-]{10}),(\d{1,3}),", url)
        require(found and index.day(found[1]) <= period <= index.day(found[2]) and 0 < int(found[3]) <= 100)
    elif provider == "CFETS":
        require(url == FX)
    elif provider == "UST":
        require(url == REAL + period[:7].replace("-", ""))
    elif provider == "NASDAQ_TRADER":
        parsed = urlsplit(url)
        require(parsed.scheme == "https" and parsed.netloc == "www.nasdaqtrader.com"
                and parsed.path not in {"", "/"} and not parsed.fragment)
    else:
        require(url == identity(field)[2])
    params = request.get("params")
    require(params is None or provider in {"EASTMONEY_FUND", "NASDAQ_TRADER"})
    _, locator = _identities(url, FORMATS[provider], params, request.get("version"))
    return locator


def _put(access, section, value, key=None):
    key = key or digest(value)
    path = access._path(section, key)
    if not path.exists():
        try:
            save(path, value, share_materials=False)
        except FileExistsError:
            pass
    require(read(path) == value, "OVERSEAS_PROOF_CHANGED")
    return key


def capture(access, scope, *, field, required_date, original, refreshed, read_publication):
    """只给已有独立授权的服务端采集器调用。read_publication 回读精确绑定原件的公开凭据字节。"""
    access.budget()
    require(access.conn.in_transaction(), "OVERSEAS_TRANSACTION")
    period = index.day(required_date)
    provider, resource, url, entity, market, basis, kind = identity(field)
    locator = _locator(original, provider, field, period)
    observation = _locator(refreshed, provider, field, period)
    require(locator != observation and original["url"] == refreshed["url"]
            and original.get("params") == refreshed.get("params"), "OVERSEAS_DISTINCT_CHECK_REQUIRED")
    source = dict(provider=provider, resource=resource, url=url, domain=DOMAIN, domain_key=index.domain_key(DOMAIN),
                  locator=locator)
    fact = dict(field=field, period=period, kind=kind, entity=entity, market=market, basis=basis)
    grant = access.authorize(scope, source, fact, "PREDICTION")
    instant = access.clock()
    grant_id = index._check_access(scope, source, fact, grant, "PREDICTION", index.stamp(instant))
    raw, first = read_original_receipt(locator, FORMATS[provider], LIMIT)
    latest, fresh = read_original_receipt(observation, FORMATS[provider], LIMIT)
    received, observed = index.stamp(first["received_at"]), index.stamp(fresh["received_at"])
    checked = index.stamp(instant)
    cutoff = scope.keys()["cutoff"]
    require(index.stamp(grant["valid_from"]) <= received <= cutoff <= observed <= checked
            and received < observed and instant.astimezone(ZONE).date() == datetime.fromisoformat(cutoff).astimezone(
                ZONE).date(), "OVERSEAS_RECEIPT_TIME")
    if grant.get("retention_days") is not None:
        expiry = datetime.fromisoformat(received) + timedelta(days=grant["retention_days"])
        require(instant < expiry, "F02_PERMISSION_TIME")
    if raw != latest or first["sha256"] != fresh["sha256"]:
        raise Unavailable("VERSION_CHANGED")
    source.update(raw_sha256=first["sha256"], size=first["byte_count"])
    proof = read_publication(source)
    require(isinstance(proof, bytes) and 0 < len(proof) < 4096, "F02_PUBLICATION_PROOF")
    public = json.loads(proof)
    published = public["published_at"]
    require(proof == canonical(dict(provider=provider, resource=resource, raw_sha256=first["sha256"],
                                     published_at=published)).encode() and index.stamp(published) <= received,
            "F02_PUBLICATION_PROOF")
    if provider == "UST":
        from app.services.fund_stage4_treasury import validate_month

        validate_month(raw, period, index.stamp(published))
    with access.conn.begin_nested():
        version = register_response(access.conn, domain=DOMAIN, field=field, required_date=period,
                                    raw=raw, locator=locator)
        registered = repo.read_node(access.conn, version, "FACT")["data"]
        require(registered["happened_at"] <= index.stamp(published), "F02_NOT_PUBLIC_BY_CUTOFF")
        require(not repo.changed_inputs(access.conn, version), "F02_SUPERSEDED")
        public_key = _put(access, "publication", public)
        check = dict(binding=scope.keys(), version=version, source_version_id=registered["source_version_id"],
                     provider=provider, source_locator=locator, observation_locator=observation, observed_at=observed,
                     grant=grant_id, purpose="PREDICTION", raw_sha256=first["sha256"], publication_proof=public_key,
                     received_at=received, available_at=received, published_version=first["sha256"],
                     published_at=published, checked_at=checked, status="UNCHANGED")
        key = _put(access, "checks", check)
        _put(access, "observations", {"check_locator": key}, digest([scope.keys(), version]))
        access.recheck(scope, version, source)
        return version
