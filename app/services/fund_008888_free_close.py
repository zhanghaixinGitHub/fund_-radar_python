"""008888 四项官网收盘首收。只读现有授权登记；样本、旧付费件和截点后补取均不能签收。"""

from datetime import date, datetime, time, timedelta
from hashlib import sha256
from time import sleep

import httpx
from sqlalchemy import select

from app.integrations import fund_008888_public_quotes as public
from app.models.fund import SourceRegistry
from app.services import fund_008888_personal_sources as personal
from app.services import fund_008888_quotes as chip
from app.services import fund_ready_index_window as window
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_sources import DENIED, Unavailable, _reason
from app.services.fund_ready_sources_receipts import Proofs, check
from app.services.simulation_recovery import check_storage

HOME = PROJECT / ".local-runs" / "008888-public-close"
LICENSE = personal.LICENSE
DOMAIN = "LOCAL_008888_PUBLIC_CLOSE_V1"


def request(symbol, day):
    sessions, _ = calendar()
    pos = sessions.index(date.fromisoformat(day))
    check(pos > 0, "WRONG_BASIS")
    return public.query(symbol, day, str(sessions[pos - 1]))


def grant(symbol, at):
    provider, api, _ = public.SOURCES[symbol]
    with chip._session() as session:
        row = session.connection().execute(select(SourceRegistry.__table__).where(
            SourceRegistry.source_code == provider)).mappings().first()
    check(row, "NO_PERMISSION")
    if row["source_kind"] == personal.KIND:
        personal.verify(row, symbol)
    else:
        check(row["enabled"] is True and row["license_scope"] == LICENSE
              and isinstance(row["authorized_api_names"], list) and api in row["authorized_api_names"]
              and row["authorization_verified_at"] and type(row["rate_limit_per_minute"]) is int
              and row["rate_limit_per_minute"] > 0 and type(row["retention_days"]) is int
              and row["retention_days"] > 0, "NO_PERMISSION")
    start = stamp(row["authorization_verified_at"])
    check(start <= stamp(at), "DENIED")
    version = digest([provider, str(row["source_id"]), row["license_scope"], row["authorized_api_names"], start,
                      row["rate_limit_per_minute"], row["retention_days"]])
    result = dict(version=version, valid_from=start, rate=row["rate_limit_per_minute"], retention=row["retention_days"])
    if row["source_kind"] == personal.KIND:
        result["personal"] = True
    blocked = Proofs(HOME).path("restricted", version)
    if blocked.exists():
        stop = read(blocked)
        check(stop["until"] and now() >= datetime.fromisoformat(stop["until"]), "DENIED")
    return result


def authorization(symbol, *, at):
    try:
        return bool(grant(symbol, at))
    except chip.INVALID:
        return False


def raw_path(checksum):
    path = HOME / "raw" / (hashed(checksum) + ".json")
    check(path == path.resolve())
    return path


def original(locator):
    item = read(Proofs(HOME).path("receipts", locator))
    q = request(item["symbol"], item["day"])
    check(digest(item) == locator and all(item[k] == v for k, v in q.items()), "VERSION_CHANGED")
    window.window(item["received_at"], item["day"])
    path = raw_path(item["sha256"])
    check(0 < path.stat().st_size <= public.LIMIT, "TRUNCATED")
    raw = path.read_bytes()
    check(sha256(raw).hexdigest() == item["sha256"], "VERSION_CHANGED")
    public.parse(q, raw)
    return item, raw


def _key(q, owner):
    return digest([q, owner, chip.CODE])


def waiting_for_close(symbol, day, at, owner):
    """只读同一身份、来源版本的首次尝试。无首收文件时不去历史原件库查找。"""
    permission = grant(symbol, at)
    proofs = Proofs(HOME)
    key = _key(request(symbol, day), owner)
    path = proofs.path("attempts", digest([key, permission["version"]]))
    if proofs.path("first", key).exists() or not path.is_file():
        return False
    attempt = read(path)
    if attempt.get("reason") != "NOT_PUBLISHED" or attempt.get("stopped") or attempt.get("count") != 1:
        return False
    due = datetime.fromisoformat(attempt["retry_at"])
    cutoff = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(0, 30), ZONE)
    return at < due < cutoff


def first(symbol, day, at, owner, *, cutoff=None):
    q = request(symbol, day)
    permission = grant(symbol, cutoff or at)
    proofs = Proofs(HOME)
    path = proofs.path("first", _key(q, owner))
    if not path.is_file():
        raise FileNotFoundError("FIRST_RECEIPT_MISSING")
    pointer = read(path)
    item, raw = original(pointer["receipt"])
    seen = datetime.fromisoformat(item["received_at"])
    check(item["owner_hash"] == owner and all(item[k] == v for k, v in q.items())
          and item["grant"] == permission["version"] and permission["valid_from"] <= stamp(seen), "DENIED")
    check(seen <= at and (not cutoff or seen < cutoff), "LATE")
    expires = seen + timedelta(days=permission["retention"])
    check(at < expires, "EXPIRED")
    return item, raw, permission, expires


def audit(day, *, at):
    owner = chip._owner()
    result = {}
    for symbol, (provider, *_) in public.SOURCES.items():
        info = dict(source_code=provider)
        try:
            if at < datetime.combine(date.fromisoformat(day), time(17), ZONE):
                info.update(status="NOT_DUE", reason="NOT_DUE")
            else:
                try:
                    item, *_ = first(symbol, day, at, owner)
                except FileNotFoundError:
                    if not waiting_for_close(symbol, day, at, owner):
                        raise
                    info.update(status="MISSING", reason="NOT_PUBLISHED")
                else:
                    info.update(status="VERIFIED", reason="VERIFIED", receipt=digest(item),
                                received_at=item["received_at"])
        except FileNotFoundError:
            info.update(status="MISSING", reason="MISSING")
        except chip.INVALID as exc:
            reason = _reason(exc)
            info.update(status="ACCESS_REQUIRED" if reason in DENIED else "LATE" if reason == "LATE" else "CONFLICT",
                        reason=reason)
        result[symbol] = info
    return result


def download(q, owner, permission, *, root, guard, wait_local=False):
    """个人用途限流跨首收、查变和演练共享。原件及验收回执仍分开。"""
    proofs = Proofs(HOME if permission.get("personal") else root)
    key = digest([q["source_code"], "public-close"])
    path = proofs.path("rate", key)

    def verify():
        guard()
        check(chip._owner() == owner and grant(q["symbol"], now()) == permission, "DENIED")

    def recent_requests():
        verify()
        current = now()
        if permission.get("personal"):
            check(current >= datetime.combine(date.fromisoformat(q["day"]), time(17), ZONE), "LATE")
        prior = read(path) if path.exists() else []
        recent = [v for v in prior if datetime.fromisoformat(v) > current - timedelta(minutes=1)]
        return current, recent

    def before():
        current, recent = recent_requests()
        limit = min(4, permission["rate"])
        if wait_local and len(recent) >= limit:
            # 若刚在 00:30 前补到首收，查变只等本机的一分钟配额。没有请求发出，不重试官网拒绝。
            delay = (datetime.fromisoformat(recent[-limit]) + timedelta(minutes=1) - current).total_seconds()
            check(0 < delay <= 60, "RATE_LIMITED")
            sleep(delay)
            current, recent = recent_requests()
        check(len(recent) < limit, "RATE_LIMITED")
        save(path, recent + [current.isoformat()], replace=True, share_materials=False)

    with window.query_lock(proofs, key):
        started = now()
        try:
            raw, seen = public.fetch(q, before_send=before)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            # 拒绝访问须另核。限流至少停一天，并遵守更晚的 Retry-After。切换目录/代码不能绕开。
            until = None
            if status not in {401, 403, 451}:
                current = now()
                until = max(current + timedelta(days=1), window._after(exc, current)).isoformat()
            blocked = Proofs(HOME).path("restricted", permission["version"])
            save(blocked, dict(status=status, until=until, at=now().isoformat()), replace=True, share_materials=False)
            raise Unavailable("DENIED") from None
        verify()
        check(started <= seen <= now(), "LATE")
        values = public.parse(q, raw)
        return raw, seen, values


def _capture(q, owner, guard):
    day, symbol = q["day"], q["symbol"]
    permission = grant(symbol, now())
    proofs = Proofs(HOME)
    key = _key(q, owner)

    def check_open():
        guard()
        window.window(now(), day)

    with window.query_lock(proofs, key):
        check_open()
        if proofs.path("first", key).exists():
            first(symbol, day, now(), owner)
            return None
        path = proofs.path("attempts", digest([key, permission["version"]]))
        record = read(path) if path.exists() else dict(count=0, retry_at=None)
        if record.get("stopped") or record["count"] >= window.LIMIT:
            return None
        if record["retry_at"] and now() < datetime.fromisoformat(record["retry_at"]):
            return record["retry_at"]
        _, deadline = window.window(now(), day)
        due = now() + timedelta(minutes=10)
        count = record["count"] + 1
        retry = due.isoformat() if due < deadline and count < window.LIMIT else None
        save(path, dict(count=count, retry_at=retry, stopped=not retry), replace=True, share_materials=False)
        try:
            raw, seen, _ = download(q, owner, permission, root=HOME, guard=check_open)
        except public.AwaitingClose:
            # 留出一次晚间补取机会。接近午夜才首次开机时仍至少间隔十分钟，不能越过原截点。
            if retry:
                retry = max(due, deadline - timedelta(minutes=45)).isoformat()
                save(path, dict(count=count, retry_at=retry, reason="NOT_PUBLISHED"),
                     replace=True, share_materials=False)
            return retry
        except (*chip.INVALID, httpx.HTTPError) as exc:
            if _reason(exc) in DENIED:
                save(path, dict(count=count, retry_at=None, stopped=True), replace=True, share_materials=False)
                return None
            return retry
        window.window(seen, day)
        checksum = sha256(raw).hexdigest()
        check_open()
        target = raw_path(checksum)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            with target.open("xb") as out:
                out.write(raw)
        check(target.read_bytes() == raw, "VERSION_CHANGED")
        item = dict(q, sha256=checksum, owner_hash=owner, grant=permission["version"], received_at=seen.isoformat())
        locator = proofs.put("receipts", item)
        proofs.put("by-content", dict(receipt=locator), key=checksum)
        proofs.put("first", dict(receipt=locator), key=key)
        check(first(symbol, day, now(), owner)[0] == item, "VERSION_CHANGED")
        return None


def prefetch(day, *, guard=lambda: None):
    guard()
    window.window(now(), day)
    check_storage()
    owner = chip._owner()
    retries = []
    for symbol in public.SOURCES:
        guard()
        if authorization(symbol, at=now()):
            try:
                retry = _capture(request(symbol, day), owner, guard)
            except chip.INVALID:
                # 单份原件损坏要在审计中保留冲突，不影响其余代码。持仓或窗口变化仍停止。
                guard()
                window.window(now(), day)
                check(chip._owner() == owner, "DENIED")
                continue
            if retry:
                retries.append(retry)
    return dict(rows=audit(day, at=now()), retry_at=min(retries, default=None))
