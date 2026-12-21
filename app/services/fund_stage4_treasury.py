"""017437 境外公开资料维护。只取已登记用途、已核发布版本的一份美国财政部月表。"""

from datetime import datetime, time, timedelta
from hashlib import sha256
from xml.etree import ElementTree

import httpx

from app.integrations.fund_pilot_markets import REAL
from app.services import fund_evidence_index as index
from app.services import fund_exposure_common as exposure
from app.services import original_downloads as originals
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_market_clock import NEW_YORK, latest_us_close
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_f03_us_market import review_quarter_valuations
from app.services.fund_ready_overseas_access import DOMAIN
from app.services.fund_ready_overseas_sources import CODE, PARSERS, RULE, identity, require
from app.services.fund_stage3_overseas_treasury import FEED_ID, LIMIT, METADATA
from app.services.material_file_access import file_write_lock

FIELD = "US_REAL_YIELD"
COLLECTION = {
    "automated_month_query": True,
    "series": METADATA["series"],
    "column": METADATA["column"],
    "unit": METADATA["unit"],
}
PROVIDER, RESOURCE, URL, ENTITY, MARKET, BASIS, KIND = identity(FIELD)


def release_path(access, period, cutoff):
    """独立核验端按本截点交付的版本索引。下载器没有创建或补写公开凭据的权限。"""
    return access._path("treasury-releases", digest([PROVIDER, RESOURCE, period, index.stamp(cutoff)]))


def _release(access, period, url, cutoff, now):
    path = release_path(access, period, cutoff)
    if not path.is_file():
        raise ValueError("F02_PUBLICATION_PROOF")
    require(0 < path.stat().st_size <= 4096, "F02_PUBLICATION_PROOF")
    release = exposure.read(path)
    checksum = index.hashed(release["raw_sha256"])
    key = index.hashed(release["publication_proof"])
    proof = access._proof("publication", key)
    published = index.stamp(proof["published_at"])
    require(release["period"] == period and release["url"] == url and index.stamp(release["cutoff"]) == cutoff
            and proof == dict(provider=PROVIDER, resource=RESOURCE, raw_sha256=checksum,
                              published_at=proof["published_at"]), "F02_PUBLICATION_PROOF")
    require(period <= str(datetime.fromisoformat(published).astimezone(NEW_YORK).date())
            and published <= index.stamp(release["verified_at"]) <= min(cutoff, now), "F02_NOT_PUBLIC_BY_CUTOFF")
    return checksum, key, published


def _grant(access, scope, period, now):
    if not access.permitted(FIELD):
        raise Unavailable("NO_PERMISSION")
    source = dict(provider=PROVIDER, resource=RESOURCE, url=URL, domain=DOMAIN, domain_key=index.domain_key(DOMAIN))
    fact = dict(field=FIELD, period=period, kind=KIND, entity=ENTITY, market=MARKET, basis=BASIS)
    grant = access.authorize(scope, source, fact, "PREDICTION")
    cutoff = scope.keys()["cutoff"]
    index._check_access(scope, source, fact, grant, "PREDICTION", now, replay=now < cutoff)
    require(cutoff < index.stamp(grant["expires_at"]), "F02_PERMISSION_TIME")
    require(grant.get("collection") == COLLECTION and grant["collection"]["automated_month_query"] is True
            and type(grant.get("rate")) is int and grant["rate"] > 0
            and type(grant.get("retention_days")) is int and grant["retention_days"] > 0
            and index.day(grant["period_from"]) <= period[:8] + "01"
            and index.day(grant["period_through"]) >= period, "F02_PERMISSION")
    return grant


def validate_month(raw, period, published):
    """限定官方 Atom 完整月表、精确序列与日期。updated 只作版本下界，不能证明公开。"""
    require(isinstance(raw, bytes) and 0 < len(raw) <= LIMIT and b"<!DOCTYPE" not in raw.upper()
            and b"<!ENTITY" not in raw.upper() and b"\0" not in raw, "TREASURY_XML")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise ValueError("TREASURY_XML") from None
    require(root.tag == "{http://www.w3.org/2005/Atom}feed" and root.findtext("{*}id") == FEED_ID
            and root.findtext("{*}title") == "DailyTreasuryRealYieldCurveRateData"
            and all(link.get("rel") != "next" for link in root.findall("{*}link")), "TREASURY_FEED")
    identifiers = set()
    for entry in root.findall("{*}entry"):
        links = entry.findall("{*}id")
        require(len(links) == 1 and isinstance(links[0].text, str), "TREASURY_SERIES")
        link = links[0].text
        key = link.removeprefix(FEED_ID + "&id=")
        require(link == FEED_ID + "&id=" + key and key.isascii() and key.isdecimal() and key not in identifiers,
                "TREASURY_SERIES")
        identifiers.add(key)
    rows = PARSERS[RESOURCE + "_V1", RULE](raw)
    days = {r["as_of"] for r in rows.values()}
    require(period in days and all(period[:8] + "01" <= day <= period for day in days), "TREASURY_PERIOD")
    require(all(index.stamp(r["updated_at"]) <= published for r in rows.values()), "F02_NOT_PUBLIC_BY_CUTOFF")


def _reserve(rate, now):
    # 所有账号和月份共用一个小型请求记录。预算不足留待下一次，不在事务里长时间等待。
    path = exposure.ROOT / "source-budgets" / "treasury.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_write_lock(path.with_suffix(".lock"), timeout_error="UST_BUDGET_BUSY"):
        if path.is_file() and index.stamp(exposure.read(path)["next"]) > now:
            raise Unavailable("RATE_LIMITED")
        following = datetime.fromisoformat(now) + timedelta(seconds=60 / min(rate, 60))
        exposure.save(path, {"next": following.isoformat()}, replace=True, share_materials=False)


def _attempt(url, version, rate, now):
    """只在 fetch_original 的跨进程同源锁内调用。进程中断也计一次，换批号不重置。"""
    key = digest([url, version])
    path = exposure.ROOT / "treasury-attempts" / key[:2] / (key + ".json")
    prior = exposure.read(path) if path.is_file() else {"count": 0}
    if stop := prior.get("stop"):
        raise Unavailable(stop)
    require(type(prior["count"]) is int and 0 <= prior["count"] <= 2, "TREASURY_ATTEMPTS")
    require(prior["count"] < 2, "TREASURY_RETRY_LIMIT")
    _reserve(rate, now)
    attempt = dict(count=prior["count"] + 1, attempted_at=now)
    exposure.save(path, attempt, replace=True, share_materials=False)
    return path, attempt


def _download(url, budget):
    with httpx.stream("GET", url, timeout=8, follow_redirects=False,
                      headers={"Accept": "application/xml", "User-Agent": "FundRadar-Research/1.0"}) as response:
        response.raise_for_status()
        require(response.status_code == 200 and "content-range" not in response.headers, "TREASURY_FEED")
        raw = bytearray()
        for chunk in response.iter_bytes(8192):
            budget()
            require(len(raw) + len(chunk) <= LIMIT, "TREASURY_XML")
            raw.extend(chunk)
        return bytes(raw)


def _run(access, scope, *, budget, clock, receipt):
    budget()
    keys = scope.keys()
    cutoff = keys["cutoff"]
    target = datetime.fromisoformat(cutoff).astimezone(ZONE)
    now = clock()
    require(scope.fund_code == CODE and target.time() == time(7) and now.astimezone(ZONE).date() == target.date(),
            "TREASURY_WINDOW")
    require(access.conn.in_transaction(), "OVERSEAS_TRANSACTION")
    period = str(latest_us_close(target).date())
    url = REAL + period[:7].replace("-", "")
    before = index.stamp(now) < cutoff
    receipt.update(period=period, cutoff=cutoff, phase="COLLECT" if before else "RECHECK")
    grant = _grant(access, scope, period, index.stamp(now))
    checksum, proof_key, published = _release(access, period, url, cutoff, index.stamp(now))
    receipt.update(publication_proof=proof_key, raw_sha256=checksum, published_at=published)

    def guard():
        budget()
        instant = index.stamp(clock())
        current_day = datetime.fromisoformat(instant).astimezone(ZONE).date()
        require((instant < cutoff) == before and current_day == target.date(), "TREASURY_WINDOW")
        require(_grant(access, scope, period, instant) == grant, "F02_PERMISSION")
        require(_release(access, period, url, cutoff, instant) == (checksum, proof_key, published),
                "F02_PUBLICATION_PROOF")
        return instant

    def check(raw):
        require(sha256(raw).hexdigest() == checksum, "TREASURY_VERSION_CHANGED")
        validate_month(raw, period, published)

    def download():
        version = checksum if before else digest(["UST_RECHECK", checksum, cutoff])
        path, attempt = _attempt(url, version, grant["rate"], guard())
        guard()
        receipt["requests"] += 1
        try:
            raw = _download(url, budget)
            guard()
            check(raw)
            return raw
        except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
            reason = _reason(exc)
            if reason != "NETWORK_ERROR":
                if str(exc) == "TREASURY_VERSION_CHANGED":
                    reason = "VERSION_CHANGED"
                exposure.save(path, {**attempt, "stop": reason}, replace=True, share_materials=False)
            raise

    first = dict(url=url, version=checksum)
    stored = originals.lookup_original(url, "xml", LIMIT, version=checksum)
    if stored is None:
        # 复用另一路已登记的同版原件时，保留此前真实收取时刻，不能重新打戳。
        try:
            prior = originals.lookup_original(url, "xml", LIMIT)
        except ValueError as error:
            if str(error) != "ORIGINAL_DOWNLOAD_VERSION_REQUIRED":
                raise
            prior = None
        existing = None
        if prior and prior[1]["sha256"] == checksum:
            prior_meta = prior[1]
            check(prior[0])
            existing = lambda: (exposure.ROOT / prior_meta["file"], checksum, prior_meta["received_at"])  # noqa: E731
        if not before and existing is None:
            raise Unavailable("LATE")
        guard()
        stored = originals.fetch_original(url, "xml", LIMIT, download, version=checksum,
                                          validate=check, existing=existing)
    raw, meta = stored
    check(raw)
    received = index.stamp(meta["received_at"])
    receipt.update(received_at=received, original=meta["request_hash"])
    require(index.stamp(grant["valid_from"]) <= received, "F02_PERMISSION_TIME")
    require(published <= received <= min(cutoff, index.stamp(clock())), "F02_NOT_PUBLIC_BY_CUTOFF")
    require(clock() < datetime.fromisoformat(received) + timedelta(days=grant["retention_days"]), "F02_PERMISSION_TIME")
    guard()
    if before:
        return dict(receipt, status="COLLECTED" if receipt["requests"] else "REUSED")
    # 一次独立的公开查变可由本截点重试复用，核验与用途回执仍逐账户、基金和批次签发。
    fresh = dict(url=url, version=digest(["UST_RECHECK", checksum, cutoff]))
    _, observed = originals.fetch_original(url, "xml", LIMIT, download, version=fresh["version"], validate=check)
    receipt.update(observation=observed["request_hash"], observed_at=index.stamp(observed["received_at"]))
    guard()
    fact_id = access.capture(scope, field=FIELD, required_date=period, original=first, refreshed=fresh,
                             read_publication=lambda source: access.read_publication(source, proof_key))
    return dict(receipt, status="CAPTURED", fact_version_id=fact_id)


def maintain_access(access, scope, *, budget, clock):
    receipt = dict(fund_code=CODE, field=FIELD, provider=PROVIDER, resource=RESOURCE, requests=0)
    try:
        return _run(access, scope, budget=budget, clock=clock, receipt=receipt)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError, FileNotFoundError) as exc:
        reason = {"TREASURY_VERSION_CHANGED": "VERSION_CHANGED", "F02_PUBLICATION_PROOF": "PUBLICATION_REQUIRED",
                  "TREASURY_WINDOW": "OUTSIDE_WINDOW", "TREASURY_FEED": "INCOMPLETE_OR_WRONG_FEED",
                  "TREASURY_SERIES": "WRONG_SERIES", "TREASURY_PERIOD": "MISSING_OR_WRONG_DATE",
                  "TREASURY_XML": "INVALID_XML", "OVERSEAS_RECEIPT_TIME": "LATE",
                  "TREASURY_RETRY_LIMIT": "RETRY_LIMIT"}.get(str(exc), _reason(exc))
        if isinstance(exc, FileNotFoundError):
            reason = "MISSING_RECEIPT"
        return dict(receipt, status="PENDING", reason=reason)


def maintain(adapters, scope, *, budget, clock):
    """外层持有 F02 事务。成功仅代表收取或查变，消费时仍须核关联、授权及原件。"""
    result = adapters.overseas.maintain_treasury(scope, budget=budget, clock=clock)
    # 原件维护阶段尚无 F02 已签发历史映射，列查证日期。专项拿到事实后按同一规则逐项复核。
    result["quarter_valuations"] = review_quarter_valuations({}, cutoff=datetime.fromisoformat(scope.cutoff))
    return result
