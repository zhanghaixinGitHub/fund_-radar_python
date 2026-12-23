"""仅用本轮文件与已登记原件复核 008888 前十，返回隔离计算，不改变业务验收。"""

import json
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import FIRST, _verified
from app.services.fund_008888_exposure import (
    CODE,
    ETF,
    ISSUER_REFS,
    ISSUERS,
    Q3,
    _disclosed,
    _figures,
    _local,
    _pdf,
    _raw,
    _text,
)
from app.services.fund_daily_chip_risk import _positions
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import _original_path, _raw_bytes
from app.services.fund_exposure_common import ROOT, read
from app.services.material_content import document_pdfium
from app.services.original_downloads import _identities, read_original_receipt
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.shared_extraction import native_pdf_pages

INVALID = (ValueError, LookupError, TypeError, ArithmeticError, FileNotFoundError, AttributeError)
STAGES = ("order", "delivery", "acceptance", "revenue", "collection")
CNINFO = "https://static.cninfo.com.cn/"


def _require(ok, message):
    if not ok:
        raise ValueError("COMPANY_" + message)


def _time(value):
    result = datetime.fromisoformat(value)
    _require(result.tzinfo is not None, "TIMEZONE")
    return result.astimezone(ZONE)


def _ratio(value, base, scale=1):
    # 负基数、零基数的增幅没有可比意义，另留两期金额及变动额。
    if base <= 0:
        return None
    return str((value * scale / base).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _pair(current, previous, page, change="yoy_pct"):
    return {
        "current_cny": str(current),
        "previous_cny": str(previous),
        "change_cny": str(current - previous),
        change: _ratio(current - previous, previous, 100),
        "page": page,
    }


def _holdings(check, cutoff, as_of):
    h = check["holdings"]
    period = date.fromisoformat(h["as_of"])
    _require(
        cutoff <= _time(check["checked_at"]) <= as_of
        and h["basis"] == "DISCLOSED_ONLY"
        and h["target"] == ETF
        and h["full_portfolio"] is False
        and check["as_of"] == h["as_of"],
        "HOLDINGS_SCOPE",
    )
    stocks = {row["code"]: row for row in h["top10"]}
    _require(len(stocks) == len(h["top10"]) == 10, "HOLDINGS_COUNT")
    for fund in (CODE, ETF):
        ref = h["reports"][fund]
        (doc,) = [d for d in check["reports"] if d["raw_sha256"] == ref["version"]]
        raw = json.loads(_raw_bytes(*_original_path(doc)))
        report = raw["data"]
        body = report["notice_content"]
        plain = _text(body)
        published = date.fromisoformat(ref["published_on"])
        _require(
            raw["success"] == 1
            and report["art_code"] == doc["article_id"]
            and ref["published_on"] == report["notice_date"][:10] == doc["published_date"]
            and period <= published < cutoff.date()
            and _time(ref["received_at"]) == _time(doc["available_at"]) <= as_of
            and any(s["stock"] == fund for s in report["security"])
            and f"{period.year}年{period.month}月{period.day}日" in plain[:200],
            "FUND_REPORT",
        )
        weights, share = _positions({"body": body}, fund == CODE)
        if fund == CODE:
            _require(share == Decimal(h["target_fund_pct"]), "ETF_SHARE")
        for code, row in stocks.items():
            _require(
                re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code)
                and code[:6] + row["name"] in plain
                and weights[code[:6]] == Decimal(row["direct_pct" if fund == CODE else "etf_pct"])
                and Decimal(row["combined_pct"])
                == Decimal(row["direct_pct"]) + Decimal(h["target_fund_pct"]) * Decimal(row["etf_pct"]) / 100,
                "STOCK_WEIGHT",
            )
    _require(sum(Decimal(r["combined_pct"]) for r in stocks.values()) == Decimal(h["covered_pct"]), "TOTAL_WEIGHT")
    return stocks


def _portfolio(directory, worker, cutoff, as_of):
    path = worker / "derived/holdings-source-check.json"
    check = None
    if path.is_file():
        check = read(path)
        stocks = _holdings(check, cutoff, as_of)
        proof = {"hash": digest(check), "checked_at": check["checked_at"], "reports": check["holdings"]["reports"]}
        if cutoff < FIRST:
            return check["holdings"], stocks, proof
    # 新批次以本轮绑定为准。重新核对两份原件并逐项匹配，不用旧的手写复核替代本轮名单。
    profile = read(directory / "fund-profiles.json")[CODE]
    frozen = profile["market_portfolio"]
    _require(_time(profile["market_cutoff"]) == cutoff and frozen == _verified(profile, cutoff), "FROZEN_SCOPE")
    from app.services.fund_008888_document_watch import active_book

    holdings = active_book(cutoff) or _disclosed(cutoff)[0]
    if check is not None:
        _require(check["holdings"] == holdings, "HOLDINGS_CONFLICT")
    stocks = {row["code"]: row for row in holdings["top10"]}
    _require(
        len(stocks) == len(frozen["watch"]) == len(holdings["top10"]) == 10
        and set(stocks) == {row["security"] for row in frozen["watch"]}
        and frozen["as_of"] == holdings["as_of"]
        and Decimal(str(frozen["target_fund_pct"])) == Decimal(holdings["target_fund_pct"])
        and Decimal(str(frozen["coverage_pct"])) == Decimal(holdings["covered_pct"]),
        "FROZEN_WEIGHTS",
    )
    for fund in (CODE, ETF):
        report = holdings["reports"][fund]
        _require(
            frozen["reports"][fund]["id"] == report["version"]
            and frozen["reports"][fund]["publishedDate"] == report["published_on"]
            and _time(report["received_at"]) <= cutoff,
            "FROZEN_VERSION",
        )
    for row in frozen["watch"]:
        stock = stocks[row["security"]]
        _require(
            row["name"] == stock["name"]
            and all(Decimal(str(row[key])) == Decimal(stock[key]) for key in ("direct_pct", "etf_pct", "combined_pct")),
            "FROZEN_STOCK",
        )
    return (
        holdings,
        stocks,
        {
            "hash": digest(holdings),
            "profile_hash": digest(frozen),
            "market_cutoff": profile["market_cutoff"],
            "reports": holdings["reports"],
        },
    )


def _statement(pages, label, unit, section):
    """每次只在合并报表内匹配同一行的两列。保留空白分隔，尤其防止千元整数串列。"""
    amount = r"-?\d{1,3}(?:,\d{3})*" + (r"\.\d{2}" if unit == "元" else "")
    pattern = re.compile(r"\s*".join(map(re.escape, label)) + rf"\s*({amount})\s+({amount})(?![\d.,])")
    hits = []
    active = False
    for page, text in enumerate(pages, 1):
        # 有的报表把一行的名称拆成多行，按表头分段，禁止跨报表匹配。
        for i, block in enumerate(re.split(r"(合并(?:年初到报告期末)?(?:资产负债表|利润表|现金流量表))", text)):
            if i % 2:
                active = section in block
            elif active:
                for m in pattern.finditer(block.replace("−", "-").replace("－", "-")):
                    scale = 1000 if unit == "千元" else 1
                    hits.append((*[Decimal(v.replace(",", "")) * scale for v in m.groups()], page))
    _require(len(hits) == 1, "STATEMENT_ROW")
    return hits[0]


def _company(stock, report, cutoff, as_of):
    code, name = stock["code"], stock["name"]
    ref, catalog = report["original"], report["catalog"]
    _require(
        catalog["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
        and re.fullmatch("[a-f0-9]{64}", catalog["sha256"])
        and catalog["file"] == "raw/" + catalog["sha256"] + ".json",
        "CATALOG",
    )
    listing = _raw(ROOT / catalog["file"], catalog["sha256"], 2_000_000)
    (entry,) = [e for e in listing["announcements"] if e["announcementId"] == report["id"]]
    public = datetime.fromtimestamp(entry["announcementTime"] / 1000, ZONE).date()
    _require(
        entry["secCode"] == code[:6]
        and entry["secName"] == name
        and entry["announcementTitle"] == report["title"]
        and report["url"] == report["values"]["sourceUrl"] == CNINFO + entry["adjunctUrl"]
        and str(public) == report["published"] == report["values"]["publishedDate"]
        and date.fromisoformat(report["values"]["endDate"]) <= public < cutoff.date()
        and all(public <= _time(v["received_at"]).date() and _time(v["received_at"]) <= as_of for v in (ref, catalog)),
        "CATALOG_MISMATCH",
    )
    pages, mode = _pdf(report)
    values = _figures(report, pages, code, name)
    unit = report["from"]["operatingCashflow"]["unit"]
    _require(
        all(report["from"][k]["unit"] == unit for k in values)
        and re.search("合并资产负债表.{0,90}单位：" + unit, _text("".join(pages))),
        "UNITS",
    )
    flows = {k: _pair(*v, report["from"][k]["page"]) for k, v in values.items()}
    profit = _statement(pages, r"五、净利润（净亏损以“-”号填列）", unit, "利润表")
    sales = _statement(pages, "销售商品、提供劳务收到的现金", unit, "现金流量表")
    flows.update(consolidatedProfit=_pair(*profit), salesCash=_pair(*sales))
    cash = values["operatingCashflow"]
    balance = {
        key: _pair(*_statement(pages, label, unit, "资产负债表"), "vs_year_end_pct")
        for key, label in (("inventory", "存货"), ("receivables", "应收账款"), ("contractLiabilities", "合同负债"))
    }
    return {
        "name": name,
        "weight_pct": stock["combined_pct"],
        "period": report["values"]["endDate"],
        "flows": flows,
        "balance": balance,
        "cash_to_profit": _ratio(cash[0], profit[0]),
        "previous_cash_to_profit": _ratio(cash[1], profit[1]),
        "source": {
            "id": report["id"],
            "url": report["url"],
            "sha256": ref["sha256"],
            "receipt": ref["request_hash"],
            "mode": mode,
            "published_on": str(public),
            "received_at": ref["received_at"],
            "catalog_sha256": catalog["sha256"],
            "catalog_received_at": catalog["received_at"],
            "unit": unit,
        },
    }


def _stages(text):
    """单份公告内独立核定每一步。交付风险、合同约定、预计确认等表述不能算完成。"""
    orders = list(
        re.finditer(
            r"公司近日收到([^，。]{1,12}客户)关于([^，。]{1,40})的采购订单，"
            r"订单总?金额(约?为)(\d+(?:\.\d+)?)亿元人民币（不含税）",
            text,
        )
    )
    _require(len({m[0] for m in orders}) <= 1, "MULTIPLE_ORDERS")
    sample = re.search(r"产品“([^”]{1,40})”。目前处于客户送样及生态适配阶段。.{0,8}尚未形成规模化销售收入", text)
    facts = {}
    if orders:
        order = orders[0]
        facts.update(
            customer=order[1],
            product=order[2],
            amount_ex_tax_cny=str(Decimal(order[4]) * 100000000),
            approximate=order[3] == "约为",
            order=order[0],
        )
    if sample:
        facts.update(product=sample[1], sample=sample[0])
    for stage, statement in (
        ("delivery", "本批订单已完成交付|公司已完成本批订单的交付"),
        ("acceptance", "本批订单已通过客户验收|客户已完成本批订单的验收"),
        ("revenue", "公司已确认本批订单收入|本批订单已确认收入"),
        ("collection", "本批订单货款已全部到账|公司已收到本批订单全部货款"),
    ):
        if m := re.search(r"(?:^|[。；])(" + statement + r")[。；]", text):
            facts[stage] = m[1]
    return facts


def _event(item, source, stocks, cutoff, as_of):
    record, ref = item["record"], source["receipt"]
    key, url = item["key"], item["url"]
    listed = date.fromisoformat(item["listed_date"])
    received = _time(item["received_at"])
    hint = item.get("public_time_hint")
    if "original_entry" in source:
        original = source["original_entry"]
        _require(
            original["business_eligible"] is True
            and original["content_hash"] == ref["sha256"]
            and original["source_url"] == url
            and _time(original["first_received_at"]) <= received,
            "PREVIOUS_SOURCE",
        )
    else:
        _require(source["id"] == key and _time(source["listed_at"]).date() == listed, "LISTING")
    _require(
        record["business_eligible"] is True
        and record["verification_mode"] == "SOURCE_AND_NUMERIC_CROSSCHECK"
        and listed < cutoff.date()
        and date.fromisoformat(record["published_date"]) < cutoff.date()
        and _time(record["first_received_at"]) <= received <= as_of
        and received == _time(ref["received_at"])
        and (not hint or _time(hint) <= min(cutoff, received))
        and (hint or received <= cutoff)
        and source["url"] == record["source_url"] == url
        and url == f"{CNINFO}finalpage/{listed}/{key}.PDF"
        and re.fullmatch(r"\d+", key)
        and ref["request_hash"] in {_identities(url, "pdf", None, v)[1] for v in (None, key)},
        "EVENT_ELIGIBILITY",
    )
    raw, receipt = read_original_receipt(ref["request_hash"], "pdf", 20_000_000)
    _require(
        receipt["sha256"] == ref["sha256"] == item["raw_sha256"] == record["content_hash"]
        and receipt["received_at"] == ref["received_at"]
        and len(raw) == receipt["byte_count"] == ref["byte_count"]
        and _original_path(item)[0] == ROOT / receipt["file"],
        "EVENT_RECEIPT",
    )
    pages = native_pdf_pages(raw, maximum=64, bounded=True, reader=lambda b: document_pdfium(b))
    text = _text("".join(pages)).replace("\uf06c", "")
    (code,) = [c for c, s in stocks.items() if "证券代码：" + c[:6] in text[:120] and s["name"] in text[:120]]
    _require(
        source.get("code", code[:6]) == code[:6] and item["match"] and all(_text(m) in text for m in item["match"]),
        "EVENT_ISSUER",
    )
    facts = _stages(text)
    _require(facts, "STAGE_UNCONFIRMED")
    return {
        "code": code,
        "name": stocks[code]["name"],
        "facts": facts,
        "missing": [k for k in STAGES if k not in facts],
        "source": {
            "id": key,
            "url": url,
            "sha256": ref["sha256"],
            "receipt": ref["request_hash"],
            "listed_date": str(listed),
            "public_time_hint": hint,
            "received_at": item["received_at"],
            "use": "CHECKED" if hint else "PRIOR_CONTEXT_ONLY",
        },
    }


def _summary(companies, events, gaps):
    def group(key, field):
        rows = [r for r in companies.values() if Decimal(r["flows"][key][field]) < 0]
        return {
            "names": [r["name"] for r in rows],
            "weight_pct": str(sum((Decimal(r["weight_pct"]) for r in rows), Decimal(0))) if companies else None,
        }

    return {
        "period": next((r["period"] for r in companies.values()), None),
        "verified_companies": len(companies),
        "negative_cash": group("operatingCashflow", "current_cny"),
        "sales_cash_down": group("salesCash", "change_cny"),
        "events": [
            {
                "name": e["name"],
                "date": e["source"]["listed_date"],
                "use": e["source"]["use"],
                "verified": [v for k, v in e["facts"].items() if k in (*STAGES, "sample")],
                "missing": e["missing"],
            }
            for e in events
        ],
        "missing": gaps,
        "limits": "季度销售收现含预收及旧款，不能配给某笔订单。不同客户分列，送样和下单均不算收入。",
    }


def analyze(directory: Path, cutoff: datetime, as_of: datetime) -> dict:
    _require(cutoff.tzinfo and as_of.tzinfo and cutoff <= as_of, "TIME_RANGE")
    cutoff, as_of = cutoff.astimezone(ZONE), as_of.astimezone(ZONE)
    directory = Path(directory).resolve()
    worker = directory / "worker-evidence" / CODE
    companies, events, gaps, sources = {}, [], [], {}

    def result():
        return {
            "brief": _summary(companies, events, gaps),
            "companies": companies,
            "events": events,
            "sources": sources,
            "cutoff": cutoff.isoformat(),
            "as_of": as_of.isoformat(),
            "basis": "经营现金净额除以同期合并净利润为净现比。netProfit 为归母净利润。流量同比，资产负债比上年末。",
            "scope": "LOCAL_REVIEW_ONLY",
        }

    try:
        binding = identity(read(directory / "run.json"))
        _require(
            binding["scope"] == [CODE]
            and binding["day"] == str(cutoff.date())
            and scheduled_information_cutoff(binding["window"], CODE) == cutoff,
            "BATCH",
        )
        holdings, stocks, sources["holdings"] = _portfolio(directory, worker, cutoff, as_of)
    except INVALID:
        gaps.append("本轮前十持仓或报告版本、时间未通过核对。")
        return result()
    try:
        # 只用已有独立核验的财报包。未来批次持仓报告换版时，旧版不能冒充新一季。
        index = _local(ISSUERS)
        _require(
            digest(index) == ISSUER_REFS
            and index["fundCode"] == CODE
            and index["storage"]["read_succeeded"] is True
            and _time(index["storage"]["checked_at"]) <= as_of
            and holdings["as_of"] == Q3
            and index["fundReportId"] == holdings["reports"][CODE]["version"],
            "REPORT_VERSION",
        )
        sources["financials"] = {
            "hash": ISSUER_REFS,
            "path": str(ISSUERS),
            "checked_at": index["storage"]["checked_at"],
        }
        for code, stock in stocks.items():
            try:
                (report,) = [
                    r for r in index["sources"][code]["financials"] if r["values"]["endDate"] == holdings["as_of"]
                ]
                companies[code] = _company(stock, report, cutoff, as_of)
            except INVALID:
                gaps.append(stock["name"] + "同季报表未通过核对。")
    except INVALID:
        gaps.append("缺与本轮持仓同版、已核的公司财报包。")
    try:
        checked = read(worker / "derived/checked-events.json")
        _require(
            checked["identity"] == binding
            and _time(checked["cutoff"]) == cutoff
            and cutoff <= _time(checked["checked_at"]) <= as_of,
            "EVENT_BATCH",
        )
        sources["announcements"] = {"hash": digest(checked), "checked_at": checked["checked_at"]}
        refs = {}
        for name in ("events-new", "events-prior", "events-continuing"):
            path = worker / "observations" / (name + ".json")
            if path.is_file():
                packet = read(path)
                sources[name] = digest(packet)
                refs.update(packet)
        for item in checked["items"]:
            if not re.search(
                "订单|交付|验收|回款|货款|送样|确认收入", item["record"]["title"] + "".join(item["match"])
            ):
                continue
            try:
                events.append(_event(item, refs[item["key"]], stocks, cutoff, as_of))
            except INVALID:
                gaps.append(item["key"] + "经营公告的时间、原件或兑现阶段待核。")
    except INVALID:
        gaps.append("本轮经营公告缺可核的同批回执。")
    if not events or any(e["missing"] for e in events):
        gaps.append("未核齐逐单交付、验收、确认收入和到账凭证。")
    return result()
