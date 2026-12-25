"""按交易日限制境内日线首收次数。相同请求跨进程串行；到下个适用窗口再重试。"""

from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime

import httpx

from app.integrations import tushare_access
from app.integrations.tushare import TushareIntegrationError
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_index import day, stamp
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_ready_sources_receipts import check
from app.services.material_content import location_exists
from app.services.material_file_access import file_write_lock

# 与行情试点计划一致，每个缺件只允许一次重试。
LIMIT = 2
ERRORS = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError, FileNotFoundError,
          NotImplementedError, TushareIntegrationError, tushare_access.TushareAccessDenied,
          httpx.HTTPError, TimeoutError)


def window(at, period=None):
    """最早交易日北京时间 17:00，最晚次日 00:30 之前。周末仅开放周五跨零点的部分。"""
    current = datetime.fromisoformat(stamp(at)).astimezone(ZONE)
    target = current.date() - timedelta(days=current.time() < time(0, 30))
    if period is not None:
        check(date.fromisoformat(day(period)) == target, "LATE")
    cutoff = datetime.combine(target + timedelta(days=1), time(0, 30), ZONE)
    check(datetime.combine(target, time(17), ZONE) <= current < cutoff, "LATE")
    days, _ = calendar()
    check(days and days[0] <= target <= days[-1], "UNVERIFIED")
    check(target in days, "LATE")
    return target.isoformat(), cutoff


class Deferred(Unavailable):
    def __init__(self, record):
        super().__init__(record["reason"])
        self.attempts, self.retry_at = record["attempts"], record["retry_at"]


def _after(exc, instant):
    if not isinstance(exc, httpx.HTTPStatusError):
        return instant
    value = exc.response.headers.get("Retry-After")
    if value is None:
        return instant
    try:
        if value.isdigit():
            return instant + timedelta(seconds=int(value))
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo:
            return parsed.astimezone(ZONE)
    except (ValueError, OverflowError, TypeError):
        pass
    # 收到不能解释的限制，不能自行缩短。
    return datetime.max.replace(tzinfo=ZONE)


def _retry(reason, at, count, exc, deadline):
    if count >= LIMIT or reason not in {"EMPTY", "NETWORK_ERROR", "RATE_LIMITED", "NOT_PUBLISHED", "TRUNCATED"}:
        return None
    # 17 点只作为最早检查时间。未发布的日线给来源留出通常的更新时间。
    minutes = 60 if reason in {"EMPTY", "NOT_PUBLISHED"} else 5
    due = max(at + timedelta(minutes=minutes), _after(exc, at))
    return due.isoformat() if due < deadline else None


def query_lock(proofs, query):
    # Windows 首次并发创建目录时，先固定父目录，再核同一个锁文件，避免解析尚未创建的路径。
    directory = proofs.directory / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    check(directory.resolve(strict=True) == directory)
    path = directory / (digest(query) + ".lock")
    check(not path.is_symlink() and not path.is_junction())
    return file_write_lock(path, timeout_error="READY_INDEX_BUSY")


def source_request(proofs, grant, clock, operation, *, deadline=None):
    """同一授权的 index_daily 共用限流时刻。已收原件走本地重放，不进入该锁。"""
    key = digest(["index_daily", grant["version"]])
    state = proofs.path("throttle", key)
    with query_lock(proofs, ["source", key]):
        current = clock().astimezone(ZONE)
        check(not deadline or current < deadline, "LATE")
        if location_exists(state):
            previous = read(state)
            check(previous["key"] == key, "VERSION_CHANGED")
            resume = datetime.fromisoformat(previous["retry_at"])
            if current < resume:
                retry_at = resume.isoformat() if not deadline or resume < deadline else None
                raise Deferred(dict(reason=previous["reason"], attempts=0, retry_at=retry_at))
        try:
            return operation()
        except ERRORS as exc:
            reason = _reason(exc)
            explicit = isinstance(exc, httpx.HTTPStatusError) and "Retry-After" in exc.response.headers
            if reason == "RATE_LIMITED" or (reason == "NETWORK_ERROR" and explicit):
                now = clock().astimezone(ZONE)
                resume = max(now + timedelta(minutes=5), _after(exc, now))
                save(state, dict(key=key, reason=reason, retry_at=resume.isoformat()),
                     replace=True, share_materials=False)
            raise


def attempt(proofs, query, grant, deadline, clock, fetch, *, throttle_proofs=None, before_attempt=None, provider=None):
    """持锁调用。成功件由原有版本库负责重放。失败只留原因和下一次允许取件的时刻。"""
    # 此时已查过本地回执。停用接口不排队、不消费尝试次数，也不激活旧重试。
    api = query.get("request", query).get("api")
    if api is not None:
        check(tushare_access.is_free(api), "PAID_API_DISABLED")
    key = digest([query, grant["version"]])
    path = proofs.path("attempts", key)
    current = clock().astimezone(ZONE)
    check(current < deadline, "LATE")
    count = 0
    if location_exists(path):
        prior = read(path)
        count = prior["attempts"]
        check(prior["reason"] != "OBSERVED", "VERSION_CHANGED")
        check(prior["key"] == key and type(count) is int and 1 <= count <= LIMIT
              and stamp(prior["attempted_at"]) <= stamp(current), "VERSION_CHANGED")
        if count >= LIMIT or not prior["retry_at"] or stamp(current) < stamp(prior["retry_at"]):
            raise Deferred(prior)
    count += 1
    record = {}

    def mark():
        # 入口限流时不消耗单个缺件的取件次数。真正开始后中断也占一次。
        if before_attempt is not None:
            before_attempt()
        at = clock().astimezone(ZONE)
        check(at < deadline, "LATE")
        record.update(key=key, attempts=count, attempted_at=at.isoformat(), reason="NETWORK_ERROR",
                      retry_at=_retry("NETWORK_ERROR", at, count, None, deadline))
        save(path, record, replace=True, share_materials=False)

    def start():
        if not hasattr(provider, "before_send"):
            mark()
            return fetch()
        # 统一限频可能等待。扣额后、真实发包前再核范围和时间，未发包不记尝试。
        previous = provider.before_send

        def before_send():
            if previous:
                previous()
            mark()

        provider.before_send = before_send
        try:
            result = fetch()
            check(bool(record), "UNVERIFIED")
            return result
        finally:
            provider.before_send = previous

    try:
        result = source_request(throttle_proofs or proofs, grant, clock, start, deadline=deadline)
    except ERRORS as exc:
        if not record:
            raise
        reason = _reason(exc)
        now = clock().astimezone(ZONE)
        record.update(reason=reason, retry_at=_retry(reason, now, count, exc, deadline))
        save(path, record, replace=True, share_materials=False)
        raise Deferred(record) from None
    record.update(reason="OBSERVED", retry_at=None, raw_sha256=result["sha256"])
    save(path, record, replace=True, share_materials=False)
    return result
