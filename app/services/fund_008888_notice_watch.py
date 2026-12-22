"""只读核对披露前十的后续公告目录。仅返回查原件的线索，不提供经营事实或预测输入。"""

import re
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode

from app.integrations.fund_pilot_events import NOTICE
from app.services import fund_008888_company_evidence as company
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_valuation_watch import verified_book
from app.services.fund_exposure_common import PROJECT, read
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

CODE = "008888"
_time = company._time
_check = company._require
INVALID = (*company.INVALID, OverflowError)
EVENTS = {
    "ORDER": r"订单|中标|签约|签订.{0,12}(?:采购|销售|供货|购销|经营|重大)合同|供货合同|购销合同",
    "DELIVERY": r"交付|交货|供货进度|发货|送样",
    "ACCEPTANCE": r"验收",
    "COLLECTION": r"回款|收到.{0,8}(?:货款|预付款|合同款)|应收账款收回|货款到账",
}


def _categories(title):
    kinds = {key for key, pattern in EVENTS.items() if re.search(pattern, title)}
    if re.search("更正|修订|补充|变更|撤销|终止|取消|纠正|勘误", title):
        if re.search("季[度报]|半年|年度报告|年报|中期报告|财务报告|财务报表", title):
            kinds.add("REPORT_REVISION")
        if kinds.intersection(EVENTS) or re.search("销售合同|合同履行", title):
            kinds.add("ORDER_REVISION")
    return sorted(kinds)


def _read(path):
    _check(path.resolve() == path and 0 < path.stat().st_size <= 2_000_000, "NOTICE_PATH")
    return read(path)


def _batch(folder, ctx):
    state = _read(folder / "run.json")
    binding = company.identity(state)
    selection = state["scope_selection"]
    cutoff = company.scheduled_information_cutoff(binding["window"], CODE)
    _check(binding["scope"] == [CODE] and binding["owner_hash"] == ctx["owner_hash"] and binding["job_id"]
           and selection["policy"] == "SINGLE_HOLDING" and selection["fund_code"] == CODE
           and folder.name == f"daily-prediction-{cutoff:%Y%m%d}-fund-{CODE}"
           and str(cutoff.date()) == binding["day"], "NOTICE_BATCH")
    return binding, cutoff


def _discovery(path, binding, book, cutoff, at):
    packet = _read(path)
    detail = packet["details"]
    profile = detail["portfolio"]
    observed = _time(packet["observed_at"])
    _check(packet["identity"] == binding and packet["fund_code"] == CODE and _time(packet["cutoff"]) == cutoff
           and cutoff <= observed <= at and packet["evidence_eligible"] is False and detail["sample_only"] is True
           and detail["evidence_eligible"] is False and profile["basis"] == "DISCLOSED_ONLY", "NOTICE_DISCOVERY")
    for code, ref in book["reports"].items():
        report = profile["reports"][code]
        _check(report["endDate"] == book["as_of"] and report["id"] == ref["version"]
               and report["publishedDate"] == ref["published_on"] < str(cutoff.date()), "NOTICE_REPORT")
    members = profile["watch"]
    stocks = {s["code"]: s for s in book["top10"]}
    _check(len(members) == len(stocks) == 10 and {m["security"] for m in members} == set(stocks), "NOTICE_BOOK")
    for m in members:
        stock = stocks[m["security"]]
        _check(m["symbol"] == stock["code"][:6] and m["name"] == stock["name"]
               and Decimal(str(m["combined_pct"])) == Decimal(stock["combined_pct"]), "NOTICE_STOCK")
    return detail["samples"], [m["symbol"] for m in members], observed


def _sample(root, key, sample, symbols, cutoff, observed):
    # 与 fund_pilot_collection._cached 使用同一查询、截点和解析版本，不能只信复制过的标题。
    group = key == "notices"
    codes = symbols if group else [key.removeprefix("notices_")]
    url = NOTICE + urlencode(dict(stock_list=",".join(codes), page_size=100 if group else 10,
                                  page_index=1, ann_type="A"))
    received = _time(sample["observed_at"])
    _check(set(codes) <= set(symbols) and sample["url"] == url and sample["group"] == "companies"
           and sample["status"] == "SAMPLE" and cutoff <= received <= observed
           and re.fullmatch("[a-f0-9]{64}", sample["response_sha256"]), "NOTICE_QUERY")
    cache = root / "daily-directory-samples" / str(cutoff.date())
    if cutoff.date() >= FUND_SCHEDULE_START:
        cache /= cutoff.strftime("%H%M")
    version = digest([url, [cutoff.isoformat(), ""], "pilot-v3"])[:32]
    saved = _read(cache / (version + ".json"))
    _check(saved["status"] == "SAMPLE"
           and all(saved[k] == sample[k] for k in ("url", "observed_at", "response_sha256")), "NOTICE_VERSION")
    original = {(r["symbol"], r["article_id"]): r for r in saved["rows"]}
    rows = sample["rows"]
    _check(rows and len(original) == len(saved["rows"]) == len(rows) + sample["excluded_late"]
           and len(rows) == len({(r["symbol"], r["article_id"]) for r in rows}), "NOTICE_COUNT")
    result = []
    for row in rows:
        symbol, key = row["symbol"], row["article_id"]
        _check(symbol in codes and re.fullmatch("AN[0-9]{12,24}", key)
               and row["url"] == f"https://data.eastmoney.com/notices/detail/{symbol}/{key}.html"
               and original[symbol, key] == {k: v for k, v in row.items() if k != "timing"}, "NOTICE_ROW")
        if row["timing"] == "CANDIDATE" and row.get("published_at"):
            public = _time(row["published_at"])
            _check(public <= cutoff, "NOTICE_TIME")
            _check(isinstance(row["title_hint"], str) and 0 < len(row["title_hint"]) <= 140, "NOTICE_TITLE")
            result.append((key, symbol, public, row["title_hint"]))
    return received, result


def _cninfo(doc, stock, cutoff, at):
    from app.services.fund_008888_operations_watch import _catalog_events

    ref = doc["receipt"]
    _check(ref["source"] == "CNINFO_PUBLIC_DISCLOSURE" and ref["training_eligible"] is False
           and ref["checked_period"] == cutoff.isoformat() + "-company-check", "NOTICE_CATALOG")
    # 原目录逐条对照巨潮原始响应中的公司代码、名称、编号、日期、链接、标题与总数。
    proof, listed = _catalog_events(doc, stock, at, cutoff)
    rows = []
    for key, row in listed.items():
        day = _time(row["listed_at"])
        _check(re.fullmatch("[0-9]{6,24}", key) and row["url"] == f"{company.CNINFO}finalpage/{day.date()}/{key}.PDF"
               and isinstance(row["title"], str) and row["title"],
               "NOTICE_ID")
        if day.date() < cutoff.date():
            rows.append((key, stock["code"][:6], day, row["title"]))
    return _time(proof["received_at"]), rows, proof["complete"]


def _supplement(path, binding, cutoff, at, stocks):
    """有后续签收索引时，复核同编号的独立原件回执。没有索引不影响两个常规目录。"""
    packet = _read(path)
    checked = _time(packet["checked_at"])
    _check(packet["identity"] == binding and _time(packet["cutoff"]) == cutoff <= checked <= at, "NOTICE_PACKET")
    entries = {}
    for name in ("events-new", "events-prior"):
        source = path.parents[1] / "observations" / (name + ".json")
        if source.is_file():
            for key, value in _read(source).items():
                _check(key not in entries or entries[key] == value, "NOTICE_CONFLICT")
                entries[key] = value
    rows = []
    for item in packet["items"]:
        key = item["key"]
        if key not in entries or not _categories(entries[key]["title"]):
            continue
        row, record = entries[key], item["record"]
        symbol, day = row["code"], _time(row["listed_at"])
        url = f"{company.CNINFO}finalpage/{day.date()}/{key}.PDF"
        ref = row["receipt"]
        _check(re.fullmatch("[0-9]{6,24}", key) and key == row["id"] and symbol in stocks
               and stocks[symbol]["name"] in record["relation"] and day.date() < cutoff.date()
               and item["listed_date"] == str(day.date()) and row["url"] == item["url"] == record["source_url"] == url
               and day <= _time(ref["received_at"]) == _time(item["received_at"]) <= checked
               and ref["request_hash"] in {company._identities(url, "pdf", None, v)[1] for v in (None, key)},
               "NOTICE_BINDING")
        raw, proof = company.read_original_receipt(ref["request_hash"], "pdf", 20_000_000)
        _check(sha256(raw).hexdigest() == proof["sha256"] == ref["sha256"] == item["raw_sha256"]
               == record["content_hash"] and proof["received_at"] == ref["received_at"], "NOTICE_RECEIPT")
        if set(_categories(row["title"])).issubset(_categories(record["title"])):
            rows.append((key, symbol, day, row["title"]))
    return checked, rows


def scan(ctx, at, *, root=PROJECT / ".local-runs", fresh_batch=None):
    """按同一账户、同版披露和本轮截点读后续线索。样本没有命中也不证明没有公告。"""
    result = dict(status="UNAVAILABLE", latest_checked_at=None, candidates=[], gaps=[], evidence_eligible=False)
    gaps = result["gaps"]
    try:
        _check(at.tzinfo is not None and ctx["fund_code"] == CODE and re.fullmatch("[a-f0-9]{64}", ctx["owner_hash"]),
               "NOTICE_CONTEXT")
        at, root = at.astimezone(ZONE), Path(root).resolve()
        book, index = verified_book(ctx, at)
        baseline = _time(index["storage"]["checked_at"])
        stocks = {s["code"][:6]: s for s in book["top10"]}
    except INVALID:
        gaps.append("持仓版本或公司财报索引待核。")
        return result
    found, blocked, observations = {}, set(), []

    def add(received, rows):
        observations.append(received)
        for key, symbol, public, title in rows:
            if public <= baseline:
                continue
            code = stocks[symbol]["code"]
            day = str(public.date())
            version = digest([key, code, day, title])
            token = key, code
            if token in found and found[token][0] != version:
                blocked.add(token)
            found[token] = version, day, _categories(title)

    if fresh_batch:
        from app.services.fund_008888_sandbox_identity import bound
        from app.services.fund_exposure_common import now

        binding = company.identity(bound(fresh_batch))
        _check(binding["owner_hash"] == ctx["owner_hash"]
               and company.scheduled_information_cutoff(binding["window"], CODE) == at, "FRESH_BATCH")
        root = fresh_batch.parent
    for folder in ([fresh_batch] if fresh_batch else sorted(root.glob("daily-prediction-????????-fund-008888"))):
        day = at.strftime("%Y%m%d") if fresh_batch else folder.name.split("-")[2]
        if not re.fullmatch("[0-9]{8}", day) or not baseline.strftime("%Y%m%d") <= day <= at.strftime("%Y%m%d"):
            continue
        try:
            binding, cutoff = (binding, at) if fresh_batch else _batch(folder, ctx)
            if cutoff > at:
                continue
        except INVALID:
            gaps.append(day + " 基金、账户或批次绑定待核。")
            continue
        worker = folder / "worker-evidence" / CODE
        obs = worker / "observations"
        discovery = obs / "discovery.json"
        if discovery.is_file():
            try:
                # 新取得的目录只用于排查修订。逐条公开时间仍由 _sample 对照原截点。
                samples, symbols, observed = _discovery(discovery, binding, book, cutoff, now() if fresh_batch else at)
                for key, sample in samples.items():
                    if key == "notices" or key.startswith("notices_"):
                        try:
                            add(*_sample(root, key, sample, symbols, cutoff, observed))
                        except INVALID:
                            gaps.append(day + " 公司公告样本或同版查询回执不全。")
            except INVALID:
                gaps.append(day + " 目录的时间、持仓或版本待核。")
        # 巨潮历史原件由项目的只读路由读取。隔离根目录不能借用正式目录的回执。
        listing = obs / "company-disclosure-catalog.json"
        extra = worker / "derived/checked-events.json"
        if company.ROOT.parent.resolve() != root:
            if listing.is_file() or extra.is_file():
                gaps.append(day + " 公告原件与批次目录来源不一致。")
            continue
        if listing.is_file():
            try:
                catalog = _read(listing)
                _check(_time(catalog["cutoff"]) == cutoff, "NOTICE_DAY")
                for symbol, stock in stocks.items():
                    try:
                        received, rows, complete = _cninfo(catalog["companies"][symbol], stock, cutoff, at)
                        add(received, rows)
                        if not complete:
                            gaps.append(day + " 巨潮公告目录有未覆盖的分页。")
                    except INVALID:
                        gaps.append(day + " 巨潮公告目录或原件待核。")
            except INVALID:
                gaps.append(day + " 巨潮公告目录绑定待核。")
        if extra.is_file():
            try:
                add(*_supplement(extra, binding, cutoff, at, stocks))
            except INVALID:
                gaps.append(day + " 后续公告签收索引待核。")
    if blocked:
        gaps.append("同一公司公告编号存在版本差异，已隔离。")
    for key, code in sorted(found.keys() - blocked):
        version, day, kinds = found[key, code]
        result["candidates"].extend(dict(id=key, code=code, date=day, sha256=version, category=k) for k in kinds)
    if observations:
        result["latest_checked_at"] = max(observations).isoformat()
        result["status"] = "REVIEW_REQUIRED" if result["candidates"] or blocked else "NO_MATCH_IN_SAMPLE"
    if not observations or max(observations).date() < at.date():
        gaps.append("缺少检查日的有效公司公告目录。")
    gaps.append("目录只供查原件，未命中不能认定没有更正或经营变化。")
    result["gaps"] = list(dict.fromkeys(gaps))
    return result
