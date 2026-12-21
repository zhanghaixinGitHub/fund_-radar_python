"""008888 只筛本轮已保存的目录元数据。结果仅帮助定位原文，不能签收或参与评分。"""

import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from app.integrations import fund_pilot_events as events
from app.integrations import fund_public_directories as public
from app.integrations.fund_pilot_profiles import topics
from app.services import fund_008888_local_checks as local
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require, stamp
from app.services.fund_008888_sequences import _holdings
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

CODE, TARGET = "008888", "159995"
POLICY = {"gov", "ndrc", "implementation"}
ARTICLES = {CODE, TARGET, "headlines", "finance"}
INVALID = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError, FileNotFoundError)


def _unique(entries, excluded=()):
    """同一编号出现不同内容时整组隔离，不依赖目录遍历顺序。"""
    values, conflict, duplicates = {}, set(excluded), 0
    for key, row in entries:
        if key not in values:
            values[key] = row
        elif row != values[key]:
            conflict.add(key)
        else:
            duplicates += 1
    return [values[k] for k in sorted(values.keys() - conflict)], duplicates, len(values.keys() & conflict)


def _sample(samples, key, group, url):
    row = samples.get(key, {})
    if row.get("group") != group or row.get("status") != "SAMPLE" or row.get("url") != url:
        return []
    if not re.fullmatch("[0-9a-f]{64}", str(row.get("response_sha256"))):
        return []
    return row["rows"]


def _linked(row, watch):
    title = row.get("title_hint") or ""
    ids = set(row.get("symbols") or ())
    return {key for key, stock in watch.items() if stock["quote_id"] in ids
            or (stock["name"] and stock["name"] in title) or re.search(rf"(?<!\d){key}(?!\d)", title)}


def _articles(doc, cutoff, watch, sources):
    # 同篇多站转载只计一次。晚到、时刻矛盾或只有未定时转载的条目均不计入候选。
    rows, blocked = defaultdict(list), set(doc["excluded_late"])
    pending = Counter()
    for section in ("candidates", "time_pending"):
        for entry in doc[section]:
            for r in entry["occurrences"]:
                site = r["directory"]
                if site not in ARTICLES | POLICY:
                    continue
                url = public._link(site, r["url"])
                key = ("eastmoney:" + url.rsplit("/", 1)[1]) if url and ".eastmoney.com/a/" in url else url
                if not key or key != entry["key"] or site not in sources:
                    blocked.add(entry["key"])
                    if key:
                        blocked.add(key)
                    continue
                if section != "candidates" or not public_by_cutoff(r, cutoff):
                    pending["policy" if site in POLICY else "articles"] += 1
                    blocked.add(key)
                    continue
                rows[key].append(r)
    for r in _sample(doc["details"]["samples"], "flash", "articles", events.FLASH):
        url = public._link("finance", r["url"])
        if url:
            key = "eastmoney:" + url.rsplit("/", 1)[1]
            if r["timing"] != "CANDIDATE" or not public_by_cutoff(r, cutoff):
                blocked.add(key)
                pending["articles"] += 1
            else:
                rows[key].append(dict(r, directory="flash"))
    linked, agencies, counts = set(), Counter(), Counter()
    for key, reports in rows.items():
        is_policy = reports[0]["directory"] in POLICY
        times = {r.get("published_at") or r.get("published_date") for r in reports}
        if key in blocked or len(times) != 1:
            counts["policy_conflicts" if is_policy else "article_conflicts"] += 1
            continue
        firms = set().union(*(_linked(r, watch) for r in reports))
        if not firms and not any(topics(CODE, r["title_hint"]) for r in reports):
            continue
        if is_policy:
            agencies[reports[0]["directory"]] += 1
        else:
            linked.update(firms)
            counts["direct" if firms else "topic_only"] += 1
            counts["duplicates"] += len(reports) - 1
    articles = dict(holding_links=counts["direct"], matched_symbols=sorted(linked), topic_only=counts["topic_only"],
                    duplicate_links=counts["duplicates"], conflicting_links=counts["article_conflicts"],
                    time_pending=pending["articles"], original_verified=False,
                    limits="只按已披露股票名称、代码和行业词筛选。转载、标题或基金栏目不能证明持仓受到影响。")
    return articles, dict(domestic_by_directory=dict(agencies), domestic_time_pending=pending["policy"],
                          domestic_conflicts=counts["policy_conflicts"])


def _policy(samples, cutoff):
    candidates = _sample(samples, "bis", "policy", events.BIS)
    rows, duplicates, conflicts = _unique((r["document_id"], r) for r in candidates)
    counts = Counter()
    for r in rows:
        doc_id, published = r["document_id"], r["published_date"]
        url = urlsplit(r["url"])
        prefix = "/documents/" + published.replace("-", "/") + "/" + doc_id + "/"
        if (r["agency"] != "BIS" or not re.fullmatch(r"\d{4}-\d{4,6}", doc_id)
                or url.netloc != "www.federalregister.gov" or url.scheme != "https"
                or not url.path.startswith(prefix)):
            counts["invalid_identity"] += 1
            continue
        if (r["timing"] != "CANDIDATE"
                or not public_by_cutoff(dict(published_date=published), cutoff, overseas=True)):
            counts["time_pending"] += 1
            continue
        counts["published_candidates"] += 1
        counts[{"Rule": "rules", "Notice": "notices"}.get(r["kind"], "other")] += 1
        if re.search(r"\b(?:semiconductors?|chips?|lithography|advanced computing|integrated circuits?)\b",
                     r["title_hint"], re.I):
            counts["topic_hits"] += 1
        effective = r.get("effective_on")
        if not effective:
            counts["effective_unknown"] += 1
        else:
            local_day = cutoff.astimezone(ZoneInfo("America/New_York")).date()
            counts["date_elapsed" if date.fromisoformat(effective) < local_day else "date_pending"] += 1
    return dict(bis=dict(counts), duplicates=duplicates, conflicts=conflicts, applicability_verified=False,
                limits="分别核目录机构、当地公开日和所列生效日。尚须原文确认适用产品、豁免及实际影响。")


def _research(samples, cutoff, watch):
    entries, excluded = [], set()
    for symbol in (*sorted(watch), "1036"):
        sector = symbol == "1036"
        key = "industry" if sector else "report_" + symbol
        rows = _sample(samples, key, "research", events.report_url(symbol, cutoff, sector))
        excluded.update(samples.get(key, {}).get("excluded_ids", ()))
        entries.extend((r["article_id"], (symbol, r)) for r in rows)
    unique, duplicates, conflicts = _unique(entries, excluded)
    groups, names, stocks, sectors = defaultdict(lambda: defaultdict(set)), defaultdict(set), set(), 0
    usable = 0
    for symbol, r in unique:
        code, org, article = r.get("industry" if symbol == "1036" else "symbol"), r["institution_id"], r["article_id"]
        if (code != symbol or not re.fullmatch(r"AP\d{12,24}", article)
                or r["url"] != f"https://data.eastmoney.com/report/info/{article}.html"
                or not str(org or "").strip() or not (r.get("institution") or "").strip()
                or not (r.get("authors") or "").strip() or r["timing"] != "CANDIDATE"
                or not public_by_cutoff(dict(published_date=r["published_date"]), cutoff)):
            continue
        if symbol == "1036":
            sectors += 1
            continue
        usable += 1
        stocks.add(symbol)
        names[org].add(r["institution"].strip())
        day = r["published_date"]
        for year, raw in (r.get("eps_by_year") or {}).items():
            if not re.fullmatch(r"\d{4}", year) or not cutoff.year <= int(year) <= int(day[:4]) + 2:
                continue
            try:
                value = Decimal(str(raw))
            except InvalidOperation:
                continue
            if value.is_finite():
                groups[symbol, org, year][day].add(value)
    pairs, changed, ambiguous = Counter(), 0, 0
    for (symbol, org, _year), observations in groups.items():
        days = sorted(observations, reverse=True)
        if len(names[org]) != 1 or any(len(levels) != 1 for levels in observations.values()):
            ambiguous += 1
        elif len(days) > 1:
            pairs[symbol] += 1
            changed += observations[days[0]] != observations[days[1]]
    return dict(stock_reports=usable, stock_count=len(stocks), industry_reports=sectors,
                comparable_groups=sum(pairs.values()), by_symbol=dict(pairs), changed_candidates=changed,
                duplicates=duplicates, id_conflicts=conflicts, ambiguous_groups=ambiguous, confirmed_revision=False,
                limits="同股、同机构、同预测年按最近两日筛差异。原文和假设未核，不能判定盈利上调或下调。")


def _discussion(samples, watch):
    entries, counts, filtered = [], Counter(), Counter()
    boards = {"community_" + c: ("of" + c, public.SOURCES[c]) for c in (CODE, TARGET)}
    boards.update({"board_" + b: (b, f"https://guba.eastmoney.com/list,{b}.html") for b in ("of" + CODE, *watch)})
    for key, (board, url) in boards.items():
        sample = samples.get(key, {})
        if sample.get("group") != "discussion" or sample.get("url") != url:
            continue
        if sample["status"] in {"ACCESS_STOPPED", "ACCESS_REQUIRED", "FORMAT_CHANGED", "RATE_LIMITED"}:
            counts[sample["status"]] += 1
        for r in _sample(samples, key, "discussion", url):
            if r["board"] == board:
                entries.append((board, r))
    rows, duplicates, conflicts = _unique(entries)
    checked_boards = 0
    for row in rows:
        if (row.get("author_verified") is not False or row.get("publication") != "UNKNOWN"
                or row["timing"] != "TIME_PENDING" or row.get("heat") != "NO_COMPARABLE_BASELINE"):
            continue
        for key, allowed in (("counts", {"基金吧", "股吧", "财富号"}),
                             ("filtered", {"other_board", "promotion", "unrelated", "duplicate_or_empty"})):
            require(row[key].keys() <= allowed and all(type(v) is int and v >= 0 for v in row[key].values()),
                    "COMMUNITY_COUNTS")
        checked_boards += 1
        counts["time_pending"] += sum(row["counts"].values())
        filtered.update(row["filtered"])
    return dict(boards=checked_boards, status=dict(counts), removed=dict(filtered), duplicates=duplicates,
                conflicts=conflicts, sentiment_verified=False,
                limits="只核已有版面汇总。发帖时间、身份和热度基线不明，不能据此判断买卖方向。")


def review(directory, cutoff, end):
    """先核目录与原批次、截点、持仓的一致性，再对四类线索分别筛选。"""
    try:
        checked = local.directories(directory, cutoff, end)
        doc = read(directory / "worker-evidence/008888/observations/discovery.json")
        scope = scope_of(read(directory / "run.json"))
        details = doc["details"]
        require(scope.fund_code == CODE and stamp(scope.cutoff) == cutoff and digest(doc) == checked["receipt"]
                and details["sample_only"] is True and details["evidence_eligible"] is False, "DIRECTORY_VERSION")
        _holdings(directory, cutoff, end)
        profile = read(directory / "fund-profiles.json")[CODE]["market_portfolio"]
        book, samples = details["portfolio"], details["samples"]
        require(all(profile[k] == book[k] for k in ("watch", "reports", "basis", "coverage_pct", "target_fund_pct")),
                "DIRECTORY_PORTFOLIO")
        watch = {row["symbol"]: row for row in book["watch"]}
        require(len(watch) == len(book["watch"]) == 10 and all(
            s == r["security"][:6] and r["quote_id"] == ("1." if r["security"].endswith(".SH") else "0.") + s
            for s, r in watch.items()), "DIRECTORY_SYMBOL")
        at = stamp(doc["observed_at"])
        require(all(stamp(r["observed_at"]) <= at for r in samples.values() if r.get("observed_at")),
                "DIRECTORY_ORDER")
        sources = {s["directory"] for s in doc["sources"] if s["status"] == "SAMPLE"
                   and s["url"] == public.SOURCES.get(s["directory"]) and cutoff <= stamp(s["observed_at"]) <= at
                   and re.fullmatch("[0-9a-f]{64}", str(s.get("response_sha256")))}
        articles, domestic = _articles(doc, cutoff, watch, sources)
        result = dict(discovery_articles=articles, discovery_policy=dict(domestic, **_policy(samples, cutoff)),
                      discovery_research=_research(samples, cutoff, watch),
                      discovery_discussion=_discussion(samples, watch))
        return {k: dict(v, version=checked["receipt"], evidence_eligible=False) for k, v in result.items()
                if checked["groups"].get(k.removeprefix("discovery_"))
                or sources.intersection({"discovery_articles": ARTICLES, "discovery_policy": POLICY}.get(k, set()))}
    except INVALID:
        return {}
