"""只读核对旧月评的原件、观测版本和适用期。只写独立诊断报告。"""

import json
import re
from datetime import date, datetime
from decimal import Decimal as D
from decimal import localcontext
from itertools import pairwise
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import text

from app.commands.fund_daily_candidate_check import _fetch
from app.commands.fund_daily_rating_dependencies import BASE, DAY, LOCAL, MONTH, ROOT, _archive, _json, _load, _notice
from app.db.session import get_nav_preview_engine
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import ROOT as SHARED
from app.services.fund_rating_market_review import annual_fee_score, fee_profile, normalized_text
from app.services.material_content import MaterialRepository, document_reader
from app.services.official_fund_nav import DBFUND_SOURCE_CODE as DB
from app.services.original_downloads import _identities, _receipt_path

FIRST = "2023-11-30"
HB = LOCAL / "daily-prediction-20261216-fund-017437"
PRODUCT = "华宝纳斯达克精选股票型发起式证券投资基金(QDII)"
BENCHMARK = "https://www.chinaamc.com/fund/008888/yjzoust_all.js"


def require(condition, error):
    if not condition:
        raise ValueError("F01_RATING_" + error)


def iso(value):
    return date.fromisoformat(value).isoformat()


def review(code):
    row = _load(ROOT / "pipeline/monthly-input-reviews" / MONTH[:7] / f"{code}.json")
    for item in [row, row["r5_inputs"]]:
        require(item["fund_code"] == code and item["as_of_date"] == MONTH, "MONTH")
    require(row["share_class"] == "C", "SHARE")
    return row["r5_inputs"]


def pipeline(repo, ref):
    sha = ref["sha256"]
    suffix = Path(ref["file"]).suffix
    require(re.fullmatch("[a-f0-9]{64}", sha) and suffix in {".js", ".json", ".html", ".txt"}
            and ref["file"] == f"sources/pipeline/{sha}{suffix}", "PATH")
    path = ROOT / ref["file"]
    require(path == path.resolve(), "SYMLINK")
    raw, _ = _fetch(path, sha, repo)
    require(ref.get("bytes", len(raw)) == len(raw), "SIZE")
    return raw


def table(doc, ref, api):
    data = doc["data"]
    fields = data["fields"]
    require(ref["api_name"] == api and ref["http_status"] == 200 and ref["archive_kind"] == "ORIGINAL"
            and ref["params"] == ref["params_without_credentials"] and doc["code"] == 0
            and data["has_more"] is False and len(fields) == len(set(fields)), "TABLE")
    return [dict(zip(fields, item, strict=True)) for item in data["items"]]


def split_nav(rows, params):
    """原回包整体存疑时也允许按日期做对照。对照不意味着恢复其来源资格。"""
    first, last = iso(params["start_date"]), iso(params["end_date"])
    require(first <= last and rows, "NAV_RANGE")
    inside, outside = {}, {}
    for row in rows:
        day = iso(row["nav_date"])
        require(row["ts_code"] == params["ts_code"] and day not in inside and day not in outside, "NAV_IDENTITY")
        values = tuple(D(str(row[k])) for k in ("unit_nav", "accum_nav", "adj_nav"))
        require(all(v.is_finite() and v > 0 for v in values) and day <= iso(row["ann_date"]) < DAY, "NAV_VALUE")
        (inside if first <= day <= last else outside)[day] = (*values, iso(row["ann_date"]))
    return inside, outside


def db_nav(conn):
    # 只查 002112 登记区间的两家来源。计划改变时拒绝顺序扫描。
    sql = """
        SELECT n.nav_date,s.source_code,n.unit_nav,n.accumulated_nav,n.adjusted_nav,n.ann_date,
               n.content_hash,n.updated_at
        FROM nav_daily n JOIN source_registry s USING(source_id)
        WHERE n.fund_code='002112' AND n.nav_date BETWEEN DATE '2026-11-25' AND DATE '2026-11-30'
        AND s.source_code IN (:a,:b) ORDER BY n.nav_date,s.source_code LIMIT 13
    """
    params = dict(a=DB, b=TS)
    plan = " ".join(conn.execute(text("EXPLAIN " + sql), params).scalars())
    require("Seq Scan" not in plan and "Index Cond" in plan and "fund_code" in plan, "INDEX")
    rows = conn.execute(text(sql), params).mappings().all()
    result = {(str(r["nav_date"]), r["source_code"]): r for r in rows}
    require(len(result) == len(rows) <= 12, "DB_ROWS")
    return result


def debang(conn, facts):
    monthly = review("002112")
    checksum = facts["input_archive"]
    require(_archive(dict(sha256=checksum, file=f"sources/pipeline/{checksum}.json")) == monthly, "INPUT_VERSION")
    ref = monthly["sources"][monthly["target_nav_ref"]]
    params = ref["params"]
    require(ref["sha256"] == monthly["target_nav_ref"] == facts["originals"]["target_nav_ref"]
            and params == dict(ts_code="002112.OF", start_date="20261125", end_date="20261130"), "REQUEST")
    doc = _archive(ref)
    inside, outside = split_nav(table(doc, ref, "fund_nav"), params)
    generation = _load(LOCAL / "daily-prediction-20261216-fund-002112/monthly/2026-11/002112/preparation"
                       / "generation-state.json")["result"]
    provider = generation["provider_ref"]
    normalized = _archive(provider)
    require(generation["fund_code"] == normalized["fund_code"] == "002112" and generation["as_of_date"] == MONTH
            and normalized["source"]["source_code"] == TS and provider["archive_kind"] == "DERIVED", "DERIVED")
    daily = normalized["history"]
    snapshot = {x["nav_date"]: x for x in daily["rows"]}
    require(len(snapshot) == len(daily["rows"]) and daily["dates"][-1] == MONTH, "HISTORY")
    db = db_nav(conn)
    comparisons = []
    for day in [v for v in daily["dates"] if iso(params["start_date"]) <= v <= MONTH]:
        ts, official = db.get((day, TS)), db.get((day, DB))
        snap = snapshot[day]
        old = tuple(D(snap[k]) for k in ("unit_nav", "accumulated_nav", "adjusted_nav")) + (snap["ann_date"],)
        match = ts and old == (ts["unit_nav"], ts["accumulated_nav"], ts["adjusted_nav"], str(ts["ann_date"]))
        comparisons.append(dict(
            day=day, raw_vs_snapshot="MISSING" if day not in inside else "MATCH" if inside[day] == old else "CONFLICT",
            vendor_version="MISSING" if not ts else "MATCH" if match and ts["content_hash"] == snap["content_hash"]
            else "CHANGED", snapshot_row_hash=snap["content_hash"],
            manager="MISSING" if not official else "MATCH"
            if old[:2] == (official["unit_nav"], official["accumulated_nav"])
            else "CONFLICT", manager_row_hash=official["content_hash"] if official else None,
            manager_updated_at=official["updated_at"].isoformat() if official else None,
        ))
    return dict(request=params, acquired_at=ref["acquired_at"], original=ref["sha256"], input_archive=checksum,
                request_digest=digest(params), snapshot=provider["sha256"], snapshot_at=provider["acquired_at"],
                range=[min(inside | outside), max(inside | outside)], inside=len(inside), outside=len(outside),
                outside_sample=sorted(outside)[-2:], comparisons=comparisons,
                status="QUARANTINE_RANGE" if outside else "TRANSPORT_BINDING_UNVERIFIED",
                limit="两份月评登记相符，未见独立原始请求凭据。库值一致只能证明数值相符，不能证明响应属于该请求。"
                      "保留整包隔离，核原始请求标识、响应及同时保存的参数后再评估。")


def benchmark_values(data):
    days = data["ShowData"]
    require(days and days == sorted(set(days)) and len(days) == len(data["JiZhunName"]), "BENCHMARK_DATES")
    levels = {iso(day): 1 + D(str(v)) / 100 for day, v in zip(days, data["JiZhunName"], strict=True)}
    require(all(v.is_finite() and v > 0 for v in levels.values()), "BENCHMARK_LEVEL")
    return levels


def tracking(days, nav, published, changes, index):
    require(days == sorted(set(days)) and days[-1] == MONTH and set(days) <= nav.keys() and set(days) == index.keys()
            and min(index.values()) > 0, "SERIES")
    # 用五项观测当时的十进制精度逐日检查，禁止用插值补空白。
    with localcontext() as ctx:
        ctx.prec = 28
        observed = {b: nav[b][0] / nav[a][0] - published[b] / published[a]
                    for a, b in pairwise(days) if a in published and b in published}
        require(changes and [r[0] for r in changes] == sorted({r[0] for r in changes}), "OBSERVATION_DATES")
        matches = sum(observed.get(day) == D(v) for day, v in changes)
    # 沿用 fund_rating_monthly_r5 的合同及舍入边界，只测可重建性，不补写官网数据。
    with localcontext() as ctx:
        ctx.prec = 70
        lo = hi = D(1)
        epsilon = D("0.00005")
        lower, upper = [], []
        for i, day in enumerate(days):
            if i:
                prev = days[i - 1]
                gap = (date.fromisoformat(day) - date.fromisoformat(prev)).days
                cash = D(".05") * D(".0035") * gap / 365
                lo *= 1 + D(".95") * ((index[day] - epsilon) / (index[prev] + epsilon) - 1) + cash
                hi *= 1 + D(".95") * ((index[day] + epsilon) / (index[prev] - epsilon) - 1) + cash
            if day in published:
                lower.append((published[day] - epsilon) / hi)
                upper.append((published[day] + epsilon) / lo)
        require(len(lower) > 1, "NO_OVERLAP")
        compatible = max(lower) <= min(upper)
    missing = [day for day in days if day not in published]
    return dict(observation_range=[changes[0][0], changes[-1][0]], observations=len(changes), matched=matches,
                calendar_days=len(days), official_overlap=len(lower), missing=len(missing),
                gap_range=[missing[0], missing[-1]] if missing else [], overlap_precision_compatible=compatible,
                status="CONFLICT" if not compatible or matches != len(changes) else
                "OFFICIAL_GAP" if missing else "OBSERVATIONS_COMPARED")


def shared(repo, url, kind):
    source, request = _identities(url, kind, None, None)
    direct = _receipt_path("original-downloads", request)
    index = _receipt_path("original-download-sources", source)
    known = _load(index) if index.exists() else None
    if known and known["multiple_contents"]:
        return None, dict(status="MULTIPLE_VERSIONS")
    if not direct.exists() and not known:
        return None, dict(status="NO_EXACT_RECEIPT")
    key = request if direct.exists() else known["request_hash"]
    require(re.fullmatch("[a-f0-9]{64}", key), "RECEIPT_KEY")
    ref = _load(_receipt_path("original-downloads", key))
    sha = ref["sha256"]
    require(key == ref["request_hash"] and re.fullmatch("[a-f0-9]{64}", sha)
            and ref["file"] == f"raw/{sha}.{kind}" and (not known or known["sha256"] == sha), "RECEIPT")
    raw, _ = _fetch(SHARED / ref["file"], sha, repo)
    require(len(raw) == ref["byte_count"], "LENGTH")
    return raw, dict(status="CANDIDATE_ONLY", sha256=sha, request_hash=key, received_at=ref["received_at"])


def chip_links(repo, observations, benchmarks):
    results = []
    for key, item in observations.items():
        for src in item["sources"]:
            url = src["url"]
            kind = "pdf" if url.endswith(".pdf") else "html"
            raw, detail = shared(repo, url, kind)
            if url == BENCHMARK:
                detail = dict(status="TWO_DATED_VERSIONS", versions=list(benchmarks))
            if key == "fee" and kind == "pdf" and raw:
                require(raw.startswith(b"%PDF-"), "PDF")
                pdf = document_reader(raw)
                require(0 < len(pdf.pages) <= 12, "PDF_PAGES")
                body = normalized_text("".join(p.extract_text() or "" for p in pdf.pages))
                require(all(k in body for k in ("下属基金代码008888", "芯片ETF联接C", "送出日期:2026年5月29日",
                                                 "申购C类基金份额的,申购费用为0", "N>=7天0.00%",
                                                 "基金运作综合费率(年化)0.90%")), "CHIP_FEE")
                detail["terms"] = "5月29日C类概要，申购及持有365天赎回为零，年化综合费率0.90%。"
            linked = parse_qs(urlsplit(url).query).get("fundcode", [])
            if key == "return" and linked and linked[0] not in {p["code"] for p in item["values"]["one_year"]["peers"]}:
                detail["scope_warning"] = "网址代码不在比较组，先核链接关联，不能替代联接C类。"
            results.append(dict(field=key, url=url, published=src["publishedOn"], embedded_hash=src.get("sha256"),
                                **detail))
    return results


def chip(repo, facts):
    inputs = review("008888")
    perf = inputs["performance"]
    require(perf["as_of_date"] == MONTH and perf["fund_code"] == "008888" and perf["share_class"] == "C", "PROFILE")
    refs = {}

    def load(sha, name):
        ref = perf["sources"][sha]
        require(ref["sha256"] == sha and ref["archive_kind"] == "ORIGINAL", "SOURCE")
        refs[name] = dict(sha256=sha, acquired_at=ref["acquired_at"])
        return pipeline(repo, ref), ref

    def provider(sha, name):
        raw, ref = load(sha, name)
        return table(json.loads(raw), ref, name), ref["params"]

    own = perf["funds"]["008888"]
    nav_ref, = own["nav_refs"]
    div_ref, = own["dividend_refs"]
    rows, params = provider(nav_ref, "fund_nav")
    require(params == dict(ts_code="008888.OF", start_date="20231130", end_date="20261130"), "NAV_REQUEST")
    nav, extra = split_nav(rows, params)
    dividends, params = provider(div_ref, "fund_div")
    require(not extra and not dividends and params == {"ts_code": "008888.OF"}
            and all(v[0] == v[1] == v[2] for v in nav.values()), "DISTRIBUTION_REVIEW")
    cal, params = provider(perf["calendar_ref"], "trade_cal")
    require(params["exchange"] == "SSE" and all(r["exchange"] == "SSE" and r["is_open"] == 1 for r in cal), "CAL")
    days = sorted(iso(r["cal_date"]) for r in cal)
    prices, params = provider(perf["index_ref"], "index_daily")
    index = {iso(x["trade_date"]): D(str(x["close"])) for x in prices}
    require(days[0] == FIRST and len(index) == len(prices) and params["ts_code"] == "980017.SZ"
            and all(r["ts_code"] == "980017.SZ" for r in prices), "INDEX_ROWS")
    report = json.loads(load(own["contract_report_ref"], "contract_report")[0])["data"]
    body = normalized_text(BeautifulSoup(report["notice_content"], "html.parser").get_text())
    require("008888" in body and "国证半导体芯片指数收益率×95%+人民币活期存款税后利率×5%" in body, "CONTRACT")
    for role, terms in [("cash_rate_ref", ["活期存款0.350.35"]), ("cash_rate_directory_ref", ["现行利率水平", "2015"])]:
        text_body = normalized_text(BeautifulSoup(load(perf[role], role)[0].decode(), "html.parser").get_text())
        require(all(term in text_body for term in terms), "CASH_RATE")
    refs_for_url = sorted((r for r in inputs["sources"].values() if r.get("url") == BENCHMARK),
                          key=lambda r: datetime.fromisoformat(r["acquired_at"]))
    require(len(refs_for_url) == 2 and refs_for_url[-1]["sha256"] == perf["official_benchmark_ref"], "VERSION")
    versions, curves = {}, []
    for ref in refs_for_url:
        require(ref["archive_kind"] == "ORIGINAL", "CURVE_TYPE")
        curve = benchmark_values(json.loads(pipeline(repo, ref)))
        versions[ref["sha256"]] = dict(acquired_at=ref["acquired_at"], through=max(curve), rows=len(curve))
        curves.append(curve)
    earlier, latest = curves
    archived = facts["observation_archive"]
    doc = _archive(dict(sha256=archived, file=f"sources/pipeline/{archived}.json"))
    require(doc["code"] == "008888" and doc["as_of"] == MONTH, "OBSERVATIONS")
    item = doc["observations"]["execution"]
    changes = item["values"]["daily_changes"]
    require(item["as_of"] == changes[-1][0], "OBSERVED_END")
    require(sum(len(x["sources"]) for x in doc["observations"].values()) == 12, "LINK_COUNT")
    return dict(observation_archive=archived, inputs=refs, versions=versions,
                changed_or_removed=sum(latest.get(day) != value for day, value in earlier.items()),
                tracking=tracking(days, nav, latest, changes, index),
                links=chip_links(repo, doc["observations"], versions),
                limit="12处链接按原网址核登记，未登记不能证明其他目录无原件。候选不能回填旧链接的取件版本。"
                      "合同复算只查95%指数及5%活期按0.35%计息的舍入相容性。空分红回包不证明历年无分红，"
                      "税后口径及修订待核，不将重建区间作为官网实测。")


def hb_terms(contract, amendment):
    require("017437" in {r["stock"] for r in contract["security"]}
            and PRODUCT in normalized_text(contract["notice_title"])
            and "基金合同" in contract["notice_title"] and "增加T类" in amendment["notice_title"], "HB_SCOPE")
    body, change = [normalized_text(BeautifulSoup(x["notice_content"], "html.parser").get_text())
                    for x in (contract, amendment)]
    require(PRODUCT + "032204" in change and "自2026年11月30日起" in change
            and "上述基金现有的各类基金份额保持不变" in change, "HB_EVENT")
    section = body.split("二、基金费用计提方法、计提标准和支付方式", 1)[-1].split("三、不列入基金费用", 1)[0]
    require("二、基金费用计提方法、计提标准和支付方式" in body and "三、不列入基金费用" in body
            and all(s in section for s in (
        "本基金的管理费按前一日基金资产净值的1.20%年费率", "本基金的托管费按前一日基金资产净值的0.20%的年费率",
        "C类基金份额的销售服务费年费率为0.40%")) and "C类基金份额:指在投资者认购、申购时不收取认购费、申购费" in body,
        "HB_C_TERMS")
    return dict(management_pct="1.20", custody_pct="0.20", service_pct="0.40", subscription_pct="0",
                new_share="032204 T", existing_classes_unchanged=True)


def huabao(repo, facts):
    proof = _load(HB / "worker-evidence/017437/derived/official-notice-readback.json")
    events, sources = {}, {}
    require(proof["fund_code"] == "017437" and len(proof["reviewed_events"]) == 2, "HB_BATCH")
    for record in proof["reviewed_events"]:
        event = record["event"]
        sha = event["source_hash"]
        require(event["fund_code"] == "017437" and re.fullmatch("[a-f0-9]{64}", sha), "HB_CODE")
        raw, _ = _fetch(SHARED / "raw" / f"{sha}.json", sha, repo)
        doc = json.loads(raw)
        item = doc["data"]
        require(doc["success"] == 1 and item["art_code"] == event["article_id"]
                and iso(item["notice_date"][:10]) == MONTH, "HB_DATE")
        role = "amendment" if "增加T类" in item["notice_title"] else "contract"
        events[role] = item
        sources[role] = dict(sha256=sha, published=MONTH, article_id=item["art_code"])
    terms = hb_terms(**events)
    checksum = facts["input_archive"]
    old = _archive(dict(sha256=checksum, file=f"sources/pipeline/{checksum}.json"))
    require(old["fund_code"] == "017437" and old["share_class"] == "C" and old["as_of_date"] == MONTH, "HB_FEE")
    originals = {}
    summary, published = _notice(old, "summary_ref", originals, "产品资料概要")
    book, _ = _notice(old, "prospectus_ref", originals, "招募说明书")
    fees = fee_profile.__wrapped__(summary, code="017437", share_class="C", legal_name=old["legal_name"],
                                   supporting_text=book, published_on=published)["fees"]
    after = {}
    for article, marker in [("5736180", "基金运作综合费率(年化)持有期1.82%"), ("5735902", "大于等于30日0赎回费用")]:
        url = f"https://vip.stock.finance.sina.com.cn/fund/go.php/vAkFundInfo_JJGKXX/q/{article}.phtml"
        raw, receipt = shared(repo, url, "html")
        require(raw and _load(HB / "supplement-original-receipts" / (receipt["request_hash"] + ".json"))["sha256"]
                == receipt["sha256"], "HB_RECEIPT")
        text_body = normalized_text(BeautifulSoup(raw.decode("gb18030"), "html.parser").get_text())
        require(f"流水号{article}基金代码017437公告日期2026-12-02" in text_body and PRODUCT in text_body
                and marker in text_body and ("(C类份额)基金产品资料概要" if article == "5736180"
                                             else "本基金C类基金份额的赎回费率如下") in text_body, "HB_LATER")
        after[article] = dict(receipt, published="2026-12-02", status="AFTER_MONTH_ONLY")
    return dict(terms=terms, sources=sources, earlier=dict(originals=originals, published=published, fees=fees,
                cost_10000_cny_365d=annual_fee_score(fees)["cost_cny"]), later=after,
                limit="11月30日合同可确认三项固定费率及免申购费，新增T类不能套给C。旧概要的综合费用含其他成本，"
                      "12月2日赎回及1.82%年化综合费率仅供事后对照。未核完整变更链，不能把旧费用作为11月正式结论。")


def main():
    prior = _json(BASE / "rating-dependencies.json")
    require(prior["day"] == DAY, "DAY")
    funds = prior["funds"]
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout=1200"))
        conn.execute(text("SET LOCAL lock_timeout=250"))
        require(conn.execute(text("SHOW transaction_read_only")).scalar_one() == "on", "READ_ONLY")
        repo = MaterialRepository(conn)
        result = dict(day=DAY, month_end=MONTH, previous_digest=digest(prior), production_accepted=0,
                      funds={"002112": debang(conn, funds["002112"]["facts"]),
                             "008888": chip(repo, funds["008888"]["facts"]),
                             "017437": huabao(repo, funds["017437"]["facts"])})
        conn.rollback()
    path = BASE / "f01-rating.json"
    require(path == path.resolve(), "OUTPUT")
    raw = canonical(result).encode("utf-8")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    require(_json(path) == result, "REPORT_CHANGED")
    print(canonical(dict(outside=result["funds"]["002112"]["outside"],
                         tracking=result["funds"]["008888"]["tracking"], production_accepted=0)))


if __name__ == "__main__":
    main()
