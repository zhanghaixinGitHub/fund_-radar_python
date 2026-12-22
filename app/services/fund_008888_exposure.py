"""008888 试跑前只读审阅。按月锁定来源版本，不改旧评分、持仓、目录和任何发布结果。"""

import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select

from app.core.config import get_settings
from app.integrations.public_fund_reports import BODY_URL, announcement_params
from app.models.fund import SourceRegistry
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_chip_risk import _positions
from app.services.fund_evidence_index import Scope, stamp
from app.services.fund_exposure_common import PROJECT, ROOT, now, read
from app.services.fund_rating_monthly_r5 import _same_index_stock_book
from app.services.fund_rating_period import last_completed_month
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_source import RawArchive
from app.services.fund_ready_account import _session
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_stage4_rating_access import _unique
from app.services.material_content import document_pdfium, repository
from app.services.material_file_access import original_bytes
from app.services.original_downloads import _identities, _receipt_path, lookup_original
from app.services.shared_extraction import native_pdf_pages

CODE, ETF = "008888", "159995"
END, Q3, H1 = "2026-11-30", "2026-09-30", "2026-06-30"
# 这批材料的本机交叉核对已在该时刻前完成。不得用新结果回填更早的冻结窗口。
REVIEW_FROM = datetime(2026, 12, 17, 20, 36, tzinfo=ZONE)
PAIRS = {CODE: ETF, "012630": "159801", "012970": "159813"}
QUARTER = {CODE: ("MATERIALS", "market-maintenance"), ETF: ("TARGET:159995", "prediction-lookthrough")}
BASE = PROJECT / ".local-runs"
ISSUERS = BASE / "008888-company-operations-20261204/verified-evidence.json"
# 这是脚本适用的已复核版本。重出报告或历史收件时间改变一律重新核查。
REPORT_REFS = "b054fe71206482278cc04219161e10d27b4fc4727de4de434b679eb5c9ae2415"
ISSUER_REFS = "9f06663c50d8f842b682da8e0aa3d41795db873ba7f241446a87c6af2d184785"
BOOK_REFS = "5a9b0abfeb2f93347cd3fccec2bc4406bcde4c7a565ea2983cd58a00af50c4c1"
PEER_REFS = "fabbd6144def0eb2f7a843487f7b85e12f1b65f1a830a21ec211ed3c88aa984f"
CONTRACT = re.compile(r"国证半导体芯片指数收益率[×*]95%[+＋]"
                      r"(?:人民币活期存款税后利率|活期存款利率（税后）)[×*]5%")
MONTHLY = "7f518c41227d75d01bab36aacbabde6cd7be493f1d9b26093c0209a4be37d208"
DOSSIER = "c802cf239a381fa9939094067eb673e57c86b89a958efe9ba86363bd8cb29d28"
REVIEW = "d96742114e3922e551642db3567065102b128103038027219dacb425cc8ac583"
FIELDS = ("report", "holdings", "target_159995", "peer_eligibility", "peer_benchmarks", "theme_group", "peer_holdings")
INVALID = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError, FileNotFoundError)


def _check(ok, reason):
    if not ok:
        raise ValueError("CHIP_REVIEW_" + reason)


def _text(s):
    return re.sub(r"\s+", "", s).translate(str.maketrans("−－–", "---"))


def _raw(path, version, maximum):
    raw = original_bytes(path, expected_hash=version)
    _check(0 < len(raw) <= maximum and sha256(raw).hexdigest() == version, "SOURCE_HASH")
    return json.loads(raw, object_pairs_hook=_unique)


def _local(path, limit=256 * 1024):
    _check(path.resolve() == path and 0 < path.stat().st_size <= limit, "LOCAL_REFERENCE")
    return read(path)


def _dates(day, received, cutoff):
    event = date.fromisoformat(day)
    got = datetime.fromisoformat(received)
    _check(got.tzinfo is not None and event <= got.astimezone(ZONE).date() and got <= cutoff
           and event < cutoff.astimezone(ZONE).date(), "PUBLICATION_OR_RECEIPT")


def _quarter(code, snapshot, source, cutoff):
    fund = code == CODE
    _check(snapshot["fundCode"] == code and stamp(snapshot["collectedAt"]) <= stamp(cutoff), "SNAPSHOT_SCOPE")
    rows = snapshot["reports"]
    row, = [item for item in rows if item["endDate"] == max(r["endDate"] for r in rows)]
    key = row["id"]
    article = row["sourceArticleId"]
    _check(row["endDate"] == Q3 and row["fullDisclosure"] is False and row["publishedDate"] == source["published_on"]
           and source["sha256"] == key and source["article_id"] == article and source["file"] == f"sources/{key}.json"
           and source["url"] == BODY_URL and source["params"] == announcement_params(article), "REPORT_VERSION")
    _dates(row["publishedDate"], source["received_at"], cutoff)
    path = Path(get_settings().fund_material_directory) / QUARTER[code][1] / source["file"]
    raw = _raw(path, key, 512 * 1024)
    data = raw["data"]
    body = data["notice_content"]
    plain = _text(body)
    _check(raw["success"] == 1 and data["art_code"] == article and data["notice_date"][:10] == row["publishedDate"]
           and data["notice_title"] == row["title"] == source["title"] and data["attach_url"] == row["sourceUrl"]
           and plain.startswith(row["title"] + "2026年9月30日") and "基金主代码159995" in plain
           and any(s["stock"] == code and (not fund or s["short_name"].endswith("联接C"))
                   for s in data["security"]), "REPORT_ORIGINAL")
    weights, target = _positions({"body": body}, fund)
    stocks = {r["stockCode"]: r["stockName"] for r in row["holdings"]}
    _check(len(stocks) == len(weights) == len(row["holdings"]) == 10 and
           sum(weights.values()) == Decimal(str(row["disclosedWeightPct"])), "REPORT_TOTAL")
    for item in row["holdings"]:
        ident = item["stockCode"]
        _check(re.fullmatch(r"\d{6}\.(?:SH|SZ)", ident) and ident[:6] + item["stockName"] in plain
               and weights[ident[:6]] == Decimal(str(item["weightPct"])), "REPORT_STOCK")
    if fund:
        link, = [h for g in row["investmentGroups"] if g["name"] == "基金持仓" for h in g["holdings"]]
        _check(link["stockName"] == "华夏国证半导体芯片交易型开放式指数证券投资基金"
               and link["stockCode"] in ("", ETF, ETF + ".SZ") and Decimal(str(link["weightPct"])) == target,
               "ETF_IDENTITY")
    return dict(code=code, target=target, stocks=stocks, weights={i: weights[i[:6]] for i in stocks},
                version=key, published_on=row["publishedDate"], received_at=source["received_at"])


def _combine(direct, etf):
    share = direct["target"]
    _check(direct["code"] == CODE and etf["code"] == ETF and direct["stocks"] == etf["stocks"]
           and direct["weights"].keys() == etf["weights"].keys() == direct["stocks"].keys(), "COVERAGE")
    _check(len(direct["stocks"]) == 10 and all(w is not None for m in (direct, etf) for w in m["weights"].values())
           and 0 < share <= 100 and sum(direct["weights"].values()) + share <= 100
           and sum(etf["weights"].values()) <= 100, "WEIGHT")
    rows = []
    for security, name in direct["stocks"].items():
        own, part = direct["weights"][security], etf["weights"][security]
        _check(0 < own <= 100 and 0 < part <= 100, "WEIGHT")
        via = share * part / 100
        rows.append(dict(code=security, name=name, direct_pct=str(own), etf_pct=str(part),
                         via_etf_pct=str(via), combined_pct=str(own + via)))
    rows.sort(key=lambda r: (-Decimal(r["combined_pct"]), r["code"]))
    known = sum(Decimal(r["combined_pct"]) for r in rows)
    _check(0 < known <= 100, "WEIGHT")
    return dict(as_of=Q3, basis="DISCLOSED_ONLY", target=ETF, target_fund_pct=str(share), top10=rows,
                covered_pct=str(known), uncovered_pct=str(100 - known), full_portfolio=False,
                reports={r["code"]: {k: r[k] for k in ("version", "published_on", "received_at")}
                         for r in (direct, etf)})


def _disclosed(cutoff):
    """直接按两只基金的档案定位原始披露，保留同一组固定版本和首收时刻的校验。"""
    root = Path(get_settings().fund_material_directory)
    data, reports, refs = {}, {}, {}
    for code, (field, subdir) in QUARTER.items():
        data[code] = _local(root / f"{code}.json")
        report = max(data[code]["reports"], key=lambda row: row["endDate"])
        catalog = _local(root / subdir / "funds" / f"{code}.json")
        article = report["sourceArticleId"]
        item = catalog["entries"][article]
        _check(catalog["fund_code" if code == CODE else "target_fund_code"] == code
               and item["report_id"] == report["id"] and item["entry"]["id"] == article
               and item["status"] == "PUBLISHED" and not item["issues"]
               and item["fingerprint"] == digest(item["entry"]), "REPORT_REGISTRATION")
        refs[field] = item["source"]
    _check(len(refs) == 2 and digest(refs) == REPORT_REFS, "REPORT_REFERENCE")
    for code, (field, _) in QUARTER.items():
        reports[code] = _quarter(code, data[code], refs[field], cutoff)
    return _combine(reports[CODE], reports[ETF]), data[CODE]["companies"]


def identity_report(proof, reviewed):
    """两份管理人估值公告的身份引文来自同一季报。按原文和首收登记重建单篇核对材料。"""
    _check(digest(proof) == "b3238906a31655b637319f09cd9818638fa0557b75a91747fe251e4b2b1b54b3",
           "IDENTITY_REFERENCE")
    root = Path(get_settings().fund_material_directory) / QUARTER[CODE][1]
    catalog = _local(root / "funds" / f"{CODE}.json")
    article = proof["document_id"].removeprefix("manual20261028:quarter:")
    item = catalog["entries"][article]
    report = item["source"]
    key = report["sha256"]
    _check(catalog["fund_code"] == CODE and key == item["report_id"] and item["entry"]["id"] == article
           and item["status"] == "PUBLISHED" and not item["issues"] and item["fingerprint"] == digest(item["entry"])
           and report["url"] == BODY_URL and report["params"] == announcement_params(article)
           and re.fullmatch("[a-f0-9]{64}", key) and report["file"] == f"sources/{key}.json", "IDENTITY_REPORT")
    _dates(report["published_on"], report["received_at"], reviewed)
    path = root / report["file"]
    data = _raw(path, key, 512 * 1024)["data"]
    _check(article == data["art_code"] == report["article_id"] and report["published_on"] == data["notice_date"][:10]
           and any(s["stock"] == CODE and s["short_name"].endswith("联接C") for s in data["security"]),
           "IDENTITY_ARTICLE")
    body = data["notice_content"]
    document = dict(id=proof["document_id"], kind="REPORT", codes=[CODE], body=body, body_hash=digest(body),
                    available_at=report["received_at"], published_date=report["published_on"],
                    url=BODY_URL, raw_sha256=key)
    return dict(fund_code=CODE, documents=[document])


def _monthly(cutoff, exposure):
    path = archive_root() / "pipeline/monthly-input-reviews/2026-11/008888.json"
    _check(sha256(path.read_bytes()).hexdigest() == REVIEW, "MONTHLY_VERSION")
    review = read(path)
    inputs = review["r5_inputs"]
    pointer = _local_pointer()
    _check(pointer["fund_code"] == CODE and pointer["as_of_date"] == END and pointer["dossier"]["sha256"] == DOSSIER
           and pointer["dossier"]["file"] == f"sources/pipeline/{DOSSIER}.json", "DOSSIER_POINTER")
    dossier = _raw(archive_root() / pointer["dossier"]["file"], DOSSIER, 128 * 1024)
    item, = dossier["entries"]
    _check(item["fund_code"] == CODE and item["share_class"] == "C" and item["as_of_date"] == END
           and item["holding_date"] == Q3 and item["research_archive"]["sha256"] == MONTHLY
           and item["original_report_archive"]["sha256"] == review["primary_report_hash"]
           and stamp(item["verified_at"]) <= stamp(cutoff), "DOSSIER_VERSION")
    doc = _raw(archive_root() / f"sources/pipeline/{MONTHLY}.json", MONTHLY, 256 * 1024)
    _check(review["share_class"] == "C" and review["as_of_date"] == inputs["as_of_date"] == doc["as_of"] == END
           and review["fund_code"] == inputs["fund_code"] == doc["code"] == CODE
           and doc["revision"] == "chip-link-composite-v1" and stamp(inputs["verified_at"]) <= stamp(cutoff),
           "MONTHLY_SCOPE")
    observations = doc["observations"]
    holdings = observations["holdings"]["values"]
    peers = holdings["peers"]
    ours, = [r for r in peers if r["code"] == CODE]
    _check(holdings["report_date"] == exposure["as_of"] and len(set(r["code"] for r in peers)) == len(peers)
           and Decimal(ours["largest"]) == Decimal(exposure["top10"][0]["combined_pct"])
           and Decimal(ours["top_ten"]) == Decimal(exposure["covered_pct"]), "MONTHLY_RECONCILIATION")
    risk = observations["risk"]["values"]["benchmarks"]
    _check(len(set(r["index"] for r in risk)) == len(risk), "DUPLICATE_BENCHMARK")
    for key in ("one_year", "three_year"):
        group = observations["return"]["values"][key]["peers"]
        _check(len(group) == len(PAIRS) and {r["code"] for r in group} == PAIRS.keys(), "RETURN_GROUP")
    return inputs, dict(monthly_version=MONTHLY, verified_at=item["verified_at"], own_concentration_matches=True,
                        missing_peer_books=sorted(r["code"] for r in peers if r["code"] != CODE),
                        benchmark_ids=sorted(r["index"] for r in risk), theme_count=len(peers))


def _quarter_peer(code, data, body):
    plain = _text(body)
    _check(plain.startswith(data["notice_title"] + "2026年9月30日") and PAIRS[code] in plain[:5000]
           and code in plain[:5000] and CONTRACT.search(plain)
           and any(r["stock"] == code and r["short_name"].endswith("联接C") for r in data["security"]),
           "QUARTER_PEER")
    direct, share = _positions({"body": body}, True)
    if code == "012970":
        # 鹏华在 5.9 以净资产为分母，5.1 的总资产比例不能用于穿透。
        section = plain.split("前十名基金投资明细", 1)[-1].split("5.10", 1)[0]
        _check("1权益投资--其中：股票--2基金投资" in plain and "前十名股票投资明细注：无。" in plain
               and "净值比例（%）" in section and "1,330,228,219.9894.53" in section, "NAV_DENOMINATOR")
        share = Decimal("94.53")
    elif code == "012630":
        _check("前十名股票投资明细本基金本报告期末未持有股票。" in plain, "DIRECT_MISSING")
    _check(share and 0 < share <= 100 and len(direct) == (10 if code == CODE else 0), "DISCLOSED_SHARE")
    return dict(target=PAIRS[code], target_pct=str(share), direct_count=len(direct), as_of=Q3,
                published_on=data["notice_date"][:10])


def _peers(inputs, cutoff):
    perf = inputs["performance"]
    cohort = perf["cohort_ref"]
    refs = inputs["book_refs"]
    _check(set(refs) == PAIRS.keys() | set(PAIRS.values()) and set(perf["funds"]) == set(PAIRS), "COHORT_SCOPE")
    selected = {k: inputs["sources"][k] for k in [cohort, *refs.values()]}
    _check(digest(selected) == BOOK_REFS and perf["sources"][cohort] == selected[cohort], "COHORT_VERSION")
    latest = {c: perf["funds"][c]["contract_report_ref"] for c in PAIRS}
    current = {k: inputs["sources"][k] for k in latest.values()}
    _check(digest(current) == PEER_REFS and all(ref == perf["sources"][k] for k, ref in current.items()),
           "QUARTER_REFERENCE")
    archive = RawArchive(dict(inputs, sources={**selected, **current}), archive_root())
    quarter_funds = {}
    for code, key in latest.items():
        ref = archive.original(key)
        _dates(ref["published_on"], ref["acquired_at"], cutoff)
        response = archive.json(key)
        data = response["data"]
        _check(response["success"] == 1 and ref["url"] == BODY_URL and ref["http_status"] == 200
               and ref["params"] == announcement_params(data["art_code"])
               and data["notice_date"][:10] == ref["published_on"], "QUARTER_SOURCE")
        quarter_funds[code] = dict(_quarter_peer(code, data, archive.body(key)), version=key)
    group = archive.json(cohort)
    _check(group["peers"] == sorted(set(PAIRS) - {CODE}) and group["each_legal_product_once"] is True
           and group["target_all_share_classes_excluded"] == ["008887", CODE]
           and stamp(group["frozen_at"]) <= stamp(cutoff), "COHORT")
    contracts = {r["ts_code"]: r for r in group["funds"]}
    _check(len(contracts) == len(group["funds"]) == len(PAIRS), "DUPLICATE_SHARE")
    books = {}
    for code, key in refs.items():
        ref = archive.original(key)
        _dates(ref["published_on"], ref["acquired_at"], cutoff)
        data = archive.json(key)["data"]
        _check(ref["url"] == "https://np-cnotice-stock.eastmoney.com/api/content/ann?client_source=web&show_all=1"
               + "&art_code=" + data["art_code"] and data["notice_date"][:10] == ref["published_on"]
               and data["notice_title"] == ref["title"] and any(x["stock"] == code for x in data["security"]),
               "COHORT_ORIGINAL")
        body = _text(archive.body(key))
        if code in PAIRS:
            company = contracts[code + ".OF"]
            _check(company["name"].endswith("联接-C") and company["status"] == "L" and not company["due_date"]
                   and company["found_date"] <= "20231130" and group["relationships_to_verify"][code][1] == PAIRS[code]
                   and PAIRS[code] in body and any(x["stock"] == code and x["short_name"].endswith("联接C")
                                                  for x in data["security"])
                   and CONTRACT.search(body), "PEER_BENCHMARK")
        books[code] = _same_index_stock_book(archive, key, code)
        _check(books[code]["nav"] > 0, "PEER_NAV")
    samples = {}
    for code, etf in PAIRS.items():
        fund, target = books[code], books[etf]
        _check(fund["nav"] >= fund["fund_investment"] > 0 and target["stock_total"] > 0, "PEER_TARGET")
        samples[code] = dict(etf=etf, direct=len(fund["positions"]), underlying=len(target["positions"]),
                             target_pct=str(round(fund["fund_investment"] * 100 / fund["nav"], 4)))
    split = _split(archive.body(refs[ETF]))
    return dict(return_group=samples, book_date=H1, same_index="980017", independent_peers=2, target_split=split,
                quarter_funds=quarter_funds, same_index_missing_target_books=["159801", "159813"],
                book_versions=refs, current_peer_rank_verified=False, current_dividends_verified=False)


def _pdf(report):
    ref = report["original"]
    _, request = _identities(report["url"], "pdf", None, report["id"])
    _check(ref["request_hash"] == request and read(_receipt_path("original-downloads", request)) == ref,
           "COMPANY_RECEIPT")
    try:
        raw, receipt = lookup_original(report["url"], "pdf", 20_000_000, version=report["id"])
        _check(receipt == ref and len(raw) == ref["byte_count"] and sha256(raw).hexdigest() == ref["sha256"],
               "COMPANY_HASH")
        # 使用已有解析器的内存模式，不触发写缓存，也不另外保存整篇原文。
        return native_pdf_pages(raw, maximum=64, bounded=True, reader=lambda b: document_pdfium(b)), "ORIGINAL_PDF"
    except FileNotFoundError:
        stored = repository().get(source_hash=ref["sha256"], fresh=True)
        _check(stored and stored.kind == "PDF" and stored.complete and stored.source_hash == ref["sha256"]
               and stored.source_size == ref["byte_count"], "COMPANY_STORED_VERSION")
        return stored.extracted["pdfium"], "VERIFIED_STORED_TEXT"


def _figures(report, pages, code, name):
    text = _text("".join(pages))
    _check(code[:6] in text[:1500] and name in text[:1500] and "2026年第三季度报告" in text[:1500]
           and len(pages) == report["pages"], "COMPANY_IDENTITY")
    rows = {}
    for key, title in (("revenue", "营业总收入"), ("netProfit", "归属于母公司股东的净利润"),
                       ("operatingCashflow", "经营活动产生的现金流量净额")):
        proof = report["from"][key]
        unit = proof["unit"]
        _check(unit in {"元", "千元"} and 1 <= proof["page"] <= len(pages), "COMPANY_UNIT")
        statement = "现金流量表" if key == "operatingCashflow" else "利润表"
        heading = re.search(r"合并(?:年初到报告期末)?" + statement, text)
        _check(heading is not None, "COMPANY_PERIOD")
        block = text[heading.start():heading.start() + 210]
        _check(("年初到报告期末" in block or "2026年1—9月" in block) and "单位：" + unit in block, "COMPANY_UNIT")
        current = Decimal(str(report["values"][key]))
        previous = Decimal(str(proof["previous"]))
        _check(current.is_finite() and previous.is_finite(), "COMPANY_AMOUNT")
        amounts = ""
        for amount in (current, previous):
            scale = 1000 if unit == "千元" else 1
            precision = 0 if scale == 1000 else 2
            value = f"{amount / scale:,.{precision}f}"
            _check(Decimal(value.replace(",", "")) * scale == amount, "COMPANY_SCALE")
            amounts += value
        page = _text(pages[proof["page"] - 1])
        match = re.escape(title) + r"(?:（净亏损以“-”号填列）)?" + re.escape(amounts)
        _check(re.search(match, page) and amounts in _text(proof["line"]), "COMPANY_STATEMENT")
        rows[key] = (current, previous)
    return rows


def _issuer(report, stock, cutoff):
    code, name = stock["stockCode"], stock["stockName"]
    catalog = report["catalog"]
    _check(catalog["url"] == "https://www.cninfo.com.cn/new/hisAnnouncement/query"
           and re.fullmatch(r"[a-f0-9]{64}", catalog["sha256"])
           and catalog["file"] == "raw/" + catalog["sha256"] + ".json", "COMPANY_CATALOG")
    listing = _raw(ROOT / catalog["file"], catalog["sha256"], 2_000_000)
    entry, = [r for r in listing["announcements"] if r["announcementId"] == report["id"]]
    public = datetime.fromtimestamp(entry["announcementTime"] / 1000, ZONE).date().isoformat()
    q3, = [row for row in stock["history"] if row["endDate"] == Q3]
    _check(entry["secCode"] == code[:6] and entry["secName"] == name and entry["announcementTitle"] == report["title"]
           and report["url"] == q3["sourceUrl"] == "https://static.cninfo.com.cn/" + entry["adjunctUrl"]
           and q3 == report["values"] and q3["publishedDate"] == public == report["published"],
           "COMPANY_CATALOG_VERSION")
    _dates(public, catalog["received_at"], cutoff)
    _dates(public, report["original"]["received_at"], cutoff)
    pages, mode = _pdf(report)
    rows = _figures(report, pages, code, name)
    cash, prior_cash = rows["operatingCashflow"]
    return dict(code=code, report=report["id"], version=report["original"]["sha256"], published_on=public,
                received_at=report["original"]["received_at"],
                mode=mode, revenue_up=rows["revenue"][0] > rows["revenue"][1],
                profit_up=rows["netProfit"][0] > rows["netProfit"][1], operating_cash_cny=str(cash),
                prior_operating_cash_cny=str(prior_cash), turned_negative=cash < 0 <= prior_cash)


def _companies(exposure, stocks, cutoff):
    source = _local(ISSUERS)
    _check(digest(source) == ISSUER_REFS and source["fundCode"] == CODE
           and source["fundReportId"] == exposure["reports"][CODE]["version"], "ISSUER_INDEX")
    weights = {row["code"]: Decimal(row["combined_pct"]) for row in exposure["top10"]}
    names = {row["code"]: row["name"] for row in exposure["top10"]}
    rows, missing = [], []
    for code in weights:
        try:
            stock, = [s for s in stocks if s["stockCode"] == code and s["stockName"] == names[code]]
            report, = [r for r in source["sources"][code]["financials"] if r["values"]["endDate"] == Q3]
            rows.append(_issuer(report, stock, cutoff))
        except INVALID:
            missing.append(code)
    negative = [r["code"] for r in rows if r["turned_negative"] and r["profit_up"]]
    return dict(period="2026-01-01/2026-09-30", verified=len(rows), missing=missing, rows=rows,
                originals=sum(r["mode"] == "ORIGINAL_PDF" for r in rows),
                stored_text=sum(r["mode"] == "VERIFIED_STORED_TEXT" for r in rows),
                profit_up_cash_turned_negative=negative,
                risk_weight_pct=str(sum(weights[c] for c in negative)) if rows else None,
                order_and_payment_verified=False, subsequent_events_verified=False)


def _local_pointer():
    path = archive_root() / "pipeline/updates/008888.json"
    _check(path.resolve() == path and 0 < path.stat().st_size <= 8192, "POINTER_PATH")
    return json.loads(path.read_bytes(), object_pairs_hook=_unique)


def _split(body):
    text = _text(body)
    phrase = ("2026年7月6日（份额拆分权益登记日）进行了基金份额拆分，拆分比例为1：2。"
              "拆分前基金份额总额为11,195,563,006.00份，拆分后基金份额总额为22,391,126,012.00份")
    _check(text.count(phrase) == 1 and "或有事项、资产负债表日后事项的说明" in text.split(phrase)[0], "ETF_SPLIT")
    return dict(registration_date="2026-07-06", factor=2, published_on="2026-08-31", retrospective=True)


def _permissions(session):
    return session.execute(select(SourceRegistry.__table__).where(
        SourceRegistry.source_code == "EASTMONEY_FUND")).mappings().first()


def _permit(row, scope, cutoff, current, field, reports):
    """按来源获得时间、季度、使用目的和本机账号逐项验权，不从公开可读推断可自动使用。"""
    if not row:
        return None
    try:
        grant = json.loads(row["license_scope"], object_pairs_hook=_unique)
        start = stamp(grant["valid_from"])
        if not (row["source_code"] == "EASTMONEY_FUND" and row["enabled"] is True
                and isinstance(row["authorized_api_names"], list) and "REPORT_BODY" in row["authorized_api_names"]
                and type(row["retention_days"]) is int and row["retention_days"] > 0
                and type(row["rate_limit_per_minute"]) is int and row["rate_limit_per_minute"] > 0
                and grant["use"] == "AUTHORIZED_RESEARCH_REPLAY" and grant["store_original"] is True
                and grant["recheck"] is True and grant["owner_hash"] == scope.owner_hash
                and isinstance(grant["permissions"], list)
                and stamp(row["authorization_verified_at"]) <= start <= stamp(cutoff) <= stamp(current)
                and stamp(current) < stamp(grant["expires_at"])
                and date.fromisoformat(grant["period_from"]) <= date.fromisoformat(Q3)
                <= date.fromisoformat(grant["period_through"])):
            return None
        needed = {"report": (CODE,), "target_159995": (ETF,), "holdings": (CODE, ETF)}[field]
        for code in needed:
            rule = dict(fund_code=CODE, purpose="RATING", resource="REPORT_BODY",
                        entity="fund:" + code, market="CN", field=field, basis="DISCLOSED_NAV_WEIGHT")
            received = datetime.fromisoformat(reports[code]["received_at"])
            if (rule not in grant["permissions"] or not start <= stamp(received) <= stamp(cutoff)
                    or received + timedelta(days=row["retention_days"]) <= current):
                return None
        return digest([str(row["source_id"]), row["source_code"], stamp(row["authorization_verified_at"]),
                       row["retention_days"], row["rate_limit_per_minute"], grant])
    except INVALID:
        return None


def _checks(row, scope, cutoff, current, exposure, comparison):
    outcomes = {}
    for field in FIELDS:
        version = digest([field, MONTHLY, REPORT_REFS, BOOK_REFS, PEER_REFS])
        if field in {"report", "holdings", "target_159995"}:
            grant = _permit(row, scope, cutoff, current, field, exposure["reports"])
            status = "CHECKED" if grant else "NO_PERMISSION"
            reason = "SAME_MONTH_DISCLOSED_ONLY" if grant else "HISTORICAL_DISCLOSURE_RIGHTS_UNPROVEN"
            count = 2 if field == "holdings" else 1
        else:
            # 6 月中报只验证同指数关系。主题集中度、不同基准的风险、份额资格各自还需本期资料。
            grant = None
            status = "REVIEW_REQUIRED"
            reason, count = {
                "peer_eligibility": ("CURRENT_SHARE_AND_RIGHTS_PENDING", 9),
                "peer_benchmarks": ("BENCHMARK_SERIES_PENDING", 0),
                "theme_group": ("THEME_UNIVERSE_PENDING", 0),
                "peer_holdings": ("SAME_QUARTER_PEER_BOOKS_PENDING", 0),
            }[field]
        outcomes[field] = dict(status=status, reason=reason, version=version, source_count=count, grant=grant,
                               as_of=END, verified_at=comparison["verified_at"])
    return outcomes


def _review(scope, cutoff, current):
    _check(scope.fund_code == CODE and scope.keys()["cutoff"] == stamp(cutoff)
           and scope.owner_hash == digest(owner_id()) and stamp(cutoff) <= stamp(current)
           and str(last_completed_month(cutoff.astimezone(ZONE).date())) == END, "REVIEW_SCOPE")
    exposure, stocks = _disclosed(cutoff)
    inputs, peers = _monthly(cutoff, exposure)
    return exposure, stocks, inputs, peers


def apply_existing(session, scope, cutoff, dates, available):
    """只补同月已核的非日序列依赖，不更改历史观察、评分或其他条线的可用日期。"""
    if scope.fund_code != CODE or not dates or dates[-1] != END or stamp(cutoff) < stamp(REVIEW_FROM):
        return
    try:
        current = now()
        exposure, _, inputs, peers = _review(scope, cutoff, current)
        outcomes = _checks(_permissions(session), scope, cutoff, current, exposure, peers)
        try:
            _peers(inputs, cutoff)
        except INVALID:
            outcomes["peer_eligibility"] = dict(status="VERSION_REVIEW", reason="COHORT_VERSION_PENDING")
    except INVALID:
        outcomes = {field: dict(status="VERSION_REVIEW", reason="SCOPE_OR_SOURCE_CHANGED") for field in FIELDS}
    checks = available.setdefault("_rating_checks", {})
    for field, result in outcomes.items():
        if result["status"] == "CHECKED":
            available[field] = True
        elif checks.get(field, {}).get("source") == "CHIP_DISCLOSURE":
            available.pop(field, None)
        checks[field] = dict(result, source="CHIP_DISCLOSURE")


def run():
    """只核现有原件和当时证据。结果限本机试跑前核查，不是正式通过凭证。"""
    current = now()
    scope = Scope(digest(owner_id()), CODE, "preflight-008888", current.isoformat())
    result = dict(fund_code=CODE, as_of=END, reviewed_at=current.isoformat(), ready=False, network_requests=0,
                  production_writes=0, production_accepted=0, evidence_eligible=False)
    try:
        exposure, stocks, inputs, peers = _review(scope, current, current)
    except INVALID:
        return dict(result, gaps=["DISCLOSURE_OR_MONTHLY_VERSION_PENDING"], checks={})
    with _session() as session:
        checks = _checks(_permissions(session), scope, current, current, exposure, peers)
    gaps = [v["reason"] for v in checks.values() if v["status"] != "CHECKED"]
    try:
        peers.update(_peers(inputs, current))
    except INVALID:
        gaps.append("COHORT_VERSION_PENDING")
    try:
        companies = _companies(exposure, stocks, current)
    except INVALID:
        companies = dict(verified=0, missing=[row["code"] for row in exposure["top10"]])
    if companies["missing"]:
        gaps.append("COMPANY_REPORT_PENDING")
    gaps.extend(("POST_REPORT_EVENTS_PENDING", "ORDER_DELIVERY_PAYMENT_PENDING", "UNDISCLOSED_PORTFOLIO_UNKNOWN"))
    return dict(result, exposure=exposure, companies=companies, peers=peers, checks=checks, gaps=sorted(set(gaps)))
