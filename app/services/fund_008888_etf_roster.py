"""只读核对 008888 的场内对照组。登记快照不能反推整个区间的跟踪关系。"""

import json
import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.db.session import get_engine
from app.integrations.public_fund_reports import BODY_URL, announcement_params
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.repositories.fund_sync import TUSHARE_SOURCE_LICENSE_SCOPE as LICENSE
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import read
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_stage4_rating_access import _unique
from app.services.material_file_access import original_bytes
from app.services.tushare_market_reference_sync import _stable_hash

# 仅决定需要查哪几份资料。每只场内主体均须由原文、目标基金表和独立登记共同确认。
LINKS = {"159995.SZ": "008888", "159801.SZ": "012630", "159813.SZ": "012970"}
INDEX = "980017.SZ"
BENCHMARK = "国证半导体芯片指数收益率"
INVALID = (ValueError, LookupError, TypeError, AttributeError, FileNotFoundError)
PERIOD = re.compile(r"本报告期自(\d{4})年(\d{1,2})月(\d{1,2})日起至(?:(\d{4})年)?(\d{1,2})月(\d{1,2})日止")
LISTED = re.compile(r"上市日期(\d{4})[年-](\d{1,2})[月-](\d{1,2})日?")
FOUNDED = re.compile(r"基金合同生效日(\d{4})年(\d{1,2})月(\d{1,2})日")
BENCH = re.compile(r"业绩比较基准(?:本基金业绩比较基准为标的指数收益率，即)?"
                   + BENCHMARK + r"(?=。|本基金|风险收益特征)")


def _check(ok):
    if not ok:
        raise ValueError("ETF_ROSTER_EVIDENCE_MISMATCH")


def _time(value):
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    _check(isinstance(result, datetime) and result.utcoffset() is not None)
    return result.astimezone(ZONE)


def _catalog(start, end, as_of):
    """检查来源授权及国证指数登记版本，数据库连接全程只读。"""
    sql = """
        SELECT i.index_code,i.display_name,i.market,i.publisher,i.category,i.base_date,i.list_date,
               i.expiry_date,i.row_hash,i.updated_at,s.authorization_verified_at,s.authorized_api_names,
               s.retention_days,s.updated_at AS grant_updated_at
        FROM market_index_catalog i JOIN source_registry s ON i.source_id=s.source_id
        WHERE i.index_code=:symbol AND s.source_code=:provider AND s.enabled
              AND s.license_scope=:scope AND s.rate_limit_per_minute>0
    """
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        row, = conn.execute(text(sql), dict(symbol=INDEX, provider=TS, scope=LICENSE)).mappings()
    fields = ("index_code", "display_name", "market", "publisher", "category", "base_date", "list_date", "expiry_date")
    verified = _time(row["authorization_verified_at"])
    _check(_stable_hash({k: row[k] for k in fields}) == row["row_hash"]
           and row["market"] == "SZSE" and row["publisher"] == "深圳证券信息有限公司"
           and row["display_name"] in {"国证芯片", "国证半导体芯片指数"}
           and row["list_date"] <= start and (row["expiry_date"] is None or end < row["expiry_date"])
           and _time(row["updated_at"]) <= as_of and verified <= _time(row["grant_updated_at"]) <= as_of
           and row["retention_days"] > 0 and isinstance(row["authorized_api_names"], list)
           and {"index_basic", "fund_basic", "fund_share"} <= set(row["authorized_api_names"]))
    return dict(source=TS, index=INDEX, name=row["display_name"], publisher=row["publisher"],
                row_hash=row["row_hash"], verified_at=verified.isoformat(), retention_days=row["retention_days"])


def _review(as_of):
    # 只查本基金月评索引。更近月份已入档但缺项/损坏时，不能绕回旧名单。
    root = archive_root() / "pipeline/monthly-input-reviews"
    for path in sorted(root.glob("????-??/008888.json"), reverse=True):
        month = path.parent.name
        if not re.fullmatch(r"\d{4}-\d{2}", month) or month > as_of.strftime("%Y-%m"):
            continue
        _check(path.resolve() == path and 0 < path.stat().st_size <= 2_000_000)
        review = read(path)
        data = review["r5_inputs"]
        if _time(data["verified_at"]) > as_of:
            continue
        _check(review["fund_code"] == data["fund_code"] == "008888" and review["share_class"] == "C"
               and review["as_of_date"] == data["as_of_date"] and data["as_of_date"][:7] == month
               and date.fromisoformat(data["as_of_date"]) <= _time(data["verified_at"]).date()
               and data["version"] == "R5_SAME_INDEX_MONTHLY_ORIGINALS_V1")
        return data, dict(file=str(path), version=digest(review), verified_at=data["verified_at"])
    raise ValueError("ETF_ROSTER_NO_REVIEW")


def _notice(path, key, ref, as_of, *, snapshot=False):
    _check(re.fullmatch("[0-9a-f]{64}", key) and path.stem == key and path.resolve() == path)
    raw = original_bytes(path, expected_hash=key)
    _check(0 < len(raw) <= 2_000_000 and len(raw) == ref.get("bytes", len(raw)) and sha256(raw).hexdigest() == key)
    doc = json.loads(raw, object_pairs_hook=_unique)
    data = doc["data"]
    article = data["art_code"]
    published = date.fromisoformat(data["notice_date"][:10])
    acquired = _time(ref["acquired_at"])
    _check(doc["success"] == 1 and re.fullmatch(r"AN\d+", article)
           and ref["published_on"] == published.isoformat() and published <= acquired.date()
           and published < as_of.date() and acquired <= as_of and ref["sha256"] == key
           and ref.get("title", data["notice_title"]) == data["notice_title"])
    if snapshot:
        _check(ref["sourceArticleId"] == article and ref["sourceUrl"] == data["attach_url"])
    elif ref["url"] == BODY_URL:
        _check(ref["http_status"] == 200 and ref["params"] == announcement_params(article))
    else:
        _check(ref["url"] == "https://np-cnotice-stock.eastmoney.com/api/content/ann?"
               + "client_source=web&show_all=1&art_code=" + article)
    source = dict(file=str(path), article=article, sha256=key, bytes=len(raw), published_on=published.isoformat(),
                  received_at=acquired.isoformat(), title=data["notice_title"])
    return data, source


def _report(data, source, symbol, *, link=None, listing=True):
    """仅在目标基金产品说明里核基准，排除联接份额的 95% 混合基准和同名主题。"""
    code = symbol[:6]
    title = data["notice_title"]
    plain = re.sub(r"\s+", "", data["notice_content"])
    period, = PERIOD.findall(plain[:3000])
    y, m, d, yy, mm, dd = period
    first, last = date(int(y), int(m), int(d)), date(int(yy or y), int(mm), int(dd))
    _check(plain.startswith(title) and first <= last <= date.fromisoformat(source["published_on"])
           and f"{last.year}年{last.month}月{last.day}日" in plain[:len(title) + 16])
    entry, = [s for s in data["security"] if s["stock"] == (link or code)]
    if link:
        _check(entry["short_name"].endswith("联接C") and link in plain[:5000] and "联接" in title)
        _, section = plain.split("目标基金基本情况")
        section = section.split("主要财务指标和基金净值表现")[0]
        _check("目标基金产品说明" in section)
    else:
        _check("联接" not in title and entry["market_uni"] == "0" and "ETF" in entry["short_name"])
        section = plain[plain.index("基金主代码"):]
        _check(re.search(r"报告期末基金份额(?:总额)?[\d,]+(?:\.\d+)?份", section[:500]))
    section = section[:3500]
    _check(re.findall(r"基金主代码(\d+)", section) == [code] and "基金运作方式交易型开放式" in section
           and "紧密跟踪标的指数" in section and BENCH.search(section)
           and not re.search(r"(?:变更|更换)(?:了|为)?(?:标的指数|业绩比较基准)", section))
    manager = re.search(r"基金管理人(?:名称)?([^，。]{2,24}?基金管理有限公司)", section).group(1)
    name = manager.removesuffix("基金管理有限公司") + "国证半导体芯片交易型开放式指数证券投资基金"
    _check((f"基金名称{name}基金主代码" in section) if link else title.startswith(name + str(last.year) + "年"))
    founded = date(*map(int, FOUNDED.search(section).groups()))
    result = dict(source, start=first.isoformat(), end=last.isoformat(), manager=manager,
                  fund=name, founded_on=founded.isoformat())
    if listing:
        # 个别原件双栏转写时，「交易所」的末两字会落到值的后面。
        _check(re.search(r"基金份额上市的证券交(?:易所深圳证券交易所|深圳证券交易所易所)上市日期", section))
        listed = date(*map(int, LISTED.search(section).groups()))
        _check(founded <= listed <= first)
        result["listed_on"] = listed.isoformat()
    return result


def _archived(data, symbol, as_of, link=None):
    if link:
        key = data["performance"]["funds"][link]["contract_report_ref"]
        _check(data["performance"]["sources"][key] == data["sources"][key])
    else:
        key = data["book_refs"][symbol[:6]]
    ref = data["sources"][key]
    _check(ref["archive_kind"] == ref["kind"] == "ORIGINAL" and ref["format"] == "json"
           and ref["file"] in {f"sources/pipeline/{key}.json", f"sources/pipeline/{key}.txt"}
           and _time(ref["acquired_at"]) <= _time(ref["imported_at"]) <= as_of)
    doc, source = _notice(archive_root() / ref["file"], key, ref, as_of)
    return _report(doc, source, symbol, link=link)


def _target(symbol, as_of):
    """本机另有目标 ETF 本身的定期报告，须与联接报告相互印证。"""
    code = symbol[:6]
    root = Path(get_settings().fund_material_directory).resolve()
    path = root / f"{code}.json"
    _check(path.resolve() == path)
    saved = read(path)
    _check(saved["fundCode"] == code and _time(saved["collectedAt"]) <= as_of)
    rows = saved["reports"]
    row, = [r for r in rows if r["endDate"] == max(i["endDate"] for i in rows)]
    key = row["id"]
    ref = dict(row, sha256=key, acquired_at=saved["collectedAt"], published_on=row["publishedDate"])
    doc, source = _notice(root / "prediction-lookthrough" / "sources" / f"{key}.json", key, ref, as_of, snapshot=True)
    report = _report(doc, source, symbol, listing=False)
    _check(report["end"] == row["endDate"])
    return report


def _registered(row, symbol, catalog, as_of):
    # 复用共用只读校验。不能拿同一份目录回执给另一只基金或另一版登记背书。
    from app.services import fund_008888_rolling_source as source

    proof = source.receipt(row["receipt"])
    request = source.query("fund_basic", symbol, [])
    grant = dict(valid_from=catalog["verified_at"], retention=catalog["retention_days"], apis=["fund_basic"])
    original = source.original(proof, request, dict(days=[], grant=grant), as_of)
    _check(all(row[k] == v for k, v in original.items())
           and all(row[k] == proof[k] for k in ("sha256", "received_at"))
           and _time(row["received_at"]) <= _time(row["checked_at"]) <= as_of)


def _basic(row, symbol, context, catalog, end, as_of):
    _registered(row, symbol, catalog, as_of)
    received = _time(row["received_at"])
    _check(_time(catalog["verified_at"]) <= received <= as_of
           and end <= received.date() and as_of - received < timedelta(days=catalog["retention_days"])
           and re.fullmatch("[0-9a-f]{64}", row["sha256"]))
    _check(row["ts_code"] == symbol and row["market"] == "E" and row["status"] == "L"
           and row["delist_date"] in (None, "")
           and date.fromisoformat(row["list_date"]).isoformat() == context["listed_on"]
           and row["benchmark"] in {BENCHMARK, BENCHMARK + "×100%"} and row["invest_type"] == "被动指数型"
           and row["type"] == "股票型"
           and row["name"] == context["fund"].replace("交易型开放式指数证券投资基金", "ETF"))
    _check(row["management"] == context["manager"]
           and date.fromisoformat(row["found_date"]).isoformat() == context["founded_on"])
    return dict(source=TS, api="fund_basic", symbol=symbol, receipt=row["receipt"],
                sha256=row["sha256"], benchmark=row["benchmark"],
                received_at=received.isoformat(), name=row["name"], listed_on=context["listed_on"])


def roster(start: date, end: date, as_of: datetime, basics=None) -> dict:
    """basics 仅接受调用方已验原件的逐只 fund_basic 记录。缺资料时仍可读历史候选。"""
    at = _time(as_of)
    _check(type(start) is date and type(end) is date and start <= end <= at.date())
    result = dict(index=INDEX, start=start.isoformat(), end=end.isoformat(), as_of=at.isoformat(),
                  eligible=[], current_matches=[], candidates=list(LINKS), sources={}, details={}, gaps=[],
                  complete_universe=False)
    sources, gaps = result["sources"], result["gaps"]
    try:
        sources["index"] = _catalog(start, end, at)
    except (*INVALID, SQLAlchemyError):
        gaps.append("国证芯片指数登记、来源授权或有效期未核过。")
    try:
        data, sources["review"] = _review(at)
    except INVALID:
        gaps.append("缺少截至核验时点可读的本基金同指数月评原件索引。")
        return result
    previous = date(end.year, (end.month - 1) // 3 * 3 + 1, 1) - timedelta(days=1)
    for symbol, link in LINKS.items():
        evidence = sources[symbol] = {}
        try:
            book = evidence["listed_fund"] = _archived(data, symbol, at)
            peer = evidence["target_in_link"] = _archived(data, symbol, at, link)
            _check(all(book[key] == peer[key] for key in ("listed_on", "founded_on", "fund", "manager"))
                   and book["listed_on"] <= start.isoformat() and book["end"] <= peer["end"])
            if link == "008888":
                target = evidence["target"] = _target(symbol, at)
                _check(all(target[key] == peer[key] for key in ("fund", "manager", "founded_on", "start", "end")))
            result["details"][symbol] = dict(fund=book["fund"], manager=book["manager"], exchange="深圳证券交易所",
                                             listed_on=book["listed_on"], founded_on=book["founded_on"],
                                             report_unit="份", link=link,
                                             benchmark=BENCHMARK, latest_report_end=peer["end"])
        except INVALID:
            gaps.append(f"{symbol} 场内报告或联接报告原件、版本、上市主体及基准未核齐。")
            continue
        if date.fromisoformat(peer["end"]) < previous:
            gaps.append(f"{symbol} 已跨季，尚缺新报告对跟踪关系的复核。")
            continue
        try:
            _check(isinstance(basics, dict) and symbol in basics and "index" in sources)
            evidence["fund_basic"] = _basic(basics[symbol], symbol, peer, sources["index"], end, at)
        except INVALID:
            gaps.append(f"{symbol} 缺当期已授权且与报告一致的场内登记。")
            continue
        result["current_matches"].append(symbol)
        # 报告只证明所载期间，后续观察到的同基准登记不能填补两个时点之间的变更记录。
        if any(r["start"] <= start.isoformat() <= end.isoformat() <= r["end"] for r in (book, peer)):
            result["eligible"].append(symbol)
        else:
            gaps.append(f"{symbol} 报告仅核至 {peer['end']}，当前同基准，仍缺观察区间的持续跟踪证明。")
    return result
