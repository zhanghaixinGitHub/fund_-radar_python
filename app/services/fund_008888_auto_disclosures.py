"""008888 当轮只读签收。公告目录只查变，公开事实逐份从登记原件重核。"""

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.core.config import get_settings
from app.integrations.fund_pilot_events import fund_announcements
from app.integrations.market_fund_reports import read_source
from app.integrations.public_fund_reports import BODY_URL, CATALOG_URL, announcement_params, report_period
from app.services import fund_008888_company_evidence as company
from app.services import fund_008888_daily_scope as scope
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_supplement_disclosures as supplements
from app.services import fund_exposure_common as shared
from app.services.direction_1d_protocol import calendar, canonical, digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import _original_path, _raw_bytes
from app.services.fund_daily_refresh import same_candidate
from app.services.fund_daily_supplements import task_key
from app.services.fund_exposure_common import PROJECT, _publish, read
from app.services.fund_news_identity import checked_applicability
from app.services.fund_pilot_library import check_body
from app.services.fund_workflow_materials import workflow_root
from app.services.material_file_access import original_bytes, physical_path
from app.services.trading_calendar import load_prediction_calendar

CODE, ETF = scope.CODE, scope.TARGET
REPORTS = {"MATERIALS": CODE, "TARGET:159995": ETF}
COMPANIES = {"discovery_companies", "prediction_company_news"}
FIELDS = {*REPORTS, *COMPANIES, "prediction_exposure", "VALUATION_CALENDAR", "NOTICES", "discovery_basics"}
INVALID = exposure.INVALID


def _require(value, reason):
    if not value:
        raise ValueError("DISCLOSURE_" + reason)


def _discovery(directory, state, cutoff):
    doc = read(directory / "worker-evidence" / CODE / "observations/discovery.json")
    details = doc["details"]
    at = company._time(doc["observed_at"])
    _require(doc["identity"] == identity(state) and doc["fund_code"] == CODE
             and company._time(doc["cutoff"]) == cutoff <= at and at.date() == cutoff.date()
             and doc["evidence_eligible"] is False and details["sample_only"] is True
             and details["evidence_eligible"] is False, "BINDING")
    return doc


def _catalog(doc, code, cutoff, sample_root=None):
    """把本次查询和原始缓存逐行对上。日期不明、跨页截断或晚发条目都不能证明没变。"""
    entry = doc["details"]["samples"]["notice_catalog_" + code]
    url = CATALOG_URL + f"?fundcode={code}&pageIndex=1&pageSize=100&type=0"
    key = digest([url, [cutoff.isoformat(), ""], "pilot-v3"])[:32]
    root = sample_root or PROJECT / ".local-runs"
    cache = root / "daily-directory-samples" / str(cutoff.date()) / cutoff.strftime("%H%M")
    saved = read(cache / (key + ".json"))
    at = company._time(entry["observed_at"])
    _require(entry["status"] == "SAMPLE" and entry["group"] == "companies" and entry["url"] == url
             and all(entry[k] == saved[k] for k in ("url", "status", "observed_at", "response_sha256"))
             and re.fullmatch("[0-9a-f]{64}", entry["response_sha256"])
             and cutoff <= at <= company._time(doc["observed_at"])
             and entry["excluded_late"] == 0 and not entry["excluded_ids"], "CATALOG_RECEIPT")
    rows = saved["rows"]
    _require(rows and len(rows) == len(entry["rows"]) == len({r["article_id"] for r in rows})
             and len(rows) == min(100, rows[0]["catalog_total"]), "CATALOG_SIZE")
    dates = []
    for row, observed in zip(rows, entry["rows"], strict=True):
        dates.append(date.fromisoformat(row["published_date"]))
        _require(row["fund"] == code and row["catalog_total"] == rows[0]["catalog_total"]
                 and re.fullmatch(r"AN\d{18}", row["article_id"]) and observed["timing"] == "CANDIDATE"
                 and row == {k: v for k, v in observed.items() if k not in {"timing", "also_seen_at"}},
                 "CATALOG_ITEM")
    _require(dates == sorted(dates, reverse=True) and dates[0] < cutoff.date(), "CATALOG_DATE")
    return rows, dict(fund_code=code, checked_at=at.isoformat(), url=url, count=len(rows),
                      catalog_sha256=entry["response_sha256"], entries_hash=digest(rows))


def _portfolio(directory, profile, doc, cutoff):
    worker = directory / "worker-evidence" / CODE
    book, _, binding = company._portfolio(directory, worker, cutoff, company._time(doc["observed_at"]))
    frozen = profile["market_portfolio"]
    _require(binding.get("profile_hash") == digest(frozen)
             and all(doc["details"]["portfolio"][k] == frozen[k] for k in ("watch", "reports", "basis")),
             "PORTFOLIO")
    return book


def _report_access(book, owner, cutoff):
    from app.services import fund_008888_document_watch as documents

    _require(owner and documents._owner() == owner and documents.active_book(cutoff) == book, "REPORT_OWNER")
    return documents._permits(owner, cutoff)


def _report(code, book, rows, cutoff, access=None):
    ref = book["reports"][code]
    key = ref["version"]
    if "url" in ref:
        # 巡检授权不代表可用于预测。共用原件仍需核当批用途、首收和当日目录。
        rule = dict(source="EASTMONEY_FUND", entity=code, kind="FUND_REPORT", period=book["as_of"])
        grant = access and access(rule, received=company._time(ref["received_at"]), purpose="PREDICTION")
        _require(grant, "REPORT_ACCESS")
        path = shared.ROOT / "raw" / (key + ".json")
    if "url" not in ref or ref.get("registered"):
        path = Path(get_settings().fund_material_directory) / exposure.QUARTER[code][1] / "sources" / (key + ".json")
    source = dict(kind="REPORT", url=BODY_URL, published_date=ref["published_on"],
                  available_at=ref["received_at"], raw_path=str(path), raw_sha256=key)
    raw = _raw_bytes(*_original_path(source))
    data = json.loads(raw)["data"]
    article = data["art_code"]
    listed, = [r for r in rows if r["article_id"] == article]
    if "url" in ref:
        exposure._dates(ref["published_on"], ref["received_at"], cutoff)
        period = report_period(listed["title_hint"])
        _require(listed["fund"] == code and ref["url"] == listed["url"]
                 == f"https://fund.eastmoney.com/gonggao/{code},{article}.html"
                 and period and period[0] == book["as_of"], "REPORT_IDENTITY")
        source["access_version"] = grant
    checked = check_body(raw, listed)
    _require(checked["relation"] == "SECURITY_LIST" and not checked["issues"]
             and listed["category"] == "3" and listed["published_date"] == ref["published_on"]
             and company._time(ref["received_at"]) <= cutoff and data["notice_title"] == listed["title_hint"],
             "REPORT_REFERENCE")
    for row in rows:
        if row["published_date"] < ref["published_on"] or row["article_id"] == article:
            continue
        _require(row["category"] != "3" and not re.search(
            r"(季[度报]|中期报告|半年报|年度报告|年报).*(修订|更正|补充|勘误)|"
            r"(修订|更正|补充|勘误).*(季[度报]|中期报告|半年报|年度报告|年报)", row["title_hint"]),
            "NEW_REPORT")
    source.update(article_id=article, title=data["notice_title"], params=announcement_params(article), codes=[code])
    return source, data["notice_content"]


def _news_index(rows, check, cutoff):
    """只有当天同一查询的响应摘要一致，才可用已存的完整目录原件逐条定位正文。"""
    from app.services.fund_ready_notices import _catalog as full_catalog

    root = workflow_root() / "news"
    news = read(root / "funds" / (CODE + ".json"))
    page, = news["catalog_pages"]
    first = company._time(news["started_at"])
    finished = company._time(news["finished_at"])
    start = (cutoff.date() - timedelta(days=30)).isoformat()
    _require(news["fund_code"] == CODE and news["status"] == "SUCCEEDED" and news["catalog_complete"] is True
             and not news["errors"] and page["url"] == CATALOG_URL and page["params"] == dict(
                 fundcode=CODE, pageIndex=1, pageSize=100, type=0)
             and page["sha256"] == check["catalog_sha256"]
             and first <= company._time(page["received_at"]) <= finished <= company._time(check["checked_at"])
             and news["coverage"]["start"] <= start and news["coverage"]["end"] == str(first.date()),
             "CATALOG_VERSION")
    raw = read_source(root, page)
    _require(sha256(raw).hexdigest() == page["sha256"] and fund_announcements(raw, CODE) == rows,
             "CATALOG_ORIGINAL")
    # 仍从 type=0 原响应重建整个窗口，截断、撤回、错页、错份额均不能签收。
    items, pages = full_catalog(root, news, CODE, start, str(cutoff.date()))
    actual = {r["article_id"] for r in rows if r["published_date"] >= start}
    _require(actual == items.keys() and pages == [check["catalog_sha256"]]
             and all(company._time(i["received_at"]) <= finished for i in items.values()),
             "WITHDRAWN_OR_MISSING")
    return news["items"], start


def _notice(row, item, cutoff, code=CODE):
    root = workflow_root() / "news"
    entry, ref = item["entry"], item["source"]
    key = row["article_id"]
    _require(code in (CODE, ETF) and row["fund"] == code
             and entry["id"] == key and entry["published"] == row["published_date"]
             and entry["title"] == row["title_hint"] and ref["url"] == BODY_URL
             and ref["params"] == announcement_params(key) and ref["received_at"] == item["received_at"]
             and company._time(ref["received_at"]) <= cutoff
             and read(root / "body-receipts" / code / (key + ".json")) == ref, "NOTICE_REFERENCE")
    exposure._dates(entry["published"], ref["received_at"], cutoff)
    source = dict(url=BODY_URL, article_id=key, params=ref["params"], kind="ANNOUNCEMENT",
                  title=entry["title"], published_date=entry["published"], available_at=ref["received_at"],
                  raw_path=str((root / ref["file"]).resolve()), raw_sha256=ref["sha256"])
    if item.get("published_at"):
        source["published_at"] = item["published_at"]
    _require(not item.get("publication_time_required") and public_by_cutoff(source, cutoff), "NOTICE_TIME")
    _original_path(source)
    raw = read_source(root, ref)
    data = json.loads(raw)["data"]
    body = data["notice_content"]
    verified = check_body(raw, row)
    _require(not verified["issues"] and body == item["body"] and sha256(raw).hexdigest() == ref["sha256"],
             "NOTICE_ORIGINAL")
    relation = "SECURITY_LIST"
    if verified["relation"] == relation:
        _require(any(s.get("stock") == code and (s.get("short_name", "").endswith("联接C") if code == CODE
                     else s.get("short_name") == "华夏国证半导体芯片ETF")
                     for s in data["security"]), "NOTICE_SHARE")
    else:
        proof = checked_applicability(root, code, entry, ref)
        _require(proof and proof == item.get("applicability_review"), "NOTICE_SCOPE")
        relation = proof["scope"]
    return source, body, relation


def _calendar(profile, window, notices, rows, cutoff):
    sessions, version = calendar()
    start, end = (date.fromisoformat(window[k]) for k in ("base_nav_date", "target_nav_date"))
    _require(profile["valuation_policy"] == "现有沪深官方日历规则" and version == window["calendar_version"]
             and sessions[sessions.index(start) + 1] == end and scope.planned_window(cutoff) == window,
             "CALENDAR_VERSION")
    sources = []
    for label in ("基金合同", "招募说明书"):
        candidates = [r for r in rows if r["category"] == "1" and label in r["title_hint"]]
        _require(candidates and (len(candidates) == 1 or
                                 candidates[0]["published_date"] > candidates[1]["published_date"]),
                 "CONTRACT_VERSION")
        row = candidates[0]
        source, body, relation = notices[row["article_id"]]
        plain = exposure._text(body)
        valuation = ("本基金的估值日为本基金相关的证券、期货交易场所的交易日"
                     "以及国家法律法规规定需要对外披露基金净值的非交易日。")
        _require(relation == "SECURITY_LIST" and "华夏国证半导体芯片" in plain[:100]
                 and "工作日：指上海证券交易所、深圳证券交易所的正常交易日。" in plain
                 and valuation in plain, "CONTRACT_TERMS")
        sources.append(source)
    _require(not any(re.search(r"暂停估值|暂停基金估值|估值日变更|变更估值日|临时休市|合同终止", r["title_hint"])
                     for r in rows if r["published_date"] >= sources[0]["published_date"]), "TEMPORARY_RULE")
    exchanges = []
    for day in (start, end):
        if exchanges and exchanges[-1]["year"] == day.year:
            continue
        value = load_prediction_calendar(day)
        notice, = [r for r in value.definition.years if r.year == day.year]
        _require(notice.announced_on < cutoff.date() and value.definition.reviewed_on < cutoff.date(),
                 "CALENDAR_PUBLICATION")
        exchanges.append(dict(year=day.year, announced_on=str(notice.announced_on),
                              sources=list(notice.sources), version=value.content_hash))
    return sources, dict(profile=profile["valuation_policy"], calendar_version=version, exchanges=exchanges,
                         base_nav_date=str(start), target_nav_date=str(end))


def _basics(body):
    """季报的两列按实际份额代码读回，避免把全基金数字记在 C 类名下。"""
    _require(re.search(r"下属分级基金的交易代码\s+008887\s+008888", body), "SHARE_COLUMNS")

    def amounts(label):
        pair, = re.findall(label + r"[ \t]+([\d,]+\.\d+)[ \t]+([\d,]+\.\d+)[ \t]*\r?$", body, re.M)
        return [Decimal(x.replace(",", "")) for x in pair]

    a, c = amounts("报告期期末基金份额总额")
    av, cv = amounts("期末基金资产净值")
    total, = re.findall(r"报告期末基金份额总额\s+([\d,]+\.\d+)\s*份", body)
    _require(a + c == Decimal(total.replace(",", "")) and min(a, c, av, cv) > 0, "SHARE_TOTAL")
    return dict(share="C", units=str(c), net_assets_cny=str(cv),
                all_classes_units=str(a + c), all_classes_net_assets_cny=str(av + cv))


def attach_refresh(directory, row, *, write):
    """复用同版原件时另存当日查变的凭据。验收只读，不修补缺失或变动的文件。"""
    if "refresh_proof" not in row:
        return row
    result = dict(row)
    proof = result.pop("refresh_proof")
    raw = canonical(proof).encode("utf-8")
    version = sha256(raw).hexdigest()
    location = Path("worker-evidence") / CODE / "observations" / f"check-{version[:24]}.json"
    path = Path(directory).resolve() / location
    _require(path == path.resolve(), "CHECK_LOCATION")
    if write and not physical_path(path).is_file():
        physical_path(path).parent.mkdir(parents=True, exist_ok=True)
        _publish(path, raw)
    _require(original_bytes(path) == raw, "CHECK_READBACK")
    check = dict(status="UNCHANGED", through=proof["through"], checked_at=proof["checked_at"],
                 url=proof["catalogs"][0]["url"], check_ref=location.as_posix(), check_sha256=version)
    result["observations"] = dict(result["observations"], refresh_check=check)
    return result


def _fund_notices(catalogs, notices, cutoff, guard):
    items = None

    def target(row):
        nonlocal items
        if items is None:
            news = read(workflow_root() / "news" / "funds" / (ETF + ".json"))
            _require(news["fund_code"] == ETF, "TARGET_NEWS")
            items = news["items"]
        return _notice(row, items[row["article_id"]], cutoff, ETF)

    return supplements.fund_notices(catalogs, notices, cutoff, target, guard)


def _result(task, summary, observations, sources, checks, cutoff, *, pending=False):
    row = dict(status="REVIEW_REQUIRED" if pending else "REUSED_VERIFIED",
               attempted_source="本轮公告查变记录、华夏基金披露及已登记原件",
               next_source=task["next_source"], summary=summary, public_sources=sources,
               observations=dict(observations, cutoff=cutoff.isoformat(), catalog_checks=checks))
    if not pending and same_candidate(task, row):
        row["refresh_proof"] = dict(field=task["field"], through=cutoff.isoformat(), catalogs=checks,
                                    checked_at=max(c["checked_at"] for c in checks),
                                    original_versions=[s["raw_sha256"] for s in sources],
                                    previous=task["refresh_plan"]["candidate"]["evidence_sha256"])
    return row


def _report_codes(field):
    if field in REPORTS:
        return (REPORTS[field],)
    if field in COMPANIES | {"prediction_exposure"}:
        return CODE, ETF
    return (CODE,) if field == "discovery_basics" else ()


def _answer(task, state, cutoff, profile, doc, book, catalogs, reports, notices, start, extra=None):
    field = task["field"]
    codes = _report_codes(field) or (CODE,)
    checks = [catalogs[code][1] for code in codes]

    def answer(summary, observations, sources, *, pending=False):
        return _result(task, summary, observations, sources, checks, cutoff, pending=pending)

    if field in REPORTS:
        code = REPORTS[field]
        source, _ = reports[code]
        version = source["raw_sha256"]
        folder = "raw" if "access_version" in source and not book["reports"][code].get("registered") else "sources"
        label = "定期报告" if "access_version" in source else "季报"
        ref = dict(article_id=source["article_id"], title=source["title"], url=source["url"],
                   params=source["params"], file=f"{folder}/{version}.json", sha256=version,
                   received_at=source["available_at"], published_on=source["published_date"])
        return answer(f"{code} 已核 {book['as_of']} {label}原文及前十。{source['published_date']} 披露，"
                      "本轮目录未见更新报告或更正。", dict(as_of=book["as_of"], report_id=version,
                      report=version, source=ref, raw_path=source["raw_path"]), [source])
    if field == "NOTICES":
        _require(start and notices and all(notices.values()), "NOTICE_INCOMPLETE")
        evidence = [dict(article_id=src["article_id"], published_date=src["published_date"],
                         scope=relation, version=src["raw_sha256"]) for src, _, relation in notices.values()]
        return answer(f"{start} 至本轮截点共核对 {len(evidence)} 份公告正文和适用范围。"
                      "管理人通告及其他份额事项单列，不能据此认定 C 类持仓或条款变化。",
                      dict(coverage=dict(start=start, end=str(cutoff.date())), originals=evidence,
                           publication_time_required=[]), [value[0] for value in notices.values()])
    if field == "VALUATION_CALENDAR":
        sources, facts = _calendar(profile, state["window"], notices, catalogs[CODE][0], cutoff)
        return answer(f"合同与招募书均按交易场所交易日及法定披露日估值。沪深日历已核"
                      f" {facts['base_nav_date']} 至 {facts['target_nav_date']} 的相邻估值安排。", facts, sources)
    if field == "discovery_basics":
        source, body = reports[CODE]
        facts = _basics(body)
        details = doc["details"]
        facts.update(as_of=book["as_of"], sample_nav_status=details["summary"]["nav_check"]["status"],
                     sample_counts={k: len(v["rows"]) for k, v in details["samples"].items()
                                    if v["group"] == "basics" and k.endswith("_" + CODE)})
        sources = [source]
        # 截至中报的户数不能解除对当前持有人结构的待核。
        pending = ["current_holders", "current_dividends_and_splits", "same_day_nav_originals", "peer_basis"]
        label = "定期报告" if "access_version" in source else "季报"
        summary = (f"{book['as_of']} {label} C 类份额 {facts['units']} 份、资产净值 {facts['net_assets_cny']} 元。")
        if extra.get("movements"):
            facts["share_movements"] = extra["movements"]
            span = "报告期内" if "access_version" in source else "季内"
            summary += f"{span}净申购 {extra['movements'][CODE]['net_subscriptions']} 份，A/C 申赎及净值均已复算。"
        else:
            pending.append("quarter_movements")
        if extra.get("holders"):
            facts["reported_holders"] = extra["holders"]
            summary += f"中报 C 类 {extra['holders']['by_class'][CODE]['holders']} 户，已核对三季报期初。"
        else:
            pending.append("latest_reported_holders")
        if extra.get("terms"):
            facts["terms"], prospectus = extra["terms"]
            sources.append(prospectus)
            summary += f"已核 {prospectus['published_date']} 招募书人员和 C 类费率。"
        else:
            pending.append("latest_terms")
        facts.update(pending=pending, sample_only=True, evidence_eligible=False)
        return answer(summary + "当前持有人、分红拆分、同期净值原件和同类比较仍待核。", facts, sources, pending=True)
    sources = [reports[code][0] for code in (CODE, ETF)]
    if field in COMPANIES:
        facts = extra["companies"]
        _require(facts, "COMPANY_CHECK")
        gap = ("两只基金的适用范围、持仓影响和四期采用仍待核。" if field == "prediction_company_news"
               else "调研原文、订单交付、验收及实际回款仍须逐家核实。")
        return answer(f"同季前十中 {facts['checked_companies']} 家已核 {facts['originals']} 份原文，"
                      f"其中 {facts['matched']} 份对应本轮目录，{facts['pending']} 条线索未匹配正文。{gap}",
                      dict(as_of=book["as_of"], directory_review=facts, fund_notices=extra.get("fund_notices"),
                           evidence_eligible=False), sources, pending=True)
    session = scope.trading_day(state["window"], cutoff)
    age = (cutoff.date() - date.fromisoformat(book["as_of"])).days
    return answer(f"{book['as_of']} 披露距截点 {age} 天。联接持 159995 占 {book['target_fund_pct']}%，"
                  f"直接与间接合计前十占 {book['covered_pct']}%，其余 {book['uncovered_pct']}% 未穿透。"
                  f"{session} 为最近收盘日。逐股成交、停复牌与除权另核，不据此推断当前持仓。",
                  dict(book, age_days=age, required_market_session=session, current_positions_confirmed=False),
                  sources)


def collect(directory, state, tasks, *, guard):
    """按传入的原清单子集核对。缺件逐项隔离，停止信号和存储错误始终向上抛出。"""
    tasks = [t for t in tasks if t.get("field") in FIELDS and t.get("fund_code") == CODE]
    if not tasks:
        return {}
    guard()
    directory = Path(directory).resolve()
    window = state["window"]
    cutoff = scope.scheduled_information_cutoff(window, CODE)
    _require(state["scope"] == [CODE] and scope.active(CODE, window), "SCOPE")
    sample_root = PROJECT / ".local-runs"
    fresh = state.get("sandbox_008888") == "FRESH_V1"
    if fresh:
        from app.services.fund_008888_sandbox_identity import bound

        _require(identity(bound(directory)) == identity(state), "SAMPLE_BINDING")
        sample_root = directory.parent
    failures = {}

    def attempt(key, fn, *args):
        guard()
        try:
            return fn(*args)
        except INVALID as error:
            cause = str(error)
            failures[key] = cause if re.fullmatch(r"[A-Z0-9_]{3,80}", cause) else type(error).__name__
            return None

    profile = (attempt("profile", read, directory / "fund-profiles.json") or {}).get(CODE)
    doc = attempt("discovery", _discovery, directory, state, cutoff)
    fields = {t["field"] for t in tasks}
    catalogs, reports, notices = {}, {}, {}
    book = start = None
    if doc and profile and profile.get("market_cutoff") == cutoff.isoformat():
        for code in (CODE, ETF):
            if code == ETF and not fields.intersection(COMPANIES | {"TARGET:159995", "prediction_exposure"}):
                continue
            if pair := attempt("catalog_" + code, _catalog, doc, code, cutoff, *((sample_root,) if fresh else ())):
                catalogs[code] = pair
        if fields - {"NOTICES", "VALUATION_CALENDAR"}:
            book = attempt("portfolio", _portfolio, directory, profile, doc, cutoff)
            if book:
                access = None
                if not state.get("sandbox_008888") and any("url" in r for r in book["reports"].values()):
                    access = attempt("report_access", _report_access, book, doc["identity"]["owner_hash"], cutoff)
                for code, (rows, _) in catalogs.items():
                    if report := attempt("report_" + code, _report, code, book, rows, cutoff, access):
                        reports[code] = report
        if CODE in catalogs and fields.intersection(COMPANIES | {"NOTICES", "VALUATION_CALENDAR", "discovery_basics"}):
            rows, check = catalogs[CODE]
            if index := attempt("notice_index", _news_index, rows, check, cutoff):
                items, start = index
                # 估值条款可早于 30 天，公告清单只计本轮窗口。
                wanted = {r["article_id"] for r in rows if r["published_date"] >= start}
                if fields.intersection({"VALUATION_CALENDAR", "discovery_basics"}):
                    for label in ("招募说明书", "基金合同"):
                        match = next((r for r in rows if r["category"] == "1" and label in r["title_hint"]), None)
                        if match:
                            wanted.add(match["article_id"])
                for row in rows:
                    key = row["article_id"]
                    if key in wanted:
                        notices[key] = attempt(key, _notice, row, items.get(key), cutoff)
    extra = {}
    if fields.intersection(COMPANIES) and book and {CODE, ETF} <= reports.keys():
        extra["companies"] = attempt("company_review", supplements.companies, sample_root,
                                     doc, book, cutoff, guard)
        extra["fund_notices"] = attempt("fund_notices", _fund_notices, catalogs, notices, cutoff, guard)
    if "discovery_basics" in fields and CODE in reports:
        body = reports[CODE][1]
        basics = attempt("quarter_basics", _basics, body)
        if basics:
            extra["movements"] = attempt("share_movements", supplements.reconcile, body, basics)
            if extra["movements"] and PROJECT.resolve() == company.ROOT.parent.parent.resolve():
                extra["holders"] = attempt("holders", supplements.holders, catalogs[CODE][0], extra["movements"],
                                           book["as_of"], cutoff)
        extra["terms"] = attempt("terms", supplements.terms, notices, catalogs[CODE][0], cutoff)
    output = {}
    for task in tasks:
        field = task["field"]
        day = window["base_nav_date"] if field in {*REPORTS, "NOTICES", "VALUATION_CALENDAR"} else str(cutoff.date())
        _require(task.get("information_cutoff") == cutoff.isoformat() and task.get("required_date") == day,
                 "TASK_WINDOW")
        relevant = notices
        if field == "NOTICES" and start:
            keys = [r["article_id"] for r in catalogs[CODE][0] if r["published_date"] >= start]
            relevant = {k: notices.get(k) for k in keys}
        row = attempt(field, _answer, task, state, cutoff, profile, doc, book, catalogs, reports, relevant, start,
                      extra)
        if not row:
            summary = "本轮目录、冻结名单或原件未能完整核对。保留待核，不沿用旧签收。"
            blocked = [c for c in _report_codes(field) if failures.get("report_" + c) == "DISCLOSURE_REPORT_ACCESS"]
            if blocked and "report_access" not in failures and not state.get("sandbox_008888"):
                summary = f"{'、'.join(blocked)} 定期报告尚未核准用于本轮预测。待授权或有效期更新后复核。"
            gaps = dict(gap_effect="BLOCK", failures=dict(failures))
            row = _result(task, summary, gaps, [], [], cutoff, pending=True)
        output[task_key(task)] = row
    return output
