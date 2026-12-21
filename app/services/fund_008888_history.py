"""008888 试跑前只读核查。仅显式 acquire 收取冻结组的当前版本，不入业务库、不改旧轮。"""

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from time import monotonic

import httpx
from pypdf import PdfReader
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.integrations.tushare import TushareIntegrationError, _to_fund_nav
from app.models.fund import FundShareClass, NavDaily, SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_nav import _current_grant, _grant
from app.services.fund_f03_nav_source import Pages, SourceIssue, _ts_rows, fetch_dividends
from app.services.fund_rating_market_review import fee_profile
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_source import RawArchive, plain
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_stage3_terms import PBC, rates
from app.services.material_content import document_pdfium
from app.services.material_file_access import file_write_lock
from app.services.original_downloads import lookup_original
from app.services.shared_extraction import native_pdf_pages

CODE, TARGET = "008888", "159995"
PEERS = ("012630", "012970")
SYMBOLS = {CODE: "008888.OF", "012630": "012630.OF", "012970": "012970.OF", TARGET: "159995.SZ"}
START, AS_OF = "2023-11-30", "2026-11-30"
# 本次查变窗口只用于定位版本，不是基金公告时刻或定时任务截点。
OBSERVATION = datetime(2026, 12, 17, 20, 30, tzinfo=ZONE)
NEXT_MONTH = datetime(2027, 1, 1, tzinfo=ZONE)
MONTHLY = "5cd6e14f99f5750f9e4ed0375e3240a03a76aeb2ccca71621b5475e91664da70"
ROOT = PROJECT / ".local-runs" / "f03-nav-receipts"
SEAL = ROOT / "008888-202611-preflight.json"
SUMMARY = "71e647b0fca2b751bb15d628fa705cc979cb755a21723d809c9a8318927c6aa7"
SUMMARY_URL = "https://fund.chinaamc.com/upload/resources/file/2026/05/29/3a0f29a4a8154ff9bdecf823e43ea52e.pdf"
PUBLISHED = "2026-05-29"
BENCHMARK = "国证半导体芯片指数收益率×95%+人民币活期存款税后利率×5%"
FEES = ("purchase_fee", "redemption_365", "annual_operation_fee", "share_terms")
HISTORICAL_PROVIDERS = ("CHINAAMC", "EASTMONEY_FUND", "CNINFO", "PBC")


def _require(ok, key):
    if not ok:
        raise ValueError("HISTORY_008888_" + key)


def _calendar():
    days = [str(d) for d in calendar()[0] if START <= str(d) <= AS_OF]
    _require(len(days) == len(set(days)) == 726 and days == sorted(days)
             and days[0] == START and days[-1] == AS_OF, "CALENDAR")
    return days


def _inputs(at):
    item = read(archive_root() / "pipeline/monthly-input-reviews/2026-11/008888.json")
    inputs = item["r5_inputs"]
    perf = inputs["performance"]
    _require(digest(inputs) == MONTHLY and all(v["fund_code"] == CODE and v["as_of_date"] == AS_OF
                                               for v in (item, inputs, perf))
             and item["share_class"] == perf["share_class"] == "C"
             and all(stamp(v["verified_at"]) <= stamp(at) for v in (inputs, perf))
             and all(inputs["sources"].get(k) == ref for k, ref in perf["sources"].items()), "DOSSIER")
    return item


def _archive(inputs, keys, at):
    refs = {k: inputs["sources"][k] for k in keys}
    _require(all(stamp(r["acquired_at"]) <= stamp(at) for r in refs.values()), "OBSERVED_LATER")
    return RawArchive(dict(inputs, sources=refs), archive_root())


def _old(inputs, at, days):
    """旧版仅用于核对同一份额的数值更正。不能用当前授权为旧请求补签。"""
    perf = inputs["performance"]
    group = perf["cohort_ref"]
    keys = [group]
    for code in (CODE, *PEERS):
        spec = perf["funds"][code]
        keys.extend([*spec["nav_refs"], *spec["dividend_refs"]])
    archive = _archive(inputs, keys, at)
    cohort = archive.json(group)
    _require(cohort["peers"] == list(PEERS) and CODE in cohort["target_all_share_classes_excluded"]
             and stamp(cohort["frozen_at"]) <= stamp(at)
             and {r["ts_code"] for r in cohort["funds"] if r["market"] == "O"} >= {SYMBOLS[p] for p in PEERS},
             "COHORT")
    previous = {}
    for code in (CODE, *PEERS):
        spec = perf["funds"][code]
        table = {}
        for field, api in (("nav_refs", "fund_nav"), ("dividend_refs", "fund_div")):
            for key in spec[field]:
                ref = archive.original(key)
                _require(ref["api_name"] == api and ref["url"] == "https://api.tushare.pro"
                         and ref["params"] == ref["params_without_credentials"]
                         and ref["params"]["ts_code"] == SYMBOLS[code], "ARCHIVE_BINDING")
                rows = archive.table(key, symbol=SYMBOLS[code])
                if api == "fund_div":
                    _require(not rows, "OLD_DIVIDEND_CHANGED")
                    continue
                for row in rows:
                    nav = _to_fund_nav(row)
                    day = str(nav.nav_date)
                    _require(day not in table, "ARCHIVE_DUPLICATE")
                    table[day] = (nav.unit_nav, nav.accumulated_nav)
        _require(set(days) <= table.keys(), "OLD_GAPS")
        previous[code] = {d: table[d] for d in days}
    return previous


def _catalog(archive, key):
    ref = archive.original(key)
    catalog = archive.json(key)
    rows = catalog["Data"]
    days = [r["PUBLISHDATEDesc"] for r in rows]
    _require(ref["url"] == "https://api.fund.eastmoney.com/f10/JJGG"
             and ref["params_without_credentials"] == dict(fundcode=CODE, pageIndex=1, pageSize=100, type=0)
             and datetime.fromisoformat(ref["acquired_at"]).astimezone(ZONE).date() > date.fromisoformat(AS_OF)
             and catalog["ErrCode"] == 0 and catalog["PageIndex"] == 1
             and len(rows) == min(100, catalog["TotalCount"]) and len({r["ID"] for r in rows}) == len(rows)
             and all(r["FUNDCODE"] == CODE and str(date.fromisoformat(d)) == d == r["PUBLISHDATE"][:10]
                     for r, d in zip(rows, days, strict=True)) and days == sorted(days, reverse=True)
             and days[-1] < PUBLISHED and days[0] <= AS_OF, "CATALOG")
    original = [r["TITLE"] for r in rows if r["PUBLISHDATEDesc"] == PUBLISHED]
    _require(any("联接C" in t and "产品资料概要" in t for t in original) and any("招募说明书" in t for t in original),
             "FEE_LISTING")
    changes = ("费用", "费率", "降费", "招募说明书", "基金合同", "产品资料概要", "份额类别", "销售服务费")
    _require(not any(any(word in r["TITLE"] for word in changes) for r in rows
                     if PUBLISHED < r["PUBLISHDATEDesc"] <= AS_OF), "FEE_CHANGE_REVIEW")


def _fees(item, at):
    inputs = item["r5_inputs"]
    catalog, = inputs["current_catalog_refs"]
    quarterly = inputs["performance"]["funds"][CODE]["contract_report_ref"]
    prospectus, = [k for k, r in inputs["sources"].items()
                   if r.get("published_on") == PUBLISHED and item["legal_name"] + "招募说明书" in r.get("title", "")]
    listing = _archive(inputs, (catalog, prospectus, quarterly), at)
    _catalog(listing, catalog)
    ref = inputs["sources"][SUMMARY]
    _require(ref["sha256"] == SUMMARY and ref["url"] == SUMMARY_URL and ref["published_on"] == PUBLISHED
             and ref["archive_kind"] == "ORIGINAL" and ref["format"] == "pdf"
             and stamp(ref["acquired_at"]) <= stamp(at), "SUMMARY")
    original = lookup_original(SUMMARY_URL, "pdf", 2_000_000)
    _require(original is not None, "ORIGINAL_NEEDED")
    raw, meta = original
    _require(sha256(raw).hexdigest() == meta["sha256"] == SUMMARY and len(raw) == meta["byte_count"]
             and stamp(meta["received_at"]) <= stamp(at), "ORIGINAL_OR_TIME")
    pdf = PdfReader(BytesIO(raw))
    _require(len(pdf.pages) == 6, "SUMMARY_VERSION")
    body = "".join(page.extract_text() for page in pdf.pages[:4])
    normalized = plain(body)
    listing.original(prospectus)
    supporting = listing.json(prospectus)["data"]["notice_content"]
    terms = plain(supporting)
    quarter_text = plain(listing.body(quarterly))
    _require(listing.original(quarterly)["published_on"] == "2026-10-27"
             and quarter_text.startswith(item["legal_name"] + "2026年第3季度报告")
             and CODE in quarter_text and BENCHMARK in quarter_text, "Q3_BASIS")
    _require("下属基金代码008888" in normalized and "联接C)基金产品资料概要" in normalized
             and BENCHMARK in normalized and BENCHMARK in terms and terms.startswith(item["legal_name"])
             and "N<7天1.50%-赎回费N>=7天0.00%" in normalized
             and "销售服务费固定费率0.30%" in normalized
             and "C类基金份额的销售服务费年费率为0.30%" in terms
             and "持有期限<7天1.50%持有期限≥7天0.00%" in terms, "TERMS")
    base = "按前一日基金资产净值扣除基金资产中目标ETF份额所对应资产净值后剩余部分的年费率计提。"
    _require("管理费" + base + "0.50%" in normalized and "托管费" + base + "0.10%" in normalized, "FEE_BASE")
    # 使用原有费率解析器的纯计算部分，避免只读复算时新建提取缓存。
    result = fee_profile.__wrapped__(body, code=CODE, share_class="C", legal_name=item["legal_name"],
                                     supporting_text=supporting)
    _require(result["published_on"] == PUBLISHED and result["fees"] == dict(
        subscription="0", redemption="0", operating_cost="0.009", subscription_mode="EXTERNAL"), "FEE_PROFILE")
    return dict(status="MONTHLY_TERMS_CHECKED", as_of=AS_OF, published_on=PUBLISHED, version=SUMMARY,
                supporting=prospectus, catalog=catalog, quarterly=quarterly, received_at=meta["received_at"],
                pages=[1, 2, 3, 4],
                purchase_pct="0", redemption_lt_7d_pct="1.50", redemption_365_pct="0",
                annual_operating_pct="0.90", management_pct="0.50", custody_pct="0.10", service_pct="0.30",
                fees_exclude_target=["management", "custody"], additive=False, full_contract_verified=False)


def _cash(inputs, at):
    perf = inputs["performance"]
    table, index = (perf[key] for key in ("cash_rate_ref", "cash_rate_directory_ref"))
    arc = _archive(inputs, (table, index), at)
    _require(arc.original(table)["url"] == PBC + "2968995/index.html"
             and arc.original(index)["url"] == PBC + "index.html", "CASH_SOURCE")
    cash = rates(arc.body(table), arc.body(index))
    return dict(status="CONTRACT_DAILY_BASIS_UNVERIFIED", annual_reference_pct=cash["annual_pct"]["demand"],
                published_on=cash["published_on"], version=table, directory=index, contract_weight_pct=5,
                after_tax_series_verified=False, usable_dates=0)


def _period_text(text, code, title, year, *, three_years=False):
    first_day = year + "年0?1月0?1日"
    last_day = "0?6月30日" if year == "2026" else "12月31日"
    _require(text.startswith(plain(title)) and code in text and re.search(
        "报告期自" + first_day + "起至(?:" + year + "年)?" + last_day + "止", text), "REPORT_SCOPE")
    if three_years:
        _require("过去三年基金的利润分配情况本基金过去三年无利润分配事项。" in text, "DISTRIBUTION_RANGE")
    else:
        _require(re.search("本基金本报告期(?:内)?(?:未进行利润分配|无利润分配事项)[,。]", text)
                 and re.search("利润分配情况(?:本基金本报告期(?:内)?(?:未进行利润分配|无利润分配事项)|注:无)。",
                               text), "DISTRIBUTION_STATEMENT")


def _distribution(inputs, code, at):
    """只采纳逐年明确的报告原文。目标 ETF 年报另有明确的过去三年说明。"""
    interim = inputs["book_refs"][code]
    refs = inputs["sources"]
    issuer = refs[interim]["title"].removesuffix("2026年中期报告")
    keys = {"2026": interim}
    for year in (("2025",) if code == TARGET else ("2023", "2024", "2025")):
        key, = [k for k, ref in refs.items() if ref.get("title") == issuer + year + "年年度报告"
                and ref["format"] == ("pdf" if code == TARGET else "json")]
        keys[year] = key
    archive = _archive(inputs, keys.values(), at)
    for year, key in keys.items():
        ref = archive.original(key)
        _require((year + ("-06-30" if year == "2026" else "-12-31")) < ref["published_on"] <= AS_OF
                 and ref["url"].startswith(("https://np-cnotice-stock.eastmoney.com/api/content/ann?",
                                            "https://static.cninfo.com.cn/finalpage/")), "REPORT_SOURCE")
        if ref["format"] == "pdf":
            # 同版提取页只读，不为离线复算创建新的解析缓存。
            body = "".join(native_pdf_pages(archive.raw[key], reader=lambda raw: document_pdfium(raw), limit=10))
        else:
            body = archive.body(key)
        normalized = plain(body)
        _period_text(normalized, code, ref["title"], year, three_years=code == TARGET and year == "2025")
        if code == TARGET and year == "2026":
            _require("2026年7月6日(份额拆分权益登记日)进行了基金份额拆分,拆分比例为1:2。" in normalized
                     and "拆分前基金份额总额为11,195,563,006.00份,拆分后基金份额总额为22,391,126,012.00份"
                     in normalized, "SPLIT")
    return dict(through="2026-06-30", reports=len(keys), version=digest(keys), interim=interim,
                sources=list(keys.values()))


def _permission(row, owner, field, code, resource, basis, start, end, received, cutoff, current):
    """逐份核对本机每个用途和适用期间。可读的公告与本机行情许可均不授予转载再利用权。"""
    from app.services.fund_stage4_rating_access import _unique

    if not row:
        return False
    try:
        terms = json.loads(row["license_scope"], object_pairs_hook=_unique)
        rule = dict(fund_code=CODE, purpose="RATING", resource=resource, entity="fund:" + code,
                    market="CN", field=field, basis=basis)
        seen = datetime.fromisoformat(received)
        return (row["enabled"] is True and resource in row["authorized_api_names"]
                and isinstance(row["authorized_api_names"], list)
                and type(row["rate_limit_per_minute"]) is int and row["rate_limit_per_minute"] > 0
                and type(row["retention_days"]) is int and row["retention_days"] > 0
                and terms["owner_hash"] == owner and terms["use"] == "AUTHORIZED_RESEARCH_REPLAY"
                and terms["store_original"] is True and terms["recheck"] is True
                and isinstance(terms["permissions"], list) and rule in terms["permissions"]
                and stamp(row["authorization_verified_at"]) <= stamp(terms["valid_from"]) <= stamp(seen)
                <= stamp(cutoff) <= stamp(current) < stamp(terms["expires_at"])
                and date.fromisoformat(terms["period_from"]) <= date.fromisoformat(start)
                <= date.fromisoformat(end) <= date.fromisoformat(terms["period_through"])
                and seen + timedelta(days=row["retention_days"]) > current)
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def _rights(session, cutoff):
    rows = session.execute(select(SourceRegistry.__table__).where(
        SourceRegistry.source_code.in_(HISTORICAL_PROVIDERS))).mappings()
    return {row["source_code"]: row for row in rows}, digest(owner_id()), cutoff, now()


def _can_reuse(rights, inputs, code, report):
    if not report:
        return False
    registries, owner, cutoff, at = rights
    key = "dividend" if code == CODE else "dividend:" + code
    for sha in report["sources"]:
        ref = inputs["sources"][sha]
        source = "CNINFO" if ref["format"] == "pdf" else "EASTMONEY_FUND"
        if not _permission(registries.get(source), owner, key, code, "REPORT_BODY", "PROFIT_DISTRIBUTION",
                           START, report["through"], ref["acquired_at"], cutoff, at):
            return False
    return bool(report["sources"])


def _fee_permissions(rights, inputs, fees):
    if fees["status"] != "MONTHLY_TERMS_CHECKED":
        return []
    registries, owner, cutoff, at = rights
    resources = [("CHINAAMC", "PRODUCT_SUMMARY", fees["received_at"]),
                 ("EASTMONEY_FUND", "NOTICE_CATALOG", inputs["sources"][fees["catalog"]]["acquired_at"]),
                 ("EASTMONEY_FUND", "REPORT_BODY", inputs["sources"][fees["supporting"]]["acquired_at"]),
                 ("EASTMONEY_FUND", "REPORT_BODY", inputs["sources"][fees["quarterly"]]["acquired_at"])]
    return [field for field in FEES if all(_permission(registries.get(provider), owner, field, CODE, api,
            "C_SHARE_FEES", AS_OF, AS_OF, received, cutoff, at) for provider, api, received in resources)]


def _grant_info(session):
    grant = _grant(session.scalar(select(SourceRegistry).where(
        SourceRegistry.source_code == TS).execution_options(populate_existing=True)))
    symbol = session.scalar(select(FundShareClass.source_fund_code).where(
        FundShareClass.fund_code == CODE, FundShareClass.source_code == TS))
    _require(symbol == SYMBOLS[CODE], "REGISTERED_SHARE")
    return grant


def _no_fetch(*args):
    raise SourceIssue("NOT_COLLECTED")


def _nav(pages, symbol):
    rows = _ts_rows(pages, "fund_nav", dict(ts_code=symbol, start_date=START.replace("-", ""),
                                           end_date=OBSERVATION.strftime("%Y%m%d")), limit=1000)
    table = {}
    try:
        for row in rows:
            point = _to_fund_nav(row)
            day = str(point.nav_date)
            if point.ts_code != symbol or not START <= day <= str(OBSERVATION.date()):
                raise SourceIssue("WRONG_SHARE_OR_DAY")
            if day in table:
                raise SourceIssue("DUPLICATE_NAV")
            if not point.unit_nav.is_finite() or point.unit_nav <= 0 or not point.accumulated_nav \
                    or not point.accumulated_nav.is_finite() or point.accumulated_nav <= 0:
                raise SourceIssue("INVALID_NAV")
            table[day] = point
    except TushareIntegrationError as exc:
        raise SourceIssue("FORMAT_CHANGED") from exc
    return table


def _read_page(grant, code, api, guard, transport):
    if not grant or grant.source != TS or api not in grant.apis or grant.verified > OBSERVATION:
        raise SourceIssue("NO_PERMISSION")
    pages = Pages(ROOT, OBSERVATION, {TS: grant}, transport, guard)
    if api == "fund_nav":
        result = _nav(pages, SYMBOLS[code])
    else:
        result = fetch_dividends(pages, SYMBOLS[code])
    times = [datetime.fromisoformat(p["received_at"]) for p in pages.receipts]
    _require(times and min(times) >= OBSERVATION, "COLLECTION_TIME")
    return result, dict(received_at=max(times).astimezone(ZONE).isoformat(), pages=len(times),
                        receipt=digest([p["receipt_sha256"] for p in pages.receipts]),
                        requests=[p["request_sha256"] for p in pages.receipts])


class _Fetch:
    """校验每次物理请求，含客户端内部重试。遇拒绝、限流或到达上限不再访问。"""

    def __init__(self, engine):
        from app.services.tushare_fund_sync import TushareFundSyncService

        self.engine, self.client = engine, TushareFundSyncService()
        self.until, self.requests = monotonic() + 90, 0

    def guard(self):
        if monotonic() >= self.until:
            raise SourceIssue("BUDGET")

    def __call__(self, grant, api, params):
        def before():
            self.guard()
            if self.requests >= 8:
                raise SourceIssue("REQUEST_LIMIT")
            if not _current_grant(self.engine, grant, api):
                raise SourceIssue("GRANT_CHANGED")
            self.requests += 1

        try:
            response = self.client.read_market_page(api, params, rate=min(grant.rate, 200), before_request=before)
        except (httpx.HTTPError, TushareIntegrationError) as exc:
            raise SourceIssue("TRANSPORT_FAILED") from exc
        if not _current_grant(self.engine, grant, api):
            raise SourceIssue("GRANT_CHANGED")
        return response


def _session(engine):
    session = Session(engine)
    try:
        session.execute(text("SET TRANSACTION READ ONLY"))
        session.execute(text("SET LOCAL statement_timeout=2500"))
        _require(session.scalar(text("SHOW transaction_read_only")) == "on", "READ_ONLY")
        return session
    except BaseException:
        session.close()
        raise


def _binding(grant):
    return dict(owner_hash=digest(owner_id()), grant=grant.fingerprint, fund=CODE, symbols=SYMBOLS, purpose="RATING",
                start=START, as_of=AS_OF, observation=OBSERVATION.isoformat())


def _seal(engine, grant):
    """在实际复核时刻绑定已收原件，缺页时只保留单独原件，不倒签到查询时间。"""
    binding = _binding(grant)
    pages = {}
    for code in SYMBOLS:
        for api in ("fund_nav", "fund_div"):
            _, proof = _read_page(grant, code, api, lambda: None, _no_fetch)
            pages[code + "/" + api] = proof
    with _session(engine) as session:
        _require(_grant_info(session) == grant and binding == _binding(grant), "GRANT_CHANGED")
    record = dict(binding=binding, pages=pages)
    if not SEAL.is_file():
        save(SEAL, dict(record, checked_at=now().isoformat()), share_materials=False)
    stored = read(SEAL)
    _require(all(stored[k] == v for k, v in record.items()), "RECEIPT_CHANGED")
    return stored["checked_at"]


def acquire(*, existing_only=False):
    """仅在本次试跑前窗口显式调用。新版本保存到既有共用仓库，永远不补写旧批次。"""
    from app.services.prediction_trial_v2 import storage_check

    at = now()
    _require(at.date() == OBSERVATION.date() and at >= OBSERVATION, "ACQUISITION_WINDOW")
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    engine = get_engine()
    _old(_inputs(at)["r5_inputs"], at, _calendar())
    with _session(engine) as session:
        grant = _grant_info(session)
    _require(grant and grant.verified <= OBSERVATION and {"fund_nav", "fund_div"} <= grant.apis, "NO_GRANT")
    results, requests = {}, 0
    with file_write_lock(ROOT / "008888-preflight.lock", timeout_error="HISTORY_BUSY"):
        if existing_only or SEAL.is_file():
            return dict(requests=0, checked_at=_seal(engine, grant), production_writes=0, evidence_eligible=False)
        fetch = _Fetch(engine)
        try:
            held = False
            for code in SYMBOLS:
                for api in ("fund_nav", "fund_div"):
                    name = code + "/" + api
                    if held:
                        results[name] = "SOURCE_PAUSED"
                        continue
                    try:
                        value, _ = _read_page(grant, code, api, fetch.guard, fetch)
                        results[name] = "OBSERVED" if (value if api == "fund_nav" else value[1]) else "EMPTY_UNRESOLVED"
                    except SourceIssue as exc:
                        results[name] = str(exc)
                        held = str(exc) in {"DENIED", "RATE_LIMITED", "GRANT_CHANGED", "TRANSPORT_FAILED",
                                            "BUDGET", "REQUEST_LIMIT", "PROVIDER_REJECTED", "HTTP_FAILED"}
            requests = fetch.requests
        finally:
            fetch.client.close()
        checked = None
        if set(results.values()) <= {"OBSERVED", "EMPTY_UNRESOLVED"}:
            checked = _seal(engine, grant)
    return dict(requests=requests, outcomes=results, checked_at=checked, production_writes=0, evidence_eligible=False)


def _visible(point, cutoff):
    # 原响应仅给公告日期。当天缺具体时分时，不将当天公告当作本轮已知。
    return point.ann_date is not None and point.nav_date <= point.ann_date < cutoff.astimezone(ZONE).date()


def _read_back(grant, code, api, cutoff):
    if not grant or not SEAL.is_file():
        raise SourceIssue("NO_PERMISSION" if not grant else "NOT_COLLECTED")
    sealed = read(SEAL)
    if sealed["binding"] != _binding(grant):
        raise SourceIssue("GRANT_OR_SCOPE_CHANGED")
    value, receipt = _read_page(grant, code, api, lambda: None, _no_fetch)
    if sealed["pages"].get(code + "/" + api) != receipt:
        raise SourceIssue("RECEIPT_CHANGED")
    received = datetime.fromisoformat(receipt["received_at"])
    checked = datetime.fromisoformat(sealed["checked_at"])
    if not received <= checked <= cutoff:
        raise SourceIssue("AFTER_CUTOFF")
    return value, dict(receipt, checked_at=sealed["checked_at"])


def _saved(session, cutoff):
    rows = session.execute(select(NavDaily.nav_date, NavDaily.unit_nav, NavDaily.accumulated_nav).join(
        SourceRegistry).where(SourceRegistry.source_code == TS, NavDaily.fund_code == CODE,
                             NavDaily.nav_date.between(date.fromisoformat(START), OBSERVATION.date()),
                             NavDaily.created_at <= cutoff, NavDaily.updated_at <= cutoff)).all()
    result = {str(day): (unit, accumulated) for day, unit, accumulated in rows}
    _require(len(result) == len(rows), "DB_DUPLICATES")
    return result


def _compare(table, previous, saved, days, cutoff):
    conflicts, visible = set(), set()
    for day, point in table.items():
        value = (point.unit_nav, point.accumulated_nav)
        if (day in previous and value != previous[day]) or (day in saved and value != saved[day]):
            conflicts.add(day)
        elif _visible(point, cutoff):
            visible.add(day)
    return sorted(set(days) & visible), sorted(conflicts)


def _split(table):
    change = "2026-07-06"
    required = {"2026-07-03", change}
    return required <= table.keys() and all(
        row.unit_nav * (2 if day >= change else 1) == row.accumulated_nav == row.adjusted_nav
        for day, row in table.items())


def _one(code, grant, cutoff, days, old, saved, report):
    summary = dict(old_nav_dates=len(old), old_grant="NOT_PROVEN" if old else "NOT_APPLICABLE")
    table, eligible, conflicts, unadjusted = {}, [], [], False
    try:
        table, nav = _read_back(grant, code, "fund_nav", cutoff)
        eligible, conflicts = _compare(table, old, saved, days, cutoff)
        nav.update(rows=len(table), status="CONFLICT" if conflicts else "CHECKED" if len(eligible) == len(days)
                   else "PARTIAL" if table else "EMPTY_UNRESOLVED", eligible_dates=len(eligible),
                   missing_dates=len(days) - len(eligible), conflicts=len(conflicts), latest=max(table, default=None))
        if code == CODE:
            nav["database_through"] = max(saved, default=None)
            nav["latest_observations"] = {
                day: dict(unit=str(table[day].unit_nav), accumulated=str(table[day].accumulated_nav),
                          announced_on=str(table[day].ann_date), available=_visible(table[day], cutoff)
                          and day not in conflicts, in_database=day in saved)
                for day in ("2026-12-16", "2026-12-17") if day in table}
        if code == TARGET and report:
            unadjusted = _split(table)
            summary["split"] = dict(date="2026-07-06", ratio="1:2", notice=report["interim"],
                                    nav_consistent=unadjusted, initial_announcement_time_known=False)
    except SourceIssue as exc:
        nav = dict(status=str(exc), eligible_dates=0, missing_dates=len(days))
    summary["nav"] = nav
    coverage = []
    try:
        (events, count), proof = _read_back(grant, code, "fund_div", cutoff)
        proof.update(status="EMPTY_UNRESOLVED" if not count else "NOTICE_REVIEW_REQUIRED",
                     rows=count, implemented=sum(e.process_status == "实施" for e in events), zero_inferred=False)
        # 不靠空回包推断无分红。必须另有这只基金逐期明示的报告及相符的净值序列。
        if report and not count and not conflicts and (code != TARGET or unadjusted):
            interval = [d for d in days if d <= report["through"]]
            if set(interval) <= set(eligible) and all(
                    table[d].unit_nav == table[d].adjusted_nav == table[d].accumulated_nav
                    and table[d].accumulated_dividend in (None, Decimal(0)) for d in interval):
                coverage = interval
    except SourceIssue as exc:
        proof = dict(status=str(exc), zero_inferred=False)
    missing = sorted(set(days) - set(coverage))
    proof.update(covered_by_reports=len(coverage), unresolved=len(missing),
                 first_unresolved=missing[0] if missing else None, corroboration=report)
    summary["dividend"] = proof
    return summary, eligible, coverage, conflicts


def _evaluate(session, cutoff, *, include_target):
    days = _calendar()
    item = _inputs(cutoff)
    inputs = item["r5_inputs"]
    old = _old(inputs, cutoff, days)
    grant = _grant_info(session)
    rights = _rights(session, cutoff)
    saved = _saved(session, cutoff)
    history, coverage, blockers = {}, {}, []
    codes = (*old, TARGET) if include_target else tuple(old)
    for code in codes:
        try:
            report = _distribution(inputs, code, cutoff)
        except (KeyError, TypeError, ValueError, FileNotFoundError):
            report = None
            blockers.append(code + "/DISTRIBUTION_REPORT_REVIEW")
        summary, nav, distributions, conflicts = _one(
            code, grant, cutoff, days, old.get(code, {}), saved if code == CODE else {}, report)
        if code in old:
            summary["old_nav_version"] = digest(inputs["performance"]["funds"][code]["nav_refs"])
        authorized = _can_reuse(rights, inputs, code, report)
        if report:
            report.pop("sources")
        if not authorized:
            blockers.append(code + "/DIVIDEND_REPLAY_RIGHTS")
        # 旁证可供逐项复核。即使以后补齐转载许可，也不自动变成分红事件的日覆盖原件。
        summary["dividend"].update(replay_permitted=authorized, eligible_dates=0)
        history[code] = summary
        if len(nav) != len(days) or conflicts:
            blockers.append(code + "/NAV_REVIEW")
        if len(distributions) != len(days):
            blockers.append(code + "/DIVIDEND_INTERVAL")
        if code != TARGET:
            suffix = "" if code == CODE else ":" + code
            coverage["nav" + suffix] = (nav, conflicts)
            coverage["dividend" + suffix] = ([], [])
    _require(_grant_info(session) == grant, "GRANT_CHANGED")
    try:
        fees = _fees(item, cutoff)
    except (KeyError, TypeError, ValueError, FileNotFoundError):
        fees = {"status": "VERSION_REVIEW"}
        blockers.append("FEE_REVIEW")
    fees["permitted_fields"] = _fee_permissions(rights, inputs, fees)
    if len(fees["permitted_fields"]) < len(FEES):
        blockers.append("FEE_REPLAY_RIGHTS")
    if include_target:
        try:
            cash = _cash(inputs, cutoff)
        except (KeyError, TypeError, ValueError, FileNotFoundError):
            cash = {"status": "VERSION_REVIEW"}
        blockers.extend(("CASH_DAILY_AFTER_TAX", "FULL_CONTRACT_REVIEW"))
    else:
        cash = None
    grants = dict(nav=bool(grant and "fund_nav" in grant.apis), dividend=bool(grant and "fund_div" in grant.apis),
                  version=grant.fingerprint if grant else None,
                  verified_at=grant.verified.astimezone(ZONE).isoformat() if grant else None,
                  retention_days=grant.retention if grant else None, old_grant_backdated=False,
                  registered={k: bool(rights[0].get(k, {}).get("enabled")) for k in HISTORICAL_PROVIDERS},
                  permitted_fields=fees["permitted_fields"],
                  dividend_eligible_dates={k: v["dividend"]["eligible_dates"] for k, v in history.items()})
    return dict(fund_code=CODE, as_of=AS_OF, from_date=START, dates=len(days), requests=0, grants=grants,
                history=history, fees=fees, cash_rate=cash, status="REVIEW_REQUIRED", blockers=sorted(blockers),
                evidence_eligible=False, production_writes=0, release_approved=False), coverage


def _merge(available, coverage, checks):
    observations = available.setdefault("_observations", {})
    empty = {}
    for field, (accepted, conflicts) in coverage.items():
        held = observations.get(field)
        if held and field.startswith("nav:"):
            code = field.split(":")[1]
            if (held.get("reason") != "HISTORICAL_GRANT_PENDING"
                    or digest(held.get("originals")) != checks["history"][code]["old_nav_version"]):
                continue
        days = (set(available.get(field, ())) | set(accepted)) - set(conflicts)
        if days or field in available:
            available[field] = sorted(days)
        if held and accepted:
            held["dates"] = sorted(set(held["dates"]) - days)
            if not held["dates"]:
                del observations[field]
        if field.partition(":")[0] == "dividend":
            code = field.partition(":")[2] or CODE
            proof = checks["history"][code]["dividend"]
            report = proof["corroboration"]
            if report and proof["status"] == "EMPTY_UNRESOLVED" and proof["covered_by_reports"]:
                period = [d for d in _calendar() if d <= report["through"] and d not in days]
                if period and not held:
                    reason = ("REPORT_CORROBORATION_EVENT_REVIEW" if proof["replay_permitted"]
                              else "REPORT_CORROBORATION_RIGHTS_AND_EVENT_REVIEW")
                    observations[field] = dict(dates=period, reason=reason, kind="REPORT_CORROBORATION",
                                               event_coverage=False, originals=[report["version"]])
                empty[field] = dict(receipt=proof["receipt"], source_version=MONTHLY,
                                    review_at=NEXT_MONTH.isoformat(), report=report["version"])
    if checks["fees"]["status"] == "MONTHLY_TERMS_CHECKED":
        available.update({k: True for k in checks["fees"]["permitted_fields"] if k in FEES})
    available.setdefault("_rating_checks", {})["fund_history"] = dict(
        history=digest(checks["history"]), grant=checks["grants"]["version"], fees=checks["fees"]["status"],
        summary=checks["fees"].get("version"), blockers=checks["blockers"],
        permitted_fields=checks["fees"]["permitted_fields"], empty_dividends=empty,
        checked_dates={k: len(v[0]) for k, v in coverage.items()})


def reuse_empty(scope, cutoff, plan, field, *, clock):
    """仅省去同一份额当月重复的全表请求。仍有缺项，不能用此回执声明无分红。"""
    code = field.partition(":")[2]
    held = plan["maintenance"]["checks"].get("fund_history", {})
    previous = held.get("empty_dividends", {}).get(field)
    observation = plan["maintenance"]["held"].get(field, {})
    if (not previous or field != "dividend:" + code or code not in PEERS or scope.fund_code != CODE
            or plan["as_of"] != AS_OF or previous.get("source_version") != MONTHLY
            or observation.get("reason") not in {"REPORT_CORROBORATION_EVENT_REVIEW",
                                                 "REPORT_CORROBORATION_RIGHTS_AND_EVENT_REVIEW"}
            or observation.get("version") != digest([previous.get("report")])
            or previous.get("review_at") != NEXT_MONTH.isoformat() or stamp(scope.cutoff) != stamp(cutoff)
            or not OBSERVATION <= cutoff <= clock() < NEXT_MONTH):
        return None
    try:
        if scope.owner_hash != digest(owner_id()):
            return None
        _inputs(cutoff)  # 同月资料、报告或目录更新后，要重新核对。
        with _session(get_engine()) as session:
            grant = _grant_info(session)
            if not grant or grant.fingerprint != held.get("grant"):
                return None
            (events, count), proof = _read_back(grant, code, "fund_div", cutoff)
            if events or count or proof["receipt"] != previous.get("receipt") or _grant_info(session) != grant:
                return None
    except (KeyError, TypeError, ValueError, FileNotFoundError, RuntimeError, SourceIssue):
        return None
    return dict(status="EMPTY_UNRESOLVED", receipt=proof["receipt"], rows=0, received_at=proof["received_at"],
                checked_at=proof["checked_at"], review_at=NEXT_MONTH.isoformat(), by_cutoff=True,
                reused=True, accepted=False, zero_inferred=False, trigger="NEW_VERSION_OR_NEXT_MONTH")


def apply_existing(session, scope, cutoff, dates, available):
    """原月评计划只读接入。下月及原先已冻结批次照旧处理，绝不在此触发取件。"""
    if not dates or dates[-1] != AS_OF or cutoff < OBSERVATION or cutoff > now():
        return
    if scope.fund_code != CODE or scope.owner_hash != digest(owner_id()) or stamp(scope.cutoff) != stamp(cutoff):
        return
    if [d for d in dates if d >= START] != _calendar():
        return
    try:
        checks, coverage = _evaluate(session, cutoff, include_target=False)
    except (KeyError, TypeError, ValueError, FileNotFoundError, RuntimeError):
        available.setdefault("_rating_checks", {})["fund_history"] = {"status": "VERSION_REVIEW"}
        return
    _merge(available, coverage, checks)


def run():
    """只读诊断，不向外发送请求，不返回原始行、账户或凭证。"""
    with _session(get_engine()) as session:
        return _evaluate(session, now(), include_target=True)[0]
