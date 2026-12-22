"""持续复核 008888 披露前十的合并报表与订单。只读历史收据，不依赖当日任务完成。"""

import re
from contextlib import closing
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

from app.services import fund_008888_company_evidence as company
from app.services import fund_008888_exposure as exposure
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_valuation_watch import verified_book
from app.services.fund_exposure_common import PROJECT, read
from app.services.shared_extraction import PDF_LOCK

ROOT = PROJECT / ".local-runs"
INVALID = company.INVALID
_check = company._require
_time = company._time
_text = exposure._text
TABLE = re.compile(r"((?:母公司|合并)(?:年初到报告期末)?(?:资产负债表|利润表|现金流量表))")
FLOW_ROWS = {
    "revenue": ("利润表", "营业总收入"),
    "netProfit": ("利润表", "归属于母公司股东的净利润"),
    "consolidatedProfit": ("利润表", "五、净利润"),
    "operatingCashflow": ("现金流量表", "经营活动产生的现金流量净额"),
    "salesCash": ("现金流量表", "销售商品、提供劳务收到的现金"),
}
BALANCE_ROWS = {"receivables": "应收账款", "inventory": "存货", "contractLiabilities": "合同负债"}
EVENT = re.compile(r"订单|签约|签订|交付|验收|回款|货款|送样|确认收入|收入确认|中标|供货|合同履行")


def _catalog(stock, report, at):
    """核巨潮原始目录中的证券、原件地址和公告日期，实际到件也须早于检查时间。"""
    listing = report["catalog"]
    _check(listing["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
           and re.fullmatch("[0-9a-f]{64}", listing["sha256"])
           and listing["file"] == f"raw/{listing['sha256']}.json", "CATALOG")
    data = exposure._raw(company.ROOT / listing["file"], listing["sha256"], 2_000_000)
    entry, = [r for r in data["announcements"] if r["announcementId"] == report["id"]]
    day = datetime.fromtimestamp(entry["announcementTime"] / 1000, ZONE).date()
    values = report["values"]
    _check(entry["secCode"] == stock["code"][:6] and entry["secName"] == stock["name"]
           and entry["announcementTitle"] == report["title"]
           and report["url"] == values["sourceUrl"] == company.CNINFO + entry["adjunctUrl"]
           and str(day) == report["published"] == values["publishedDate"]
           and date.fromisoformat(values["endDate"]) < day < at.date(), "DISCLOSURE")
    for ref in (listing, report["original"]):
        received = _time(ref["received_at"])
        _check(day <= received.date() and received <= at, "RECEIPT_TIME")


def _pages(report, *, continuation=False):
    if report["pages"] <= 64:
        pages, mode = exposure._pdf(report)
        _check(len(pages) == report["pages"], "PAGE_COUNT")
        return dict(enumerate(pages, 1)), mode
    # 半年报和年报只提取封面与合并报表所在页，不重复解析整份报告或写入缓存。
    proof = report["original"]
    raw, ref = exposure.lookup_original(report["url"], "pdf", 20_000_000, version=report["id"])
    _check(ref == proof and len(raw) == ref["byte_count"] and sha256(raw).hexdigest() == ref["sha256"], "VERSION")
    anchors = [p["page"] for p in report["from"].values()]
    first, last = max(1, min(anchors) - 3), max(anchors)
    _check(last - first <= 25 and 1 <= min(anchors) <= last <= report["pages"], "PAGE_RANGE")
    if continuation:
        # 经营现金流锚点后，购建长期资产一行可能在下一页。仍只取同一份已验版本。
        last = min(report["pages"], last + 1)
    pages = {}
    with PDF_LOCK, exposure.document_pdfium(raw) as doc:
        _check(len(doc) == report["pages"], "PAGE_COUNT")
        for n in sorted({1, *range(first, last + 1)}):
            with closing(doc[n - 1]) as page, closing(page.get_textpage()) as text:
                pages[n] = text.get_text_bounded()
    return pages, "ORIGINAL_PDF"


def _tables(pages, end, unit):
    """阻止母公司报表串入合并口径。核对累计月份、单位和两列先后顺序。"""
    tables, active = {}, None
    for number, content in pages.items():
        for i, block in enumerate(TABLE.split(content)):
            if i % 2:
                active = block.removeprefix("合并").removeprefix("年初到报告期末") if block.startswith("合并") else None
                if active:
                    _check(active not in tables, "DUPLICATE_TABLE")
                    tables[active] = [(number, block)]
            elif active:
                tables[active].append((number, block))
    year = end.year
    for key in ("利润表", "现金流量表", "资产负债表"):
        header = _text("".join(t for _, t in tables[key]))[:210]
        _check("单位：" + unit in header and "币种：美元" not in header, "UNIT")
        if key == "资产负债表":
            # 部分季报只标期末/期初，报告封面及目录已分别核过期间。有明示日期时不允许矛盾。
            explicit = re.search(r"\d{4}年\d{1,2}月\d{1,2}日", header)
            _check((not explicit or re.fullmatch(fr"{year}年0?{end.month}月{end.day}日", explicit[0]))
                   and ("期末余额期初余额" in header or f"{year-1}年12月31日" in header), "BALANCE_DATE")
        else:
            label = {3: "第一季度", 6: "半年度", 9: "前三季度", 12: "年度"}[end.month]
            _check(("年初到报告期末" in header and "本期发生额上期发生额" in header)
                   or re.search(fr"{year}年{label}.{{0,14}}{year-1}年{label}", header), "FLOW_PERIOD")
    return tables


def _line(table, label, unit):
    """支持分行标签、附注号、千元整数。元的两列可按两位小数拆分，整数必须保留列间空白。"""
    key = r"\s*".join(map(re.escape, label))
    if label.endswith("净利润"):
        key += r"(?:\s*（净亏损以\s*“[-—]”号填列）)?"
    note = r"(?:/|七(?:、\d+|\(\d+\))(?:、?\(\d+\))?\s+)?"
    amount = r"-?\d{1,3}(?:,\d{3})*" + (r"\.\d{2}" if unit == "元" else "")
    separator = r"\s*" if unit == "元" else r"\s+"
    pattern = re.compile(key + r"\s*" + note + rf"\s*({amount}){separator}({amount})(?![\d.,])")
    hits = []
    for page, block in table:
        block = re.sub(r"(?<=[\u4e00-\u9fff”])\s+(?=[\u4e00-\u9fff）])", "", block)
        for found in pattern.finditer(block.replace("−", "-").replace("－", "-")):
            values = [Decimal(n.replace(",", "")) * (1000 if unit == "千元" else 1) for n in found.groups()]
            hits.append((*values, page))
    result, = hits
    return result


def _report(stock, report, at, *, extra=None):
    _catalog(stock, report, at)
    pages, mode = _pages(report, continuation=True) if extra is not None else _pages(report)
    end = date.fromisoformat(report["values"]["endDate"])
    year = end.year
    titles = {3: "第一季度", 6: "半年度", 9: "第三季度", 12: "年度"}
    front = _text(pages[1])
    # 部分深市报告封面只有公司全称和报告期间，目录已核代码。封面若有证券代码必须相符。
    ids = re.findall(r"(?:证券|公司|股票)代码[：:](\d{6})", front)
    _check(f"{year}年{titles[end.month]}报告" in front and stock["name"] in front
           and (stock["code"][:6] in front or stock["code"].endswith(".SZ"))
           and all(value == stock["code"][:6] for value in ids), "COMPANY_VERSION")
    unit = report["from"]["operatingCashflow"]["unit"]
    _check(unit in {"元", "千元"}, "REPORT_UNIT")
    tables = _tables(pages, end, unit)
    flows = {}
    for key, (table, label) in FLOW_ROWS.items():
        current, previous, page = _line(tables[table], label, unit)
        if key in ("revenue", "netProfit", "operatingCashflow"):
            proof = report["from"][key]
            _check(proof["page"] == page and proof["unit"] == unit
                   and current == Decimal(str(report["values"][key]))
                   and previous == Decimal(str(proof["previous"])), "AMOUNT_VERSION")
        flows[key] = company._pair(current, previous, page)
    balance = {}
    for key, label in BALANCE_ROWS.items():
        try:
            balance[key] = company._pair(*_line(tables["资产负债表"], label, unit), "vs_year_end_pct")
        except ValueError:
            if key != "contractLiabilities":
                raise
            # 只有单列金额时无法分辨空白在本期还是上期，不能把空白视为零。
            balance[key] = None
    ref, listing = report["original"], report["catalog"]
    source = dict(id=report["id"], url=report["url"], sha256=ref["sha256"], receipt=ref["request_hash"],
                  received_at=ref["received_at"], published_on=report["published"], unit=unit, mode=mode,
                  catalog_sha256=listing["sha256"], catalog_received_at=listing["received_at"])
    if extra is not None:
        from app.services.fund_008888_supplement_operations import extract

        extra[str(end)] = extract(tables, unit, flows)
    return _metrics(flows, date(year, 1, 1), end), balance, source


def _metrics(flows, start, end):
    def ratio(key, denominator, column):
        return company._ratio(Decimal(flows[key][column]), Decimal(flows[denominator][column]))

    return dict(start=str(start), end=str(end), flows=flows,
                cash_to_profit=ratio("operatingCashflow", "consolidatedProfit", "current_cny"),
                previous_cash_to_profit=ratio("operatingCashflow", "consolidatedProfit", "previous_cny"),
                sales_cash_to_revenue=ratio("salesCash", "revenue", "current_cny"),
                previous_sales_cash_to_revenue=ratio("salesCash", "revenue", "previous_cny"))


def _quarter(current, prior):
    """同口径的年初累计相减。上年同期也使用两份报表各自的同期列。"""
    end, before = date.fromisoformat(current["end"]), date.fromisoformat(prior["end"])
    _check(before == date(end.year, end.month - 2, 1) - timedelta(days=1)
           and current["start"] == prior["start"] == f"{end.year}-01-01", "NONADJACENT_QUARTERS")
    flows = {}
    for key, row in current["flows"].items():
        earlier = prior["flows"][key]
        pair = [Decimal(row[k]) - Decimal(earlier[k]) for k in ("current_cny", "previous_cny")]
        flows[key] = company._pair(*pair, [row["page"], earlier["page"]])
    return _metrics(flows, before + timedelta(days=1), end)


def _liabilities(text, opening):
    """以流动负债合计减去完整的一级科目。差额是交叉核对结果，不是空白栏的披露值。"""
    lines = text.split("流动负债：", 1)[1].split("非流动负债：", 1)[0].splitlines()
    expected = {"应付账款", "预收款项", "应付职工薪酬", "应交税费", "其他应付款", "一年内到期的非流动负债"}
    pairs, single = {}, []
    for line in lines:
        # 应付利息、应付股利是其他应付款的明细。
        if line.strip().startswith(("其中：", "应付股利 ")) or not re.search(r"\d", line):
            continue
        name, *cells = re.sub(r"\s+七、\d+\s+", " ", line.strip()).split()
        _check(all(re.fullmatch(r"\d{1,3}(?:,\d{3})*\.\d{2}", n) for n in cells), "LIABILITY_UNIT")
        if name == "合同负债":
            single.append(cells)
        else:
            _check(len(cells) == 2 and name not in pairs, "LIABILITY_COLUMNS")
            pairs[name] = cells
    totals = pairs.pop("流动负债合计")
    _check(set(pairs) == expected and single == [[opening]], "LIABILITY_LINES")
    residuals = [Decimal(totals[i].replace(",", "")) - sum(Decimal(v[i].replace(",", "")) for v in pairs.values())
                 for i in (0, 1)]
    _check(residuals == [0, Decimal(opening.replace(",", ""))], "LIABILITY_RECONCILIATION")
    return totals, str(residuals[0])


def _positions(page, token):
    result = []
    with closing(page.search(token)) as search:
        while hit := search.get_next():
            start, length = hit
            result.append((page.get_charbox(start)[0], page.get_charbox(start + length - 1)[2]))
    return result


def _contract_blank(report, previous):
    """仅在同版原表、附注坐标、合计及下一份报表期初相符时识别单列。"""
    raw, proof = exposure.lookup_original(report["url"], "pdf", 20_000_000, version=report["id"])
    _check(proof == report["original"] and proof["sha256"] == sha256(raw).hexdigest()
           and proof["byte_count"] == len(raw) and report["from"]["totalLiabilities"]["unit"] == "元", "NOTE_VERSION")
    page_no = report["from"]["totalLiabilities"]["page"]
    opening = f"{Decimal(previous):,.2f}"
    with PDF_LOCK, exposure.document_pdfium(raw) as doc:
        with closing(doc[page_no - 1]) as page, closing(page.get_textpage()) as text:
            body = text.get_text_bounded()
            totals, residual = _liabilities(body, opening)
            note, = re.findall(r"合同负债\s+七、(\d+)\s+", body)
            (amount,) = _positions(text, opening)
            (left,), (right,) = (_positions(text, value) for value in totals)
            _check(left[1] < amount[0] and abs(amount[1] - right[1]) < 3, "CONTRACT_COLUMN")
        note_no, = [b.get_dest().get_index() + 1 for b in doc.get_toc() if _text(b.get_title()) == note + ".合同负债"]
        with closing(doc[note_no - 1]) as page, closing(page.get_textpage()) as text:
            body = _text(text.get_text_bounded())
            marker = "单位：元币种：人民币项目期末余额期初余额1年以内（含1年）" + opening + "合计" + opening
            _check(note + ".合同负债(1)合同负债情况" in body and marker in body, "CONTRACT_NOTE")
            left, right = (_positions(text, name)[0] for name in ("期末余额", "期初余额"))
            amounts = _positions(text, opening)
            _check(left[1] < right[0] and len(amounts) == 2 and all(a[0] > right[0] for a in amounts), "NOTE_COLUMN")
    return dict(period=report["values"]["endDate"], opening_cny=previous, closing_cny=None,
                residual_cny=residual, pages=[page_no, note_no])


def _stock(stock, index, period, sources, gaps, *, extra=None):
    code = stock["code"]
    reports = index["sources"][code]["financials"]
    checked = _time(index["storage"]["checked_at"])
    latest, = [r for r in reports if r["values"]["endDate"] == str(period)]
    _check(max(r["values"]["endDate"] for r in reports) == str(period), "NEW_REPORT")
    opts = {} if extra is None else {"extra": extra}
    ytd, balance, sources["current"] = _report(stock, latest, checked, **opts)
    result = dict(name=stock["name"], weight_pct=stock["combined_pct"], ytd=ytd, quarter=None, balance=balance)
    if period.month == 3:
        result["quarter"] = ytd
        return result
    try:
        before = date(period.year, period.month - 2, 1) - timedelta(days=1)
        prior, = [r for r in reports if r["values"]["endDate"] == str(before)]
        _check(prior["id"] != latest["id"], "DUPLICATE_REPORT")
        earlier, old, sources["previous"] = _report(stock, prior, checked, **opts)
        _check(all(Decimal(row["previous_cny"]) == Decimal(old[k]["previous_cny"])
                   for k, row in balance.items() if row and old[k]), "OPENING_CHANGED")
        result["quarter"] = _quarter(ytd, earlier)
        result["previous_ytd"] = earlier
        for key, row in balance.items():
            if not row or not old[key]:
                if row and key == "contractLiabilities":
                    try:
                        result["contract_blank"] = _contract_blank(prior, row["previous_cny"])
                    except INVALID:
                        pass
                    else:
                        gaps.append(stock["name"] + " 上季合同负债期末原栏为空，不能计算环比。")
                        continue
                gaps.append(stock["name"] + " 合同负债缺可比的两列原值。")
                continue
            row["quarter_change"] = company._pair(Decimal(row["current_cny"]), Decimal(old[key]["current_cny"]),
                                                  [row["page"], old[key]["page"]], "qoq_pct")
    except INVALID:
        gaps.append(stock["name"] + " 上一季合并报表或年初数待核，保留累计数。")
    return result


def _leads(key, title, relevant, pending, financial_revisions):
    if EVENT.search(title):
        relevant.append(key)
    if re.search("更正|修订|补充|变更|撤销|终止", title):
        if re.search("季[度报]|半年|年度报告|年报", title):
            financial_revisions.append(key)
        if re.search("订单|销售合同|购销|交付|回款|验收|送样", title):
            pending.append(key)


def _catalog_events(doc, stock, checked, cutoff):
    """目录只查变、查缺和核身份，绝不从标题推断订单履约。"""
    ref = doc["receipt"]
    code = stock["code"][:6]
    _check(ref["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
           and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]) and ref["file"] == f"raw/{ref['sha256']}.json"
           and ref["params"]["stock"].split(",")[0] == code and ref["params"]["pageNum"] == 1
           and cutoff <= _time(ref["received_at"]) <= checked, "EVENT_CATALOG")
    first, last = map(date.fromisoformat, ref["params"]["seDate"].split("~"))
    _check(first <= cutoff.date() == last, "EVENT_DATES")
    raw = exposure._raw(company.ROOT / ref["file"], ref["sha256"], 2_000_000)
    rows = raw["announcements"] or []
    listed = {r["id"]: r for r in doc["rows"]}
    _check(len(listed) == len(doc["rows"]) == len(rows) == len({r["announcementId"] for r in rows})
           and type(raw["totalAnnouncement"]) is int and raw["totalAnnouncement"] >= len(rows), "CATALOG_COUNT")
    pending, relevant, financial_revisions = [], [], []
    for item in rows:
        key = item["announcementId"]
        day = datetime.fromtimestamp(item["announcementTime"] / 1000, ZONE).date()
        title = item["announcementTitle"]
        _check(item["secCode"] == code and item["secName"] == stock["name"] and first <= day <= last
               and day == _time(listed[key]["listed_at"]).date() and title == listed[key]["title"]
               and listed[key]["url"] == company.CNINFO + item["adjunctUrl"], "EVENT_LISTING")
        if day >= cutoff.date():
            continue
        _leads(key, title, relevant, pending, financial_revisions)
    missing = raw["totalAnnouncement"] - len(rows)
    return dict(complete=doc.get("complete", True) is True and raw["hasMore"] is False and missing == 0,
                missing=missing, corrections=pending, financial_revisions=financial_revisions,
                relevant=relevant, sha256=ref["sha256"],
                received_at=ref["received_at"], first=str(first), last=str(last)), listed


def _overlap(rows, prior, first, missing):
    """只交叉核对范围首日。合并后条数相等也不能代表拿到本批第二页。"""
    def same(r):
        return _time(r["listed_at"]).date().isoformat() == first

    old = {key: r for key, r in prior.items() if same(r)}
    common = {key for key, r in rows.items() if same(r)}
    _check(common and common <= old.keys()
           and all(all(rows[k][field] == old[k][field] for field in ("id", "listed_at", "title", "url"))
                   for k in common), "OVERLAP_CONFLICT")
    extra = sorted(old.keys() - rows.keys())
    _check(len(extra) == missing and not (old.keys() & rows.keys()) - common, "OVERLAP_COUNT")
    added = [{key: old[k][key] for key in ("id", "title", "url", "listed_at")} for k in extra]
    return dict(received=len(rows), total=len(rows) + missing, overlap=len(common), added=added,
                union_count=len(rows) + len(added), prior_day=first)


def _prior_catalog(ctx, stock, current, receipt, rows, cutoff):
    """按缺页窗口首日找同账户同查询旧目录。旧收件必须在本次截点前已可见。"""
    day = date.fromisoformat(receipt["first"])
    folder = ROOT / f"daily-prediction-{day:%Y%m%d}-fund-008888"
    directory = folder / "worker-evidence/008888/observations"
    path = directory / "company-disclosure-catalog.json"
    if not path.is_file():
        path = directory / f"cninfo-company-through{day.day}.json"
    _check(path.resolve() == path and 0 < path.stat().st_size <= 2_000_000, "OVERLAP_PATH")
    binding = company.identity(read(folder / "run.json"))
    packet = read(path)
    earlier = _time(packet["cutoff"])
    _check(binding["owner_hash"] == ctx["owner_hash"] and binding["scope"] == ["008888"]
           and binding["day"] == str(earlier.date()) == str(day)
           and company.scheduled_information_cutoff(binding["window"], "008888") == earlier < cutoff, "OVERLAP_SCOPE")
    doc = packet["companies"][stock["code"][:6]]
    old, prior = _catalog_events(doc, stock, cutoff, earlier)
    params = doc["receipt"]["params"]
    _check(old["complete"] and {**params, "seDate": current["params"]["seDate"]} == current["params"]
           and current["source"] == doc["receipt"]["source"] == "CNINFO_PUBLIC_DISCLOSURE", "OVERLAP_QUERY")
    union = _overlap(rows, prior, receipt["first"], receipt["missing"])
    return dict(path=str(path), version=digest(packet), sha256=old["sha256"], received_at=old["received_at"],
                union=union)


def _stages(event):
    """订单收到、签订披露和生效条件分开。企业总收现不构成单笔到账证明。"""
    facts = event["facts"]
    stages = {k: facts.get(k) for k in company.STAGES}
    stages["signing"] = None
    if facts.get("order"):
        ref = event["source"]
        raw, receipt = company.read_original_receipt(ref["receipt"], "pdf", 20_000_000)
        _check(sha256(raw).hexdigest() == receipt["sha256"] == ref["sha256"]
               and receipt["received_at"] == ref["received_at"], "SIGNING_VERSION")
        pages = company.native_pdf_pages(raw, maximum=64, bounded=True, reader=lambda b: company.document_pdfium(b))
        body = _text("".join(pages)).replace("\uf06c", "")
        _check(company._stages(body) == facts, "ORDER_VERSION")
        matched = re.search(r"本次交易属于[^。，]{1,66}签订日常经营销售订单行为。", body)
        if matched and "关于签订日常经营重大订单的公告" in body[:160]:
            stages["signing"] = matched[0]
    event["stages"] = stages
    event["missing"] = [k for k, value in stages.items() if value is None]
    return event


def _packet(path, ctx, at):
    _check(path.resolve() == path and path.stat().st_size <= 2_000_000, "EVENT_PATH")
    packet = read(path)
    if "identity" not in packet or _time(packet["checked_at"]) > at:
        return None
    folder = path.parents[3]
    binding = company.identity(read(folder / "run.json"))
    cutoff, checked = _time(packet["cutoff"]), _time(packet["checked_at"])
    _check(binding == packet["identity"] and binding["scope"] == ["008888"]
           and binding["owner_hash"] == ctx["owner_hash"] and str(cutoff.date()) == binding["day"]
           and folder.name == f"daily-prediction-{cutoff:%Y%m%d}-fund-008888"
           and company.scheduled_information_cutoff(binding["window"], "008888") == cutoff <= checked,
           "EVENT_SCOPE")
    observations = path.parents[1] / "observations"
    refs, versions = {}, {}
    for name in ("events-new", "events-prior", "events-continuing"):
        source = observations / f"{name}.json"
        if not source.is_file():
            continue
        _check(source.resolve() == source and source.stat().st_size <= 2_000_000, "EVENT_SOURCE")
        doc = read(source)
        versions[name] = digest(doc)
        for key, item in doc.items():
            _check(key not in refs or refs[key] == item, "EVENT_CONFLICT")
            refs[key] = item
    catalogue = observations / "company-disclosure-catalog.json"
    _check(catalogue.resolve() == catalogue and catalogue.stat().st_size <= 2_000_000, "CATALOG_PATH")
    listings = read(catalogue)
    _check(_time(listings["cutoff"]) == cutoff, "EVENT_CUTOFF")
    proof = dict(path=str(path), version=digest(packet), checked_at=packet["checked_at"], cutoff=packet["cutoff"],
                 refs=versions, catalog=digest(listings))
    return packet, refs, listings["companies"], proof


def _add_event(items, blocked, event):
    """同一编号的不同版本不能相互覆盖。重复签收只计一次，客户与订单不跨公告合并。"""
    key = event["source"]["id"]
    if key in blocked:
        return 0
    if key in items:
        old = items[key]
        if (old["source"]["sha256"] != event["source"]["sha256"] or old["code"] != event["code"]
                or old["facts"] != event["facts"]):
            blocked.add(key)
            del items[key]
            return 0
        return 1
    items[key] = event
    return 0


def _events(ctx, at, stocks, period, sources, gaps, *, fresh_batch=None):
    items, blocked, pending, unverified = {}, set(), set(), set()
    revised_orders, revised_reports = set(), set()
    duplicates, checked_at, through = 0, None, None
    last_listing = {}
    # 仅查当前持仓披露期以来的签收索引。同一只基金可复核前一日证据，不读取整轮结论。
    for folder in ([fresh_batch] if fresh_batch else sorted(ROOT.glob("daily-prediction-????????-fund-008888"))):
        day = at.strftime("%Y%m%d") if fresh_batch else folder.name.split("-")[2]
        if not period.strftime("%Y%m%d") <= day <= at.strftime("%Y%m%d"):
            continue
        path = folder / "worker-evidence/008888/derived/checked-events.json"
        if not path.is_file():
            continue
        try:
            result = _packet(path, ctx, at)
            if result is None:
                continue
            packet, refs, listings, proof = result
            cutoff, checked = _time(proof["cutoff"]), _time(proof["checked_at"])
        except INVALID:
            gaps.append(day + " 经营公告来源、版本或绑定待核。")
            continue
        sources[day] = proof
        catalogue, last_listing = {}, {}
        for symbol, stock in stocks.items():
            try:
                receipt, rows = _catalog_events(listings[symbol[:6]], stock, checked, cutoff)
                if receipt["missing"] and not fresh_batch:
                    try:
                        current = listings[symbol[:6]]["receipt"]
                        receipt["crosscheck"] = _prior_catalog(ctx, stock, current, receipt, rows, cutoff)
                    except INVALID:
                        pass
                    else:
                        for extra in receipt["crosscheck"]["union"]["added"]:
                            _leads(extra["id"], extra["title"], receipt["relevant"],
                                   receipt["corrections"], receipt["financial_revisions"])
                if receipt["corrections"]:
                    revised_orders.add(symbol)
                if receipt["financial_revisions"]:
                    revised_reports.add(symbol)
                pending.update(receipt["corrections"])
                pending.update(receipt["financial_revisions"])
                unverified.update(receipt["relevant"])
                last_listing[symbol] = receipt
                catalogue[symbol] = rows
            except INVALID:
                last_listing[symbol] = dict(complete=False, missing=None)
        proof["listings"] = last_listing
        if catalogue:
            through = proof["cutoff"]
        for item in packet["items"]:
            try:
                if not EVENT.search(item["record"]["title"] + "".join(item["match"])):
                    continue
                key = item["key"]
                ref = refs[key]
                event = company._event(item, ref, stocks, cutoff, checked)
                if "original_entry" not in ref:
                    listing = catalogue[event["code"]][key]
                    _check(listing["url"] == item["url"] and listing["title"] == ref["title"]
                           and _time(listing["listed_at"]).date().isoformat() == item["listed_date"], "EVENT_VERSION")
                event["source"]["checked_at"] = proof["checked_at"]
                duplicates += _add_event(items, blocked, _stages(event))
                checked_at = max(checked_at, checked) if checked_at else checked
            except INVALID:
                key = str(item.get("key", "未知编号")) if isinstance(item, dict) else "未知编号"
                blocked.add(key)
                items.pop(key, None)
        if any(code not in catalogue for code in stocks):
            gaps.append(day + " 有公司公告目录未通过原件核对。")
    incomplete = {stocks[k]["name"]: v["missing"] for k, v in last_listing.items() if not v["complete"]}
    unions = {stocks[k]["name"]: v["crosscheck"]["union"] for k, v in last_listing.items() if "crosscheck" in v}
    if incomplete:
        gaps.append("当批公告目录未覆盖完整，" + "、".join(
            f"{name}缺{n}条" if n else f"{name}缺口待核" for name, n in incomplete.items()) + "。")
    if unions:
        gaps.append("、".join(unions) + "可由同源旧目录交叉核对缺少的编号，当批缺页仍待取证。")
    if blocked:
        gaps.append("存在更换版本或未通过复核的经营公告，已隔离对应编号。")
    if pending or unverified - items.keys():
        gaps.append("目录有尚待核实的经营公告或更正线索。")
    if not through or _time(through).date() < at.date():
        gaps.append("没有覆盖本次检查日的新公告核验，不能由此推断无变化。")
    # 更正线索不能证明原文仍有效，也不能代替正式更正原件。按主体隔离，保留相应的来源索引。
    verified = sorted((e for e in items.values() if e["code"] not in revised_orders),
                      key=lambda e: (e["source"]["listed_date"], e["source"]["id"]))
    if not verified or any(e["missing"] for e in verified):
        gaps.append("逐单签订、交付、验收、收入或实际到账仍有缺项。")
    meta = dict(latest_event_date=max((e["source"]["listed_date"] for e in verified), default=None),
                latest_event_checked_at=checked_at.isoformat() if checked_at else None, events_checked_through=through,
                duplicate_events=duplicates, conflicts=sorted(blocked), corrections_pending=sorted(pending),
                revised_orders=sorted(revised_orders), revised_reports=sorted(revised_reports),
                unverified_ids=sorted(unverified - items.keys()), incomplete_catalogs=incomplete,
                catalog_unions=unions, complete_catalogs=sum(r["complete"] for r in last_listing.values()))
    return verified, meta


def _group(rows, period, key, value):
    matched = [r for r in rows if r.get(period) and Decimal(r[period]["flows"][key][value]) < 0]
    return dict(names=[r["name"] for r in matched],
                weight_pct=str(sum((Decimal(r["weight_pct"]) for r in matched), Decimal(0)))
                if any(r.get(period) for r in rows) else None)


def analyze(ctx, at, *, pending_reports=(), pending_orders=(), extra=None, fresh_batch=None):
    """读取已核持仓版本，逐只复算累计与当季。缺资料时不补零，也不覆盖旧结果。"""
    brief = dict(period=None, verified_companies=0, quarter_companies=0, events=[])
    rows, gaps, sources = {}, [], {}
    output = dict(brief=brief, details=dict(stocks=rows, events=[]), sources=sources, gaps=gaps)
    try:
        _check(at.utcoffset() is not None, "TIMEZONE")
        at = at.astimezone(ZONE)
        book, index = verified_book(ctx, at)
        period = date.fromisoformat(book["as_of"])
        stocks = {s["code"]: s for s in book["top10"]}
        history = book.get("history_check", {})
        sources.update(holdings=book["reports"], history=history, index=dict(path=str(exposure.ISSUERS),
                       version=digest(index), checked_at=index["storage"]["checked_at"]), reports={}, events={})
    except INVALID:
        gaps.append("本次持仓、公司财报索引或证据时间未核过，不能沿用旧结论。")
        return output
    previous_end = date(at.year, (at.month - 1) // 3 * 3 + 1, 1) - timedelta(days=1)
    if period < previous_end:
        gaps.append("已经跨季，当前结果仅对应已核的披露期，不能代表新一季。")
    params = {}
    if fresh_batch:
        from app.services.fund_008888_sandbox_identity import bound

        binding = company.identity(bound(fresh_batch))
        _check(binding["owner_hash"] == ctx["owner_hash"]
               and company.scheduled_information_cutoff(binding["window"], "008888") == at, "FRESH_BATCH")
        params["fresh_batch"] = fresh_batch
    events, meta = _events(ctx, at, stocks, period, sources["events"], gaps, **params)
    if pending_reports or pending_orders:
        meta["revised_reports"] = sorted(set(meta["revised_reports"]) | set(pending_reports))
        meta["revised_orders"] = sorted(set(meta["revised_orders"]) | set(pending_orders))
        events = [e for e in events if e["code"] not in meta["revised_orders"]]
        gaps.append("新目录有更正线索，已隔离相关财报或订单，须等更正原件核实。")
    for code, stock in stocks.items():
        if code in history.get("excluded", {}) or code in meta["revised_reports"]:
            gaps.append(stock["name"] + " 本机财报历史已变或待核，未沿用旧数。")
            continue
        try:
            proof = sources["reports"][code] = {}
            opts = {} if extra is None else {"extra": extra.setdefault(code, {})}
            rows[code] = _stock(stock, index, period, proof, gaps, **opts)
        except INVALID:
            gaps.append(stock["name"] + " 当期合并报表、原件或披露时间核验未通过。")
    output["details"]["events"] = events
    for code, row in rows.items():
        row["events"] = [event["source"]["id"] for event in events if event["code"] == code]
    summary = [dict(id=e["source"]["id"], name=e["name"], date=e["source"]["listed_date"],
                    customer=e["facts"].get("customer"), product=e["facts"].get("product"),
                    amount_ex_tax_cny=e["facts"].get("amount_ex_tax_cny"), approximate=e["facts"].get("approximate"),
                    sample="sample" in e["facts"], verified=[k for k, v in e["stages"].items() if v],
                    missing=e["missing"]) for e in events]
    brief.update(period=str(period), verified_companies=len(rows), quarter_companies=sum(
        bool(r["quarter"]) for r in rows.values()), events=summary, **meta,
        contract_blanks={r["name"]: r["contract_blank"] for r in rows.values() if "contract_blank" in r},
        negative_cash=_group(rows.values(), "ytd", "operatingCashflow", "current_cny"),
        quarter_negative_cash=_group(rows.values(), "quarter", "operatingCashflow", "current_cny"),
        sales_cash_down=_group(rows.values(), "ytd", "salesCash", "change_cny"),
        quarter_sales_cash_down=_group(rows.values(), "quarter", "salesCash", "change_cny"),
        limits="金额为元。净现比为经营现金净额除以同期合并净利润。销售收现含预收和旧款，不能配给某笔订单。")
    return output
