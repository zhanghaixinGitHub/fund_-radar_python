"""按本轮披露名单回读已有原件。目录、正文、事实和预测采用分别记账，不下载或改写资料。"""

import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from unicodedata import normalize

from app.integrations.fund_pilot_events import day as event_day
from app.integrations.fund_pilot_events import table_url
from app.services import fund_008888_company_evidence as company
from app.services import fund_008888_notice_watch as watch
from app.services import fund_008888_operations_watch as operations
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE, TARGET
from app.services.original_downloads import lookup_original

_time, _check = company._time, company._require
INVALID = company.INVALID


def reconcile(body, facts):
    """逐份额核验期初、申赎、拆分与期末份额，同时独立复算两类份额净值。"""
    _check(re.search(r"下属分级基金的交易代码\s+008887\s+008888", body), "CLASS_ORDER")

    def read_pair(label):
        pair, = re.findall(label + r"[ \t]+([-\d,.]+)[ \t]+([-\d,.]+)[ \t]*\r?$", body, re.M)
        return [None if x == "-" else Decimal(x.replace(",", "")) for x in pair]

    fields = ["报告期期初基金份额总额", "报告期期间基金总申购份额", "报告期期间基金总赎回份额",
              "报告期期间基金拆分变动份额", "报告期期末基金份额总额", "期末基金资产净值", "期末基金份额净值"]
    values = zip(*(read_pair(k) for k in fields), strict=True)
    result = {}
    for code, (opening, buy, sell, split, closing, assets, nav) in zip(("008887", CODE), values, strict=True):
        _check(min(opening, buy, sell) >= 0 and min(closing, assets, nav) > 0
               and opening + buy - sell + (split or 0) == closing
               and (assets / closing).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) == nav,
               "CLASS_MOVEMENT")
        if code == CODE:
            _check(Decimal(facts["units"]) == closing and Decimal(facts["net_assets_cny"]) == assets, "CLASS_C")
        result[code] = dict(opening=str(opening), subscriptions=str(buy), redemptions=str(sell),
                            net_subscriptions=str(buy - sell), split_change=None if split is None else str(split),
                            split_marker="-" if split is None else None, closing=str(closing), unit_nav=str(nav))
    return result


def _holder_table(body, movements):
    """中报期末与紧接的三季报期初必须相等。户数分级披露，合计没有跨份额去重。"""
    section = body.rsplit("8.1 期末基金份额持有人户数及持有人结构", 1)[1].split("8.2 期末基金管理人", 1)[0]
    _check("机构投资者" in section and "个人投资者" in section
           and section.index("机构投资者") < section.index("个人投资者") and "未予以合并剔重" in section,
           "HOLDER_SCOPE")
    cells = (r"([\d,]+)\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(\d+\.\d{2})%"
             r"\s+([\d,]+\.\d{2})\s+(\d+\.\d{2})%")
    pairs = re.findall(r"华夏国证半导\s*体芯片ETF联\s+" + cells + r"\s+接\s*([AC])", section)
    _check([r[-1] for r in pairs] == ["A", "C"], "HOLDER_CLASSES")
    results = {}
    for code, row in zip(("008887", CODE), pairs, strict=True):
        n, average, institution, pct, retail, share = [Decimal(x.replace(",", "")) for x in row[:-1]]
        units = Decimal(movements[code]["opening"])
        _check(n > 0 and units > 0 and min(institution, retail) >= 0 and institution + retail == units
               and all(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == printed for value, printed in
                       ((units / n, average), (100 * institution / units, pct), (100 * retail / units, share))),
               "HOLDER_CROSSCHECK")
        results[code] = dict(holders=int(n), institutional_units=str(institution), institutional_pct=str(pct),
                             retail_units=str(retail), retail_pct=str(share))
    return results


def holders(rows, movements, as_of, cutoff):
    """已冻结的中报仅说明当时的分级持有人结构，不作为当前持有人、分红或评分授权。"""
    from app.services import fund_008888_history as history

    _check(as_of == company.Q3, "HOLDER_PERIOD")
    matches = [r for r in rows if re.search(r"中期报告|半年报|年度报告|持有人结构", r["title_hint"])]
    latest = [r for r in matches if r["category"] == "3"][0]
    _check(not any(r != latest and r["published_date"] >= latest["published_date"]
                   and (r["category"] == "3" or re.search("更正|修订|补充|勘误|持有人结构", r["title_hint"]))
                   for r in matches), "HOLDER_CHANGE")
    inputs = history._inputs(cutoff)["r5_inputs"]
    key = inputs["book_refs"][CODE]
    archive = history._archive(inputs, [key], cutoff)
    ref, obj = archive.original(key), archive.json(key)
    data = obj["data"]
    article = latest["article_id"]
    url = "https://np-cnotice-stock.eastmoney.com/api/content/ann?client_source=web&show_all=1&art_code=" + article
    _check(obj["success"] == 1 and ref["url"] == url and data["art_code"] == article
           and ref["published_on"] == latest["published_date"] == data["notice_date"][:10] < str(cutoff.date())
           and _time(ref["imported_at"]) <= cutoff and ref["title"] == data["notice_title"] == latest["title_hint"]
           and any(s["stock"] == CODE and s["short_name"].endswith("联接C") for s in data["security"]),
           "HOLDER_VERSION")
    body = archive.body(key)
    _check("2026年中期报告2026年6月30日" in company._text(body)[:100], "HOLDER_HEADER")
    return dict(as_of="2026-06-30", article_id=article, published_date=ref["published_on"],
                sha256=key, url=url, received_at=ref["acquired_at"], source=ref["file"],
                by_class=_holder_table(body, movements), current_holders_confirmed=False)


def _execution(plain):
    text = _title(plain)
    (amount, redeem, remain), = re.findall(
        r"投资者通过直销机构或华夏财富办理本基金A类、C类基金份额的申购及赎回业务时,"
        r"各类基金份额每次最低申购金额均为([\d.]+)元\(含申购费\),每次赎回申请均不得低于([\d.]+)份基金份额。"
        r"基金份额持有人赎回时或赎回后在直销机构或华夏财富保留的A类或C类基金份额余额不足([\d.]+)份的,"
        r"在赎回时需一次全部赎回。", text)
    _check(min(Decimal(x) for x in (amount, redeem, remain)) > 0
           and "投资者通过其他代销机构办理本基金A类、C类基金份额的申购及赎回业务时,每次最低申购金额、"
               "每次最低赎回份额、赎回时或赎回后在该代销机构(网点)保留的最低基金份额余额,"
               "以各代销机构的规定为准。" in text,
           "CHANNEL_LIMITS")
    days, = re.findall(r"投资者赎回申请生效后,基金管理人将在T\+(\d+)日\(包括该日\)内"
                       r"将赎回款项划往基金份额持有人账户。", text)
    _check(0 < int(days) <= 30 and "赎回款项顺延至下一个工作日划出。" in text
           and "在发生巨额赎回或基金合同载明的其他暂停赎回或延缓支付赎回款项的情形时,"
               "款项的支付办法参照基金合同有关条款处理。" in text, "TRANSFER_EXCEPTIONS")
    return dict(transfer_by_t_plus=int(days), transfer_is_arrival=False, exceptions_apply=True,
                direct_min_cny=amount, direct_min_redeem_units=redeem, direct_min_remaining_units=remain,
                direct_channels=["直销机构", "华夏财富"], other_channels_set_limits=True)


def terms(notices, rows, cutoff):
    """人员资料截止日独立于公告日。仅认最新 C 类正文，不以旧版本或 T 类费率填补。"""
    candidates = [r for r in rows if r["category"] == "1" and "招募说明书" in r["title_hint"]]
    doc = candidates[0]
    src, body, relation = notices[doc["article_id"]]
    _check(relation == "SECURITY_LIST" and src["published_date"] == doc["published_date"] < str(cutoff.date())
           and not any(re.search("费率|基金经理|更正|勘误|补充|招募说明书", r["title_hint"])
                       for r in rows if r != doc and r["published_date"] >= doc["published_date"]), "TERMS_CHANGE")
    plain = company._text(body)
    _check("华夏国证半导体芯片" in plain[:100] and "投资者在申购C类基金份额时不收取申购费。" in plain,
           "C_SUBSCRIPTION")
    fee, = set(re.findall(r"C类基金份额的销售服务费按前一日C类基金资产净值的([\d.]+)%年费率计提", plain))
    (early, normal), = re.findall(r"A类、C类基金份额赎回费率如下：持有期限赎回费率持有期限<7天([\d.]+)%"
                                  r"持有期限≥7天([\d.]+)%", plain)
    name, = re.findall(r"、本基金基金经理([\u4e00-\u9fa5]{2,5}?)(?:先生|女士)，", plain)
    day, = re.findall(r"主要人员情况截止日为(\d{4}年\d{1,2}月\d{1,2})日", plain)
    day = date(*map(int, re.split("年|月", day)))
    _check(str(day) <= doc["published_date"] and all(0 <= Decimal(x) <= 100 for x in (fee, early, normal)),
           "TERMS_DATE")
    return dict(article_id=src["article_id"], published_date=src["published_date"], personnel_as_of=str(day),
                manager=name, subscription_pct="0", service_annual_pct=fee, redemption_lt7_pct=early,
                redemption_ge7_pct=normal, **_execution(plain)), src


def _title(text):
    return re.sub(r"\s+", "", normalize("NFKC", text))


def _query_index(root, doc, stocks, cutoff):
    """按公司和公告编号去重，时间和标题冲突时隔离；只留下可回查的目录编号。"""
    symbols = list(stocks)
    found, blocked = {}, set()
    queries = {}
    for key, sample in doc["details"]["samples"].items():
        if not (key == "notices" or key.startswith("notices_")) or sample["status"] != "SAMPLE":
            continue
        received, rows = watch._sample(root, key, sample, symbols, cutoff, _time(doc["observed_at"]))
        dates = {(r["symbol"], r["article_id"]): r["notice_date"] for r in sample["rows"]}
        queries[key] = dict(observed_at=received.isoformat(), sha256=sample["response_sha256"],
                            excluded_or_undated=len(sample["rows"]) + sample["excluded_late"] - len(rows))
        for article, symbol, public, title in rows:
            token = symbol, article
            entry = (dates[token], public.isoformat(), _title(title).removeprefix(stocks[symbol]["name"] + ":"))
            if token in found and found[token] != entry:
                blocked.add(token)
            found[token] = entry
    return {k: v for k, v in found.items() if k not in blocked}, sorted(k[1] for k in blocked), queries


def _leads(root, doc, stocks, cutoff, kind):
    sample = doc["details"]["samples"][kind]
    key = digest([sample["url"], [cutoff.isoformat(), ""], "pilot-v3"])[:32]
    cache = root / "daily-directory-samples" / str(cutoff.date()) / cutoff.strftime("%H%M")
    saved = watch._read(cache / (key + ".json"))
    _check(sample["status"] == "SAMPLE" and sample["group"] == "companies" and sample["excluded_late"] == 0
           and sample["url"] == table_url(kind, list(stocks), cutoff)
           and re.fullmatch("[a-f0-9]{64}", sample["response_sha256"])
           and cutoff <= _time(sample["observed_at"]) <= _time(doc["observed_at"])
           and all(sample[k] == saved[k] for k in ("url", "status", "observed_at", "response_sha256"))
           and saved["rows"] == [{k: v for k, v in r.items() if k != "timing"} for r in sample["rows"]],
           "TABLE_CACHE")
    grouped = {s: set() for s in stocks}
    for row in sample["rows"]:
        if kind == "calendar":
            _check(row["stage"] == "SCHEDULE_ONLY" and row["timing"] == "PLAN_TIME_PENDING", "PLAN_ONLY")
            grouped[row["symbol"]].add((None, digest(row)))
        elif row["timing"] == "CANDIDATE" and row.get("published_date"):
            day = date.fromisoformat(row["published_date"])
            # 目录可能在原公告之后更新。当前版本取较晚日期，不能按原公告日提前使用。
            dates = [row["notice_date"], *(event_day(row[k]) for k in ("UPDATE_DATE", "UPDATEDATE") if row.get(k))]
            _check(max(dates) == str(day) and day < cutoff.date(), "TABLE_DATE")
            token = ((row["RECEIVE_START_DATE"], row["RECEIVE_WAY_EXPLAIN"]) if kind == "survey" else digest(row))
            grouped[row["symbol"]].add((str(day), row["notice_date"], token))
    result = {s: dict(count=len(v), latest=max(v)[0] if v else None) for s, v in grouped.items()}
    if kind != "calendar":
        for symbol, events in grouped.items():
            result[symbol]["latest_notice"] = max((row[1] for row in events), default=None)
    return result


def _register(index, blocked, key, info):
    if key in blocked:
        return
    old = index.get(key)
    if old and any(v != old[k] for k, v in info.items() if k in old):
        blocked.add(key)
        del index[key]
    else:
        index[key] = {**(old or {}), **info}


def _previous(root, binding, book, stocks, cutoff, current, guard):
    """仅对同一账户、同一持仓版本的有效样本查变。落出首屏不能解释为撤回。"""
    for age in range(1, 31):
        day = cutoff.date() - timedelta(days=age)
        folder = root / f"daily-prediction-{day:%Y%m%d}-fund-{CODE}"
        path = folder / "worker-evidence" / CODE / "observations/discovery.json"
        if not path.is_file():
            continue
        guard()
        try:
            earlier, at = watch._batch(folder, binding)
            samples, symbols, observed = watch._discovery(path, earlier, book, at, cutoff)
            _check(set(symbols) == set(stocks) and at < cutoff, "PREVIOUS_ROSTER")
            doc = dict(observed_at=observed.isoformat(), details=dict(samples=samples))
            old, conflicts, queries = _query_index(root, doc, stocks, at)
            _check(not conflicts and old and current and queries, "PREVIOUS_SAMPLE")
            common = current.keys() & old.keys()
            changed = sorted(k[1] for k in common if current[k] != old[k])
            return dict(cutoff=at.isoformat(), version=digest(queries), unchanged=len(common) - len(changed),
                        changed=changed, added=sorted(k[1] for k in current.keys() - old.keys()),
                        outside_sample=sorted(k[1] for k in old.keys() - current.keys()))
        except INVALID:
            continue
    return None


def _financials(index, blocked, stocks, found, cutoff):
    """目录中的定期报告还可在本地财报库查原件，严格匹配代码、日期和完整题名。"""
    required = {(symbol, day, title) for (symbol, _), (day, _, title) in found.items()
                if re.search(r"季度报告|年度报告|中期报告", title)}
    if not required:
        return
    library = company.read(company.ISSUERS)
    _check(_time(library["storage"]["checked_at"]) <= cutoff, "FINANCIAL_LIBRARY")
    for symbol, stock in stocks.items():
        for report in library["sources"][stock["code"]]["financials"]:
            if (symbol, report["published"], _title(report["title"])) not in required:
                continue
            operations._catalog(stock, report, cutoff)
            ref = report["original"]
            _register(index, blocked, report["id"], dict(symbol=symbol, title=report["title"], url=report["url"],
                                                        day=report["published"], request=ref["request_hash"],
                                                        sha256=ref["sha256"], financial_report=True))


def _history(root, ctx, stocks, cutoff, guard):
    """最近一月仅查同账户早于本批的登记目录和原件索引，不读取当日批次及既有投资判断。"""
    index, blocked, trace, gaps = {}, set(), [], set()
    if root != company.ROOT.parent.resolve():
        return index, blocked, trace, ["HISTORY_ROOT"]
    for age in range(30, 0, -1):
        day = cutoff.date() - timedelta(days=age)
        folder = root / f"daily-prediction-{day:%Y%m%d}-fund-{CODE}"
        worker = folder / "worker-evidence" / CODE
        packet = worker / "derived/checked-events.json"
        catalogs = [worker / "observations" / name for name in
                    ("company-disclosure-catalog.json", f"cninfo-company-through{day.day}.json")]
        if not any(path.is_file() for path in (packet, *catalogs)):
            continue
        guard()
        try:
            _, earlier = watch._batch(folder, ctx)
            _check(earlier < cutoff, "EARLIER_BATCH")
        except INVALID:
            gaps.add(str(day) + "/batch")
            continue
        for path in catalogs:
            if not path.is_file():
                continue
            try:
                doc = watch._read(path)
                _check(_time(doc["cutoff"]) == earlier, "CATALOG_DAY")
            except INVALID:
                gaps.add(str(day) + "/catalog")
                continue
            trace.append(dict(day=str(day), file=path.name, version=digest(doc)))
            for symbol, stock in stocks.items():
                try:
                    data = doc["companies"][symbol]
                    ref = data["receipt"]
                    _check(ref["source"] == "CNINFO_PUBLIC_DISCLOSURE" and ref["training_eligible"] is False
                           and ref["checked_period"].startswith(earlier.isoformat() + "-"), "CATALOG_OWNER")
                    proof, listed = operations._catalog_events(data, stock, cutoff, earlier)
                    if not proof["complete"]:
                        gaps.add(f"{day}/{symbol}/page")
                    for key, row in listed.items():
                        _register(index, blocked, key, dict(symbol=symbol, title=row["title"], url=row["url"],
                                                          day=str(_time(row["listed_at"]).date())))
                except INVALID:
                    gaps.add(f"{day}/{symbol}/catalog")
        if not packet.is_file():
            continue
        try:
            result = operations._packet(packet, ctx, cutoff)
            if not result:
                continue
            _, refs, _, proof = result
            trace.append(dict(day=str(day), file=packet.name, version=proof["version"], refs=proof["refs"]))
        except INVALID:
            gaps.add(str(day) + "/packet")
            continue
        for key, row in refs.items():
            try:
                url = row["url"]
                entry = row.get("original_entry")
                if entry:
                    # 业务首次签收和公共原件首次落盘可来自不同批次，两者均须早于本截点。
                    _check(entry["business_eligible"] is True and entry["source_url"] == url
                           and entry["content_hash"] == row["receipt"]["sha256"]
                           and _time(entry["first_received_at"]) <= _time(proof["checked_at"]) <= cutoff,
                           "PRIOR_ORIGINAL")
                elif key not in index:
                    continue
                _register(index, blocked, key, dict(url=url, day=url.split("/")[-2],
                                                   request=row["receipt"]["request_hash"],
                                                   sha256=row["receipt"]["sha256"]))
            except INVALID:
                gaps.add(f"{day}/{key}/receipt")
    return index, blocked, trace, sorted(gaps)


def _read_original(key, row, stocks, cutoff):
    url, day = row["url"], row["day"]
    _check(re.fullmatch(r"\d{6,24}", key) and date.fromisoformat(day) < cutoff.date()
           and url == f"{company.CNINFO}finalpage/{day}/{key}.PDF", "PDF_URL")
    if "request" in row:
        request = row["request"]
        _check(request in {company._identities(url, "pdf", None, v)[1] for v in (None, key)}, "PDF_REQUEST")
        raw, ref = company.read_original_receipt(request, "pdf", 20_000_000)
        _check(row["sha256"] == ref["sha256"], "PDF_REVISION")
    else:
        result = lookup_original(url, "pdf", 20_000_000, version=key) or lookup_original(url, "pdf", 20_000_000)
        if not result:
            return None
        raw, ref = result
    _check(ref["request_hash"] in {company._identities(url, "pdf", None, v)[1] for v in (None, key)}
           and sha256(raw).hexdigest() == ref["sha256"] and ref["byte_count"] == len(raw)
           and _time(ref["received_at"]) <= cutoff, "PDF_RECEIPT")
    pages = company.native_pdf_pages(raw, maximum=64, bounded=True, reader=lambda b: company.document_pdfium(b))
    text = company._text("".join(pages)).replace("\uf06c", "")
    header = _title(text[:220])
    issuers = [s for s, stock in stocks.items() if "证券代码:" + s in header and stock["name"] in header]
    if ("中芯國際集成電路製造有限公司" in header and "股份代號:00981" in header
            and stocks.get("688981", {}).get("name") == "中芯国际" and row.get("symbol") == "688981"):
        issuers.append("688981")
    # 律师和保荐机构的核查意见常不列证券代码，需巨潮公司目录、完整题名和公司全称共同定位。
    if not issuers and row.get("symbol") in stocks and re.search("法律意见书|核查意见", row["title"]):
        name = stocks[row["symbol"]]["name"] + "股份有限公司"
        if name in row["title"] and _title(row["title"]) in header[:140]:
            issuers.append(row["symbol"])
    symbol, = issuers
    _check(row.get("symbol", symbol) == symbol, "PDF_ISSUER")
    stages = company._stages(text)
    signals = sorted(k for k in (*company.STAGES, "sample") if k in stages)
    # 只记录能在正文直接定位的阶段。已宣告的计划、股东买入、回购等均不等于公司营业收入。
    patterns = {"buyback_plan": "回购股份金额：不低于", "buyback_progress": "回购.{0,8}股份的进展公告",
                "unlock_schedule": "本次股票上市流通日期为", "equity_transfer": "标的资产过户完成的公告",
                "shareholder_purchase": "累计增持公司股份", "meeting_material": "临时股东会会议资料",
                "meeting_resolution": "临时股东会决议公告", "guidance": "业绩预告|预计.{1,10}营业收入",
                "cash_management": "现金管理", "equity_incentive": "激励计划", "capital_change": "股本變動"}
    tags = [tag for tag, pattern in patterns.items() if re.search(pattern, text[:1500])]
    if row.get("financial_report"):
        _check(_title(row["title"]) in header, "FINANCIAL_HEADER")
        tags.append("financial_report")
    fact = dict(listed=day, received=ref["received_at"], sha256=ref["sha256"], receipt=ref["request_hash"],
                topics=tags, stages=signals)
    if "order" in stages:
        fact.update(amount_ex_tax_cny=stages["amount_ex_tax_cny"], approximate=stages["approximate"])
    return symbol, header, fact


def _link(symbol, header, fact, row, found):
    """同一秒可能有多份公告。只有代码、目录日期和完整标题均相符且唯一才关联。"""
    matches = []
    for (stock, article), (day, public, title) in found.items():
        if stock != symbol or day != fact["listed"] or not title:
            continue
        if (title == _title(row["title"]) if "title" in row else len(title) >= 8 and title in header[:120]):
            matches.append((article, public))
    if len(matches) == 1:
        fact["directory_id"], fact["directory_public_time_hint"] = matches[0]


def _history_root(root, doc, cutoff):
    """演练只借用历史索引。当日目录必须由本次独立获取，旧演练按当时范围复核。"""
    if root.parent.name != "008888-fresh":
        return root
    from app.services.fund_008888_sandbox_identity import PROJECT, bound
    from app.services.fund_daily_commander import identity
    from app.services.fund_ready_index_precision import owner_id

    state = bound(root / "batch")
    _check(identity(state) == doc["identity"] and _time(doc["cutoff"]) == cutoff, "SAMPLE_BINDING")
    if "announcement_history" not in state:
        return None
    history = PROJECT / ".local-runs"
    _check(state["announcement_history"] == "OWNER_ORIGINALS_V1" and state.get("sandbox_only") is True
           and state.get("formal") is False and state["owner_user_id"] == owner_id()
           and history.resolve() == history == company.ROOT.parent, "HISTORY_BINDING")
    return history


def companies(root, doc, book, cutoff, guard):
    stocks = {s["code"][:6]: s for s in book["top10"]}
    _check(len(stocks) == len(book["top10"]) == 10, "TEN_STOCKS")
    found, conflicts, queries = _query_index(root, doc, stocks, cutoff)
    fresh = root.parent.name == "008888-fresh"
    history = _history_root(root, doc, cutoff)
    if history is None:
        index, blocked, trace, gaps, comparison = {}, set(), [], ["NO_HISTORY_IN_FRESH_BATCH"], None
    else:
        index, blocked, trace, gaps = _history(history, doc["identity"], stocks, cutoff, guard)
        comparison = _previous(history, doc["identity"], book, stocks, cutoff, found, guard)
    if fresh or root == company.ROOT.parent.resolve():
        guard()
        try:
            _financials(index, blocked, stocks, found, cutoff)
        except INVALID:
            gaps.append("FINANCIAL_INDEX")
    leads = {}
    for kind in ("survey", "guidance", "earnings", "express", "buybacks", "calendar"):
        guard()
        try:
            leads[kind] = _leads(root, doc, stocks, cutoff, kind)
        except INVALID:
            gaps.append(kind.upper() + "_UNCHECKED")
    surveys = leads.get("survey", {})
    per = {}
    for symbol, stock in stocks.items():
        times = [v[1] for k, v in found.items() if k[0] == symbol]
        per[symbol] = dict(name=stock["name"], weight_pct=stock["combined_pct"],
                           earliest_hint=min(times, default=None), latest_hint=max(times, default=None),
                           survey_leads=surveys.get(symbol), originals={},
                           other_leads={k: v[symbol] for k, v in leads.items() if k != "survey"})
    matches, unresolved, duplicates = {}, [], set()
    for key, row in sorted(index.items()):
        guard()
        try:
            result = _read_original(key, row, stocks, cutoff)
            if result is None:
                unresolved.append(key)
                continue
            symbol, header, fact = result
            _link(symbol, header, fact, row, found)
            per[symbol]["originals"][key] = fact
            if article := fact.get("directory_id"):
                if (symbol, article) in matches:
                    duplicates.add((symbol, article))
                matches[symbol, article] = key
        except INVALID:
            blocked.add(key)
    if duplicates:
        for symbol, item in per.items():
            for record in item["originals"].values():
                if (symbol, record.get("directory_id")) in duplicates:
                    del record["directory_id"], record["directory_public_time_hint"]
        for article in duplicates:
            del matches[article]
    for symbol, item in per.items():
        item["pending_ids"] = sorted(k[1] for k in found if k[0] == symbol and k not in matches)
        priority = {}
        for key in item["pending_ids"]:
            title = found[symbol, key][2]
            topics = watch._categories(title)
            if re.search(r"预告|业绩|调研|投资者关系|季度报告|年度报告|减值|财务|更正|修订|重大", title):
                topics.append("DISCLOSURE_REVIEW")
            if topics:
                priority[key] = topics
        item["priority_leads"] = priority
    verified = [s for s, item in per.items() if item["originals"]]
    return dict(by_symbol={s: sorted(k[1] for k in found if k[0] == s) for s in stocks},
                surveys_checked=bool(surveys), survey_count=sum(v["count"] for v in surveys.values()),
                missing_channels=doc["details"]["summary"]["missing_company_channels"],
                confirmed_company_events=False, adopted_in_predictions=False, current_positions_confirmed=False,
                sample_only=True, evidence_eligible=False, checked_companies=len(verified),
                checked_weight_pct=str(sum((Decimal(stocks[s]["combined_pct"]) for s in verified), Decimal(0))),
                originals=sum(len(i["originals"]) for i in per.values()), matched=len(matches),
                pending=len(found) - len(matches), conflicts=sorted(set(conflicts) | {k[1] for k in duplicates}),
                unverified_originals=sorted(blocked), unavailable=unresolved, catalogs=trace, queries=queries,
                gaps=gaps, companies=per, sample_change=comparison)


def fund_notices(catalogs, notices, cutoff, fetch_target, guard):
    """共用公告只算一份正文。联接的适用性结论禁止移作目标基金的结论。"""
    start = str(cutoff.date() - timedelta(days=30))
    seen, related, missing = {}, {}, []
    for code in (CODE, TARGET):
        for row in catalogs[code][0]:
            if row["published_date"] < start:
                continue
            key = row["article_id"]
            if code == TARGET and key in seen:
                if seen[key] == (row["published_date"], row["title_hint"]):
                    related[key]["target_scope"] = "REVIEW_REQUIRED"
                else:
                    missing.append([code, key])
                continue
            guard()
            try:
                source, _, relation = notices[key] if code == CODE else fetch_target(row)
                _check(source["article_id"] == key and source["published_date"] == row["published_date"]
                       and source["title"] == row["title_hint"], "FUND_NOTICE")
            except INVALID:
                missing.append([code, key])
                continue
            seen[key] = (row["published_date"], row["title_hint"])
            related[key] = dict(code=code, date=source["published_date"], scope=relation, sha256=source["raw_sha256"],
                                received=source["available_at"])
    return dict(start=start, checked=len(related), originals=related, missing=missing,
                shared_scope_pending=sum("target_scope" in r for r in related.values()))
