"""008888 在证监会统一信披平台的个人查询范围。登记、公开下载和业务采纳分别核实。"""

import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.integrations import fund_008888_eid_nav as nav
from app.models.fund import NavDaily, SourceRegistry
from app.repositories.fund_sync import valid_source_grant
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, ROOT, now, read, save
from app.services.material_content import source_bytes
from app.services.material_file_access import file_write_lock

CODE = nav.CODE
SOURCE = "CSRC_EID_008888"
KIND = "PERSONAL_FUND_DISCLOSURE"
BASE = "https://eid.csrc.gov.cn/fund/disclose/"
NOTICE = BASE + "advanced_search_report.do"
APIS = {"fund_nav": nav.URL, "fund_div": NOTICE}
HOME = PROJECT / ".local-runs" / "008888-eid"
RATE = 12
DAYS = 365
PDF_LIMIT = 6 * 1024 * 1024
POLICY = dict(fund=CODE, parent="008887", share="C", purpose="LOCAL_NONCOMMERCIAL_RESEARCH_ONLY",
              scope="NAV_AND_DISTRIBUTION_REVIEW", raw_export=False, provider_api_contract=False,
              free_query="https://www.csrc.gov.cn/csrc/c100028/c1000699/content.shtml",
              terms="https://www.csrc.gov.cn/csrc/c100227/c1362477/content.shtml",
              automation="https://www.nda.gov.cn/sjj/zwgk/zcjd/0317/20260317163014624457168_pc.html",
              paths=APIS, report_ids=["866996", "1454356", "1565888"], checked_on="2026-12-24",
              local_per_minute=RATE, local_retention_days=DAYS)


def _scope(owner, key, verified):
    return canonical(dict(POLICY, owner_hash=owner, source_id=str(key), verified=stamp(verified)))


def valid(row):
    """附加核对本机本人、范围和版本。正常运行不创建、修复或续开登记。"""
    from app.services.fund_ready_index_precision import owner_id

    if row is None or row.source_kind != KIND or not row.authorization_verified_at:
        return False
    try:
        scope = _scope(digest(owner_id()), row.source_id, row.authorization_verified_at)
    except (ValueError, TypeError, KeyError, FileNotFoundError):
        return False
    return (valid_source_grant(row, code=SOURCE, scope=scope) and row.authorized_api_names == list(APIS)
            and row.rate_limit_per_minute == RATE and row.retention_days == DAYS)


def register_reviewed_source():
    """本人已确认个人使用并实际查阅披露平台条款后显式调用一次。"""
    from app.services.fund_008888_quotes import _owner
    from app.services.simulation_recovery import check_storage

    check_storage()
    owner, key, at = _owner(), uuid4(), now()
    with Session(get_engine()) as session, session.begin():
        row = session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == SOURCE))
        if row is not None:
            if not valid(row):
                raise PermissionError("EID_EXISTING_GRANT_REVIEW")
            return "UNCHANGED"
        row = SourceRegistry(source_id=key, source_code=SOURCE, source_kind=KIND,
                             display_name="证监会统一信披平台（008888 净值与收益分配核查）",
                             license_scope=_scope(owner, key, at), rate_limit_per_minute=RATE,
                             retention_days=DAYS, authorized_api_names=list(APIS), enabled=True,
                             authorization_verified_at=at)
        session.add(row)
        session.flush()
        if not valid(row) or owner != _owner():
            raise PermissionError("EID_GRANT_CHANGED")
    return "ADDED"


def _access_path(grant):
    return HOME / ("access-" + grant.fingerprint + ".json")


def access(grant, at):
    path = _access_path(grant)
    state = read(path) if path.exists() else dict(times=[], until=None)
    if state["until"] is not None and at < datetime.fromisoformat(state["until"]):
        return False
    return True


def _request(grant, url, args, limit, guard):
    from app.services.fund_008888_quotes import _owner
    from app.services.fund_f03_nav_source import SourceIssue
    from app.services.fund_ready_index_window import _after

    guard()
    if grant.source != SOURCE or grant.rate != RATE or not _owner():
        raise SourceIssue("NO_PERMISSION")
    path = _access_path(grant)
    with file_write_lock(HOME / "public.lock", timeout_error="EID_QUERY_BUSY"):
        guard()
        at = now()
        if not access(grant, at):
            raise SourceIssue("DENIED")
        state = read(path) if path.exists() else dict(times=[])
        times = [v for v in state["times"] if datetime.fromisoformat(v) > at - timedelta(minutes=1)]
        if len(times) >= RATE:
            raise SourceIssue("RATE_LIMITED")
        times.append(at.isoformat())
        save(path, dict(times=times, until=None), replace=True, share_materials=False)
        with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as http:
            with http.stream("GET", url, params=args or None, headers={"Accept-Encoding": "identity"}) as response:
                status = response.status_code
                if status != 200:
                    if status in (401, 403, 429, 451) or "Retry-After" in response.headers:
                        until = datetime.max.replace(tzinfo=at.tzinfo)
                        if status not in (401, 403, 451):
                            error = httpx.HTTPStatusError("EID", request=response.request, response=response)
                            until = max(at + timedelta(days=1), _after(error, at))
                        save(path, dict(times=times, until=until.isoformat(), http=status),
                             replace=True, share_materials=False)
                    response.raise_for_status()
                    raise SourceIssue("HTTP_FAILED")
                raw = bytearray()
                for part in response.iter_bytes(chunk_size=16384):
                    if len(raw) + len(part) > limit:
                        raise SourceIssue("TRUNCATED")
                    raw.extend(part)
                seen = now()
        if not raw or at > seen or seen > now():
            raise SourceIssue("EID_RESPONSE_INVALID")
        guard()
        return bytes(raw), 200, seen


def download(grant, api, params, guard):
    from app.integrations import fund_008888_eid_div as div
    from app.services.fund_f03_nav_source import SourceIssue

    if api not in APIS or api not in grant.apis or div.URL != NOTICE:
        raise SourceIssue("NO_PERMISSION")
    adapter = nav if api == "fund_nav" else div
    try:
        dates = adapter.validate_params(params)
        end = dates[1] if api == "fund_nav" else dates[-1]
        if end > now().date():
            raise ValueError("FUTURE_DATE")
    except (KeyError, ValueError, TypeError) as exc:
        raise SourceIssue("WRONG_SHARE_OR_DAY") from exc
    return _request(grant, APIS[api], params, adapter.LIMIT, guard)


def _page(pages, api, args):
    raw = pages.get(SOURCE, api, args)
    receipt = pages.receipts[-1]
    if (receipt["source"] != SOURCE or receipt["api"] != api or receipt["params"] != args
            or receipt["sha256"] != sha256(raw).hexdigest()):
        raise RuntimeError("EID_PAGE_CHANGED")
    return raw, datetime.fromisoformat(receipt["received_at"])


def fetch_nav(pages, symbol, first, last):
    from app.services.fund_f03_nav_source import SourceIssue

    if symbol != CODE + ".OF":
        raise SourceIssue("WRONG_SHARE")
    try:
        return nav.collect(first, last, lambda args: _page(pages, "fund_nav", args))
    except ValueError as exc:
        raise SourceIssue("EID_NAV_REVIEW") from exc


def check_dividends(pages, through):
    from app.integrations import fund_008888_eid_div as div
    from app.services.fund_f03_nav_source import SourceIssue

    try:
        result = div.collect(through, lambda args: _page(pages, "fund_div", args))
    except ValueError as exc:
        raise SourceIssue("EID_DIVIDEND_REVIEW") from exc
    if (result["fund_code"] != CODE or result["through"] != through.isoformat()
            or result["parent_code"] != "008887" or result["fund_id"] != 7516):
        raise SourceIssue("WRONG_SHARE")
    result["reports"] = report_summary(pages.grants[SOURCE], pages.cutoff)
    return result


def notice_summary(review, responses, cutoff):
    """执行报告只展示同一批已核的公告检索，不将它标为分红实施回执。"""
    from app.integrations import fund_008888_eid_div as div

    try:
        through = date.fromisoformat(review["through"])
        queries = review["queries"]
        if (review["fund_code"] != CODE or review["parent_code"] != "008887" or review["fund_id"] != 7516
                or review["flags"] or review["status"] != "NO_MATCHING_NOTICE"
                or str(through) != cutoff[:10] or len(queries) != len(div.SEARCHES)):
            return None
        for (code, category), req, observed in zip(div.SEARCHES, responses, queries, strict=True):
            args = div.params(code, category, div.CONTROL_DAY if category == div.CONTROL else through)
            if (req["source"] != SOURCE or req["http"] != 200 or req["params"] != args
                    or (observed["code"], observed["category"]) != (code, category)
                    or req["sha256"] != observed["sha256"] or not re.fullmatch("[a-f0-9]{64}", req["sha256"])
                    or req["received_at"] != observed["received_at"]):
                return None
        reports = review["reports"]
        confirmed = reports.get("through") if reports["status"] == "NO_DISTRIBUTION_IN_REPORTS" else None
        return dict(queries=len(queries), through=str(through), reports_through=confirmed)
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def bind_receipts(session, before, values, result):
    """同一事务内重放收到的原件。收件时刻仅为公开时间上界，不推测公告日。"""
    grant = before.grants[SOURCE]
    session.flush()
    received = {}
    for proof in result["receipts"]:
        if proof["source"] != SOURCE or proof["api"] != "fund_nav":
            continue
        seen = datetime.fromisoformat(proof["received_at"])
        checksum = proof["sha256"]
        if (proof["http"] != 200 or not grant.verified <= seen <= now()
                or not re.fullmatch("[a-f0-9]{64}", checksum)):
            raise RuntimeError("EID_NAV_RECEIPT")
        raw = source_bytes(ROOT / "raw" / (checksum + ".json"))
        if sha256(raw).hexdigest() != checksum:
            raise RuntimeError("EID_NAV_HASH")
        records, _ = nav.parse(raw, *nav.validate_params(proof["params"]), seen)
        for row in records:
            if row.nav_date in received:
                raise RuntimeError("EID_NAV_OVERLAP")
            received[row.nav_date] = (row, seen)
    stored = session.scalars(select(NavDaily).where(
        NavDaily.fund_code == CODE, NavDaily.source_id == before.source_ids[SOURCE],
        NavDaily.nav_date.in_([v.nav_date for v in values])).with_for_update())
    by_day = {r.nav_date: r for r in stored}
    for row in values:
        target = by_day[row.nav_date]
        parsed, seen = received[row.nav_date]
        if (parsed != row or row.fund_code != CODE or target.content_hash != row.content_hash
                or target.unit_nav != row.unit_nav or target.accumulated_nav != row.accumulated_nav
                or target.ann_date is not None or seen > target.created_at):
            raise RuntimeError("EID_NAV_READBACK")
        if target.source_published_at is None:
            target.source_published_at = seen
        elif target.source_published_at != seen:
            raise RuntimeError("EID_NAV_FIRST_SEEN_CHANGED")
    result["eid_visibility_basis"] = "RECEIVED_BY"


def report_summary(grant, cutoff):
    """仅重用本机验过的固定报告。收到时刻晚于截点或授权改变时拒绝采用。"""
    from app.integrations import fund_008888_eid_reports as reports
    from app.services.original_downloads import lookup_original

    path = HOME / "reports.json"
    if not path.exists():
        return dict(status="NOT_COLLECTED")
    data = read(path)
    if data["grant"] != grant.fingerprint:
        return dict(status="GRANT_REVIEW")
    rows = data["items"]
    if [item["report_id"] for item in rows] != POLICY["report_ids"]:
        raise ValueError("EID_REPORT_SCOPE")
    for item in rows:
        key = item["report_id"]
        original = lookup_original(reports.REPORTS[key], "pdf", PDF_LIMIT, version=key)
        if original is None:
            raise ValueError("EID_REPORT_MISSING")
        raw, proof = original
        seen = datetime.fromisoformat(proof["received_at"])
        if not grant.verified <= seen <= cutoff or now() >= seen + timedelta(days=grant.retention):
            return dict(status="TIME_REVIEW")
        if (proof["sha256"] != item["sha256"] or sha256(raw).hexdigest() != item["sha256"]
                or item["request_hash"] != proof["request_hash"] or item["received_at"] != proof["received_at"]
                or not reports.matches(key, item)):
            raise ValueError("EID_REPORT_HASH")
    return dict(status="NO_DISTRIBUTION_IN_REPORTS", start=rows[0]["start"], through=rows[-1]["through"],
                proof=digest(data), count=len(rows))


def collect_reports(guard):
    """只在本次接入时补三份定期报告。同一版本复用公共原件仓库，日常路径不重复下载。"""
    from app.integrations import fund_008888_eid_reports as reports
    from app.services import fund_f03_nav as market
    from app.services.original_downloads import fetch_original

    with Session(get_engine()) as session:
        grant = market._grant(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == SOURCE)))

    def check():
        guard()
        if not grant or not market._current_grant(get_engine(), grant, "fund_div"):
            raise PermissionError("EID_GRANT_CHANGED")

    check()
    items = []
    for key in POLICY["report_ids"]:
        check()
        url = BASE + "instance_show_pdf_id.do?instanceid=" + key
        if reports.REPORTS[key] != url:
            raise ValueError("EID_REPORT_SOURCE")
        raw, proof = fetch_original(url, "pdf", PDF_LIMIT,
                                    lambda url=url: _request(grant, url, {}, PDF_LIMIT, check)[0],
                                    version=key, validate=lambda raw, key=key: reports.parse(key, raw))
        row = reports.parse(key, raw)
        if not grant.verified <= datetime.fromisoformat(proof["received_at"]) <= now():
            raise ValueError("EID_REPORT_TIME")
        items.append(dict(row, pages=list(row["pages"]), report_id=key, request_hash=proof["request_hash"],
                          received_at=proof["received_at"]))
    check()
    data = dict(grant=grant.fingerprint, items=items)
    path = HOME / "reports.json"
    if not path.exists():
        save(path, data, share_materials=False)
    if read(path) != data:
        raise ValueError("EID_REPORT_READBACK")
    return report_summary(grant, now())
