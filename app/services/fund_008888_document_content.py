"""008888 后台候选原件。核过正文也只供研究复查，不替代正式任务的时点、授权或签收。"""

import json
import math
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic, sleep

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select

from app.core.config import get_settings
from app.integrations import public_fund_reports as reports
from app.integrations.fund_public_directories import _link
from app.models.fund import SourceRegistry
from app.services import fund_008888_company_evidence as company
from app.services import fund_008888_operations_watch as ops
from app.services import fund_exposure_common as store
from app.services import fund_pilot_library as library
from app.services import market_holdings_parse as holdings
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_chip_risk import _positions
from app.services.fund_rating_public_market import publication
from app.services.fund_stage4_rating_access import _unique
from app.services.material_content import original_materials
from app.services.material_file_access import original_bytes
from app.services.original_downloads import fetch_original, lookup_original

FUND, STOCK = "EASTMONEY_FUND", "EASTMONEY_STOCK"
SECTIONS = {"GOV": ("gov",), "NDRC": ("ndrc", "implementation"), "BIS": ("bis",)}
TARGET = "华夏国证半导体芯片交易型开放式指数证券投资基金"
INVALID = (ValueError, TypeError, LookupError, ArithmeticError, AttributeError)


def _time(value):
    return company._time(value.isoformat() if isinstance(value, datetime) else value)


def _check(ok):
    if not ok:
        raise ValueError("DOCUMENT_CHECK")


def _rule(row):
    source, kind = row["source"], row["kind"]
    prefix = {FUND: "fund:", STOCK: "stock:"}.get(source, "policy:")
    resource = ("REPORT_BODY" if kind.endswith("_REPORT") else "POLICY_BODY" if kind == "POLICY" else "NOTICE_BODY")
    return dict(fund_code="008888", purpose="ROLLING_RESEARCH_ONLY", resource=resource,
                entity=prefix + (row["section"] if source in SECTIONS else row["entity"]),
                market="US" if source == "BIS" else "CN",
                field=kind, basis="DISCLOSED_ORIGINAL")


class _Permissions:
    """本轮只读登记快照。只核明确覆盖本基金、本主体、本用途的条款，不写入或推断授权。"""

    def __init__(self, rows, owner, cutoff):
        self.rows = {r["source_code"]: dict(r) for r in rows}
        self.owner = owner
        self.cutoff = _time(cutoff) if cutoff is not None else None
        self.last = {}

    def __call__(self, row, *, received=None, download=False, purpose="ROLLING_RESEARCH_ONLY"):
        try:
            source, rule = row["source"], _rule(row)
            if purpose not in ("ROLLING_RESEARCH_ONLY", "PREDICTION"):
                return None
            if purpose == "PREDICTION" and (source != FUND or row["kind"] != "FUND_REPORT"
                                            or download or received is None or self.cutoff is None):
                return None
            rule["purpose"] = purpose
            record = self.rows[source]
            grant = json.loads(record["license_scope"], object_pairs_hook=_unique)
            start, end = _time(grant["valid_from"]), _time(grant["expires_at"])
            current = store.now()
            at = self.cutoff or current
            period = date.fromisoformat(row.get("period") or row["published_on"])
            retention, rate = record["retention_days"], record["rate_limit_per_minute"]
            if (record["enabled"] is True and isinstance(record["authorized_api_names"], list)
                    and rule["resource"] in record["authorized_api_names"]
                    and re.fullmatch("[0-9a-f]{64}", self.owner) and grant["owner_hash"] == self.owner
                    and grant["use"] == "AUTHORIZED_RESEARCH_REPLAY" and grant["store_original"] is True
                    and grant["recheck"] is True and (not download or grant.get("auto_collect") is True)
                    and isinstance(grant["permissions"], list) and rule in grant["permissions"]
                    and date.fromisoformat(grant["period_from"]) <= period
                    <= date.fromisoformat(grant["period_through"])
                    and type(retention) is int and retention > 0 and type(rate) is int and rate > 0
                    and _time(record["authorization_verified_at"]) <= start <= at <= current < end
                    and (received is None or start <= received <= at
                         and current < received + timedelta(days=retention))):
                return digest([record, rule])
        except INVALID:
            pass
        return None


def bind_permissions(session, owner_hash, *, cutoff=None):
    """一轮一查。正式复查应新绑定，禁止跨轮沿用旧许可。"""
    table = SourceRegistry.__table__.c
    query = select(table.source_code, table.source_id, table.enabled, table.authorized_api_names,
                   table.authorization_verified_at, table.license_scope, table.rate_limit_per_minute,
                   table.retention_days).where(table.source_code.in_([FUND, STOCK, *SECTIONS]))
    return _Permissions(session.execute(query).mappings(), owner_hash, cutoff)


def license_version(authorize=None):
    """只输出摘要。未生效转有效、到期和登记变化都使受限候选重新检查。"""
    if isinstance(authorize, _Permissions):
        active = {}
        for source, record in authorize.rows.items():
            try:
                grant = json.loads(record["license_scope"], object_pairs_hook=_unique)
                active[source] = _time(grant["valid_from"]) <= store.now() < _time(grant["expires_at"])
            except INVALID:
                active[source] = False
        return digest([authorize.owner, authorize.rows, active])
    return digest(getattr(authorize, "version", None))


def _request(row):
    source, key, code, url, kind = (row[k] for k in ("source", "doc_id", "entity", "url", "kind"))
    version = row.get("version")
    _check(isinstance(row["title"], str) and 0 < len(row["title"].strip()) <= 1024
           and type(row["revision"]) is bool and (version is None or re.fullmatch(r"[\w.-]{1,80}", version)))
    if source in (FUND, STOCK):
        _check(re.fullmatch(r"AN[0-9]{18}", key))
        if source == FUND:
            _check(code in ("008888", "159995") and kind in ("FUND_REPORT", "TERMS", "NOTICE")
                   and url == f"https://fund.eastmoney.com/gonggao/{code},{key}.html")
            version = version or reports.announcement_body_version(row["title"], row["published_on"])
            return reports.BODY_URL, "json", 8_000_000, dict(params=reports.announcement_params(key), version=version)
        _check(re.fullmatch(r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ|[489][0-9]{5}\.BJ)", code)
               and kind in ("COMPANY_REPORT", "ORDER", "NOTICE")
               and url == f"https://data.eastmoney.com/notices/detail/{code[:6]}/{key}.html")
        params = dict(art_code=key, client_source="web", show_all=1)
        return library.STOCK_URL, "json", 20_000_000, dict(params=params, version=version)
    section = row["section"]
    _check(code == "POLICY" and kind == "POLICY" and section in SECTIONS[source])
    if source == "BIS":
        prefix = "https://www.federalregister.gov/documents/" + row["published_on"].replace("-", "/") + "/"
        _check(re.fullmatch(r"[0-9]{4}-[0-9]{4,6}", key)
               and re.fullmatch(re.escape(prefix + key) + r"/[a-zA-Z0-9_-]+/?", url))
    else:
        _check(url == _link(section, url) and key == url.rsplit("/", 1)[-1].split(".")[0])
    return url, "html", 2_000_000, dict(params=None, version=version)


def _body(raw, row):
    if row["source"] in SECTIONS:
        soup = BeautifulSoup(raw.decode("utf-8-sig"), "html.parser")
        title, = soup.select("h1")
        content, = soup.select("article, #UCAP-CONTENT, .TRS_Editor, .body-content")
        text = content.get_text(" ", strip=True)
        _check(library.compact(row["title"]) == library.compact(title.get_text()) and len(text) >= 100)
        return text
    doc = json.loads(raw, object_pairs_hook=_unique)
    data = doc["data"]
    _check(type(doc["success"]) is int and isinstance(data["notice_content"], str))
    code = row["entity"][:6]
    check = library.check_body(raw, dict(article_id=row["doc_id"], title_hint=row["title"], symbol=code,
                                         notice_date=row["published_on"]))
    _check(not check["issues"] and check["relation"] == "SECURITY_LIST" and check["vendor_pages"] >= 1)
    if row.get("version"):
        _check(str(data.get("version", data.get("VERSION", ""))) == row["version"])
    if row["source"] == FUND:
        reports.check_announcement_body(raw, row["doc_id"], report=row["kind"] == "FUND_REPORT")
        _check(any(s["stock"] == code and (code != "008888" or s["short_name"].endswith("联接C"))
                   for s in data["security"]))
    elif data.get("display_time") and row.get("published_at"):
        stamp = datetime.fromisoformat(data["display_time"])
        _check((stamp if stamp.tzinfo else stamp.replace(tzinfo=ZONE)) == _time(row["published_at"]))
    return data["notice_content"]


def _registered_root(code):
    from app.services.fund_008888_exposure import QUARTER

    return Path(get_settings().fund_material_directory) / QUARTER[code][1]


def _registered(row, limit, args):
    """先核已有两份持仓登记。混合存储中的老原件未必有可直接硬链接的实体文件。"""
    if row["source"] != FUND or row["kind"] != "FUND_REPORT" or row.get("version"):
        return None
    code, key = row["entity"], row["doc_id"]
    root = _registered_root(code)
    path = root / "funds" / (code + ".json")
    if not path.is_file():
        return None
    _check(path.resolve() == path and path.stat().st_size <= 2_000_000)
    catalog = store.read(path)
    _check(catalog["fund_code" if code == "008888" else "target_fund_code"] == code)
    item = catalog["entries"].get(key)
    if not item:
        return None
    if item["status"] != "PUBLISHED":
        # 已登记但没有能读回的版本，不能当成本机缺件重新取一份。
        _check(item["status"] != "EXISTING" and not item.get("source"))
        return None
    ref = item["source"]
    sha = ref["sha256"]
    _check(item["report_id"] == sha and item["entry"]["id"] == key and not item["issues"]
           and item["fingerprint"] == digest(item["entry"]) and ref["article_id"] == key
           and re.fullmatch("[0-9a-f]{64}", sha) and ref["file"] == f"sources/{sha}.json"
           and ref["url"] == reports.BODY_URL and ref["params"] == args["params"]
           and reports.announcement_body_version(ref["title"], ref["published_on"]) == args["version"])
    raw = original_bytes(root / ref["file"], expected_hash=sha)
    _check(0 < len(raw) <= limit)
    return raw, dict(sha256=sha, file=ref["file"], storage="registered", received_at=ref["received_at"],
                     byte_count=len(raw))


def _fund(row, body, receipt, period):
    code, title = row["entity"], row["title"]
    own = code == "008888"
    end = date.fromisoformat(row["period"])
    plain = ops._text(body)
    # 两类份额代码同排，去掉空白会把 008887 和 008888 拼成一串数字。
    _check(plain.startswith(ops._text(title)) and re.search(r"基金主代码[：:]?159995(?!\d)", plain)
           and re.search(r"(?<!\d)" + code + r"(?!\d)", body)
           and publication([body]) == row["published_on"] and ("联接" in title) == own
           and TARGET in ops._text(title))
    if period == "QUARTER":
        _check(plain.startswith(ops._text(title) + f"{end.year}年{end.month}月{end.day}日"))
        rows, groups = holdings.partial_stock_sections(body)
        weights, share = _positions({"body": body}, own)
        _check(len(groups) == 1 and len(rows) == len(weights) == 10
               and all(weights[h["stockCode"][:6]] == Decimal(str(h["weightPct"])) for h in rows))
        links = holdings.disclosed_single_fund(body, title) if own else []
        if own:
            section = plain.split("投资目标基金明细", 1)[1].split("5.3", 1)[0]
            # 有的表格将 ETF 简称拆在三行。仍须核本报告的目标基金全称、代码和唯一投资行。
            profile = "目标基金基本情况基金名称" + TARGET + "基金主代码159995"
            _check(Decimal(str(links[0]["weightPct"])) == share and (
                TARGET in section or re.search(r"(?<!\d)159995(?!\d)", section)
                or (profile in plain and "ETF" in section)))
    else:
        from app.services.fund_holdings_publication import report_from_original

        ref = dict(receipt, article_id=row["doc_id"], url=reports.BODY_URL, title=title)
        with original_materials():
            root = _registered_root(code) if receipt.get("storage") == "registered" else store.ROOT
            report, issues = report_from_original(code, ops._text(title).split(str(end.year))[0], root, ref)
        _check(report["endDate"] == row["period"] and report["publishedDate"] == row["published_on"]
               and report["fullDisclosure"] and not any(i["part"] in ("stocks", "fund_amount") for i in issues))
        rows = report["holdings"]
        links = [item for group in report["investmentGroups"] if group["name"] == "基金持仓"
                 for item in group["holdings"]]
    share = None
    if own:
        link, = links
        # 中报、年报的持仓表可能只列简称。只有正文明确把同一全名绑定到目标代码才能使用。
        short = link["stockName"] == "华夏国证半导体芯片ETF" and re.search(
            r"目标基金基本情况.{0,32}基金名称[：:]?" + TARGET + r"基金主代码[：:]?159995(?!\d)", plain)
        _check((link["stockName"] == TARGET or short) and link["stockCode"] in ("", "159995", "159995.SZ"))
        share = Decimal(str(link["weightPct"]))
        _check(0 < share <= 100)
    values = [dict(stockCode=h["stockCode"], stockName=h["stockName"], weightPct=str(h["weightPct"])) for h in rows]
    _check(len({h["stockCode"] for h in values}) == len(values) >= 10
           and all(Decimal(h["weightPct"]) > 0 and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", h["stockCode"])
                   for h in values) and sum(Decimal(h["weightPct"]) for h in values) + (share or 0) <= 100)
    return dict(holdings=values, target="159995" if own else None, target_fund_pct=str(share) if own else None,
                full_disclosure=period != "QUARTER")


def _company(row, body):
    end = date.fromisoformat(row["period"])
    # 报告摘要可以用万元，不能把摘要单位套到后附的合并表。三张主表分别检查。
    units = set()
    for block in re.split(r"(?=合并(?:年初到报告期末)?(?:资产负债表|利润表|现金流量表))", body)[1:]:
        header = ops._text(block)[:210]
        units.update(re.findall(r"单位[：:](千元|元|万元|百万元|亿元)", header))
        _check(not re.search(r"币种[：:](?!人民币)", header))
    unit, = units
    _check(unit in ("元", "千元"))
    if end.month == 12:
        # 旧表头核对器拼接“年”和“年度”。只规范明确给出本年、上年顺序的两种写法。
        body = re.sub(rf"(?<!\d)({end.year}|{end.year - 1})\s*年度", r"\1年年度", body)
    # 接口转载没有原 PDF 页码，不把文本块序号当作原页码。
    tables = ops._tables({None: body}, end, unit)
    flows = {key: company._pair(*ops._line(tables[name], label, unit)) for key, (name, label) in ops.FLOW_ROWS.items()}
    balance = {}
    for key, label in ops.BALANCE_ROWS.items():
        try:
            balance[key] = company._pair(*ops._line(tables["资产负债表"], label, unit), "vs_year_end_pct")
        except ValueError:
            if key != "contractLiabilities":
                raise
            balance[key] = None
    metrics = ops._metrics(flows, date(end.year, 1, 1), end)
    metrics.pop("flows")
    return dict(flows=flows, balance=balance, metrics=metrics)


def _facts(row, body, receipt):
    kind = row["kind"]
    base = {key: row.get(key) for key in ("kind", "entity", "doc_id", "period", "published_on", "revision")}
    plain = ops._text(body)
    if row["source"] == STOCK:
        # 部分半年报封面只列公司全称，证券身份列在紧随其后的“公司简介”股票代码栏。
        front = body[:18000] if kind == "COMPANY_REPORT" else body[:1800]
        ids = re.findall(r"(?:证券|公司|股票)代码[\s：:]+([0-9]{6})(?!\d)", front)
        _check(set(ids) == {row["entity"][:6]})
    if kind in ("FUND_REPORT", "COMPANY_REPORT"):
        period, category = reports.report_period(row["title"])
        _check(period == row["period"] < row["published_on"]
               and reports.report_period(plain[:400].split("报告", 1)[0] + "报告") == (period, category))
        return dict(base, **(_fund(row, body, receipt, category) if kind == "FUND_REPORT" else _company(row, body)))
    if kind == "ORDER":
        stages = company._stages(plain)
        # 进展公告可能只披露验收或回款，逐份保留，不能跨原件补入另一份订单的金额。
        _check(stages and "sample" not in stages)
        if "order" in stages:
            _check(any(p + stages["order"] in plain for p in "。：；"))
        return dict(base, stages=stages)
    return None


class _Denied(Exception):
    pass


class _Stopped(Exception):
    pass


def _get(url, params, limit, deadline, check):
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        check()
        with client.stream("GET", url, params=params, timeout=min(10, deadline - monotonic())) as response:
            if response.status_code in (401, 403, 429):
                raise _Denied
            response.raise_for_status()
            _check(response.status_code == 200)
            raw = bytearray()
            for part in response.iter_bytes(chunk_size=65536):
                check()
                _check(len(raw) + len(part) <= limit)
                raw.extend(part)
            return bytes(raw)


def _result(status, reason, **fields):
    return dict(status=status, reason=reason, evidence_eligible=False, **fields)


def _run(row, *, deadline, guard, authorize, cutoff, download=None, readonly=False):
    def check():
        try:
            if guard is not None:
                guard()
            if deadline is not None and (not math.isfinite(deadline) or monotonic() >= deadline):
                raise TimeoutError("DOCUMENT_DEADLINE")
        except Exception as exc:
            raise _Stopped from exc

    def permission(**kwargs):
        if isinstance(authorize, _Permissions):
            return authorize(row, **kwargs)
        return authorize(row) if authorize is not None else None

    check()
    url, suffix, limit, args = _request(row)
    grant = permission()
    if not isinstance(grant, str) or not grant:
        raise _Denied
    published = date.fromisoformat(row["published_on"])
    visible = _time(row["published_at"]) if row.get("published_at") else None
    at = _time(cutoff) if cutoff is not None else store.now()
    if at > store.now() or (visible > at if visible else published > at.date()):
        return _result("REVIEW", "PUBLICATION_TIME")

    def retrieve():
        if download is None and not isinstance(authorize, _Permissions):
            # 离线注入的许可只适用于离线注入的传输，不能打开真实下载入口。
            raise _Denied
        if isinstance(authorize, _Permissions):
            source = row["source"]
            interval = max(0.35, 60 / authorize.rows[source]["rate_limit_per_minute"])
            wait = authorize.last.get(source, 0) + interval - monotonic()
            if wait > 0:
                if monotonic() + wait >= deadline:
                    raise _Stopped from TimeoutError("DOCUMENT_DEADLINE")
                sleep(wait)
            authorize.last[source] = monotonic()
        check()
        if permission(download=True) != grant:
            raise _Denied
        raw = (download or _get)(url, args["params"], limit, deadline, check)
        check()
        if permission(download=True) != grant:
            raise _Denied
        return raw

    def validate(raw):
        _body(raw, row)
        check()

    check()
    found = lookup_original(url, suffix, limit, **args)
    if found is None:
        found = _registered(row, limit, args)
    if found is None:
        if readonly:
            return _result("ERROR", "MISSING_ORIGINAL")
        existing = None
        if row["source"] == FUND and not row.get("version"):
            def existing():
                return reports.existing_announcement(args["params"], args["version"], row["entity"])

        saved = fetch_original(url, suffix, limit, retrieve, validate=validate, existing=existing, **args)
        check()
        found = lookup_original(url, suffix, limit, **args)
        _check(saved == found)
    raw, receipt = found
    received = _time(receipt["received_at"])
    if permission(received=received) != grant:
        raise _Denied
    at = _time(cutoff) if cutoff is not None else store.now()
    if received > at or (visible > received if visible else published > received.date()):
        return _result("REVIEW", "RECEIPT_TIME")
    body = _body(raw, row)
    check()
    identity = {key: row.get(key) for key in ("source", "entity", "doc_id", "url", "title", "revision", "period",
                                              "kind", "published_on", "published_at", "version", "section")}
    proof = dict(receipt=receipt, grant=grant, identity=digest(identity))
    if not visible and published == at.date():
        return _result("DOWNLOADED", "PUBLICATION_TIME_PENDING", **proof)
    if row["revision"] and not (row.get("version") and row["kind"] in ("COMPANY_REPORT", "FUND_REPORT")
                                and re.search(r"报告[（(](?:更正|修订)(?:后|版|稿)[）)]", row["title"])):
        return _result("REVIEW", "REVISION_REQUIRES_REVIEW", **proof)
    try:
        facts = _facts(row, body, receipt)
    except INVALID:
        return _result("REVIEW", "FACTS_UNCONFIRMED", **proof)
    check()
    if not facts:
        return _result("DOWNLOADED", "CONTENT_REVIEW", **proof)
    return _result("VERIFIED", "DISCLOSED_FACTS_ONLY", facts=facts, **proof)


def _safe(row, **kwargs):
    try:
        return _run(row, **kwargs)
    except _Stopped as stopped:
        raise stopped.__cause__ from None
    except _Denied:
        return _result("RESTRICTED", "ACCESS_OR_SCOPE_REQUIRED")
    except INVALID:
        return _result("REVIEW", "ORIGINAL_UNCONFIRMED")
    except (FileNotFoundError, httpx.HTTPError):
        return _result("ERROR", "ORIGINAL_UNAVAILABLE")


def process(row, *, deadline, guard, authorize=None, cutoff=None, download=None):
    """后台正式调用传入本轮授权快照。离线测试可替换授权检查及传输，两者都不能来自目录行。"""
    if not callable(guard) or not math.isfinite(deadline):
        raise ValueError("DOCUMENT_GUARD_OR_DEADLINE")
    return _safe(row, deadline=deadline, guard=guard, authorize=authorize, cutoff=cutoff, download=download)


def verify_saved(row, result, *, authorize=None, cutoff=None, guard=None, deadline=None):
    """只读复核当前权限、同一请求回执、原始字节以及全部派生事实，返回值不代表正式签收。"""
    if not isinstance(result, dict) or not result.get("receipt"):
        return False
    current = _safe(row, readonly=True, deadline=deadline, guard=guard, authorize=authorize, cutoff=cutoff)
    return bool(current.get("receipt")) and digest(current) == digest(result)
