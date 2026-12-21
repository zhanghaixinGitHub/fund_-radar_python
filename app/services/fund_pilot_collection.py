"""在原单基金任务内顺序采集，不另建调度器，不请求原件或私有内容。"""

from collections import Counter
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup

from app.integrations import fund_pilot_events as events
from app.integrations import fund_pilot_markets as markets
from app.integrations.fund_pilot_profiles import discussion, fund_series, fund_tables
from app.integrations.fund_public_directories import SOURCES, fetch_sample
from app.integrations.public_fund_reports import CATALOG_URL
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_source_routes import SHIBOR
from app.services.fund_exposure_common import _publish, read
from app.services.fund_materials_store import versioned_save
from app.services.fund_pilot_analysis import check_nav, exposure, summarize
from app.services.material_file_access import file_write_lock
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START

LIMIT = 60
MAX_SECONDS = 105


def _timing(row, cutoff, eastern):
    if row.get("stage") == "SCHEDULE_ONLY":
        return "PLAN_TIME_PENDING"
    if row.get("trade_date"):
        return "SESSION_REVIEW"
    if row.get("published_date", "") > str(cutoff.date()) or (
        row.get("published_at") and datetime.fromisoformat(row["published_at"]) > cutoff
    ):
        return "EXCLUDED_LATE"
    if eastern and row.get("published_date", "") >= str(cutoff.astimezone(events.EASTERN).date()):
        return "TIME_PENDING"
    return "CANDIDATE" if public_by_cutoff(row, cutoff, overseas=eastern) else "TIME_PENDING"


def _board(raw, code, board):
    page = BeautifulSoup(raw.decode("utf-8-sig"), "html.parser")
    if not page.title or board not in page.title.text:
        raise ValueError("BOARD_IDENTITY")
    return discussion(page, code, board)


def _cached(client, url, parser, deadline, folder, clock, scope, guard):
    # 跨任务只复用解析条件完全相同的查询，含截点、关联过滤条件和解析版本。
    key = digest([url, scope, "pilot-v3"])[:32]
    path = folder / (key + ".json")
    with file_write_lock(folder / (key + ".lock"), timeout_error="PILOT_SAMPLE_BUSY"):
        guard()
        if path.is_file():
            previous = read(path)
            age = clock() - datetime.fromisoformat(previous["observed_at"])
            if previous["url"] == url and timedelta(0) <= age < timedelta(minutes=10):
                return {**previous, "shared_cache_hit": True}
        result = fetch_sample(client, url, deadline, parser)
        sample = {**result, "url": url, "observed_at": clock().isoformat()}
        if sample["status"] != "TIME_BUDGET":
            guard()
            versioned_save(path, sample)
            if read(path) != sample:
                raise ValueError("PILOT_SAMPLE_READBACK")
        return sample


def _market_sample(client, url, parser, deadline, observations, clock, guard):
    """保留本轮公开响应原文。取得时间和交易日都不能替代实际公开时间。"""
    raw = None

    def capture(data):
        nonlocal raw
        raw = data
        return parser(data)

    sample = {**fetch_sample(client, url, deadline, capture), "url": url, "observed_at": clock().isoformat()}
    if sample["status"] == "SAMPLE":
        guard()
        suffix = ".xml" if url.startswith(markets.REAL) else ".json"
        path = observations / (sample["response_sha256"] + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.is_file():
            _publish(path, raw)
        if sha256(path.read_bytes()).hexdigest() != sample["response_sha256"]:
            raise ValueError("PILOT_MARKET_RESPONSE_READBACK")
        sample["raw_path"] = path.relative_to(observations.parents[2]).as_posix()
    return sample


def gather(client, code, cutoff, initial, folder, clock, guard, *, provider=None, observations=None, portfolio=None):
    started = monotonic()
    deadline = started + MAX_SECONDS
    guard()
    if portfolio is None:
        portfolio = exposure(code, cutoff)
    watch = portfolio["watch"]
    symbols = [r["symbol"] for r in watch]
    overseas = code == "017437"
    end = cutoff.date() - timedelta(days=1)
    us_end = markets.completed_us_day(cutoff) if overseas else None
    blocked = {
        urlsplit(sample["url"]).netloc
        for sample in initial.values()
        if sample["status"] in ("ACCESS_REQUIRED", "RATE_LIMITED")
    }
    samples, last = {}, {}
    requests = 0

    def record(key, group, sample):
        rows = []
        late = 0
        late_ids = []
        for r in sample["rows"]:
            flag = _timing(r, cutoff, key in ("bis", "us_financials"))
            if flag == "EXCLUDED_LATE":
                late += 1
                if r.get("article_id"):
                    late_ids.append(r["article_id"])
                continue
            rows.append({**r, "timing": flag})
        samples[key] = {
            **sample,
            "group": group,
            "rows": rows,
            "excluded_late": late,
            "excluded_ids": late_ids,
            "timing_counts": dict(Counter(x["timing"] for x in rows)),
        }
        if sample["status"] == "SAMPLE" and not rows and late:
            samples[key]["status"] = "ONLY_LATE"
        return rows

    def query(key, group, url, parser, *, cache_scope="", select=None):
        nonlocal requests
        host = urlsplit(url).netloc
        if host in blocked or requests >= LIMIT or monotonic() >= deadline:
            return record(
                key, group, {"status": "ACCESS_STOPPED" if host in blocked else "TIME_BUDGET", "url": url, "rows": []}
            )
        guard()
        # 同一站顺序请求。拒访或限流后整轮不再访问该主机，其他来源继续。
        wait = last.get(host, 0) + 0.35 - monotonic()
        if wait > 0:
            sleep(wait)
        last[host] = monotonic()
        requests += 1
        if (overseas and observations is not None and cutoff.date() >= FUND_SCHEDULE_START
                and (key in ("fx", "real_yield", "previous_yield") or key.startswith("price_us"))):
            sample = _market_sample(client, url, parser, deadline, observations, clock, guard)
        else:
            sample = _cached(client, url, parser, deadline, folder, clock, [cutoff.isoformat(), cache_scope], guard)
        if select and sample["status"] == "SAMPLE":
            rows = select(sample["rows"])
            sample = {**sample, "rows": rows, "status": "SAMPLE" if rows else "NO_MATCH_IN_SAMPLE"}
        if sample["status"] in ("ACCESS_REQUIRED", "RATE_LIMITED"):
            blocked.add(host)
        return record(key, group, sample)

    for fund in (code, "159995") if code == "008888" else (code,):
        base = initial[fund]
        catalog = query(
            "notice_catalog_" + fund,
            "companies",
            CATALOG_URL + f"?fundcode={fund}&pageIndex=1&pageSize=100&type=0",
            partial(events.fund_announcements, code=fund),
        )
        for name, group in (("community", "discussion"), ("fund_notices", "companies"), ("tracking", "basics")):
            if name == "tracking" and code != "008888":
                continue
            rows = base.get("sections", {}).get(name, [])
            if name == "fund_notices":
                # 首页只给月日，优先用同份额同编号目录补足年份。保留交叉发现路径。
                page_ids = {r["article_id"] for r in rows}
                for item in catalog:
                    if item["article_id"] in page_ids:
                        item["also_seen_at"] = SOURCES[fund]
                if samples["notice_catalog_" + fund]["status"] in ("SAMPLE", "ONLY_LATE"):
                    # 已成功查到完整日期时，不让同一条晚发公告以首页未知日期重新入选。
                    known = {r["article_id"] for r in catalog} | set(samples["notice_catalog_" + fund]["excluded_ids"])
                    rows = [r for r in rows if r["article_id"] not in known]
            if rows:
                record(
                    name + "_" + fund,
                    group,
                    {
                        "rows": rows,
                        "status": "SAMPLE",
                        "url": SOURCES[fund],
                        "observed_at": base["observed_at"],
                        "response_sha256": base["response_sha256"],
                    },
                )
        query(
            "series_" + fund,
            "basics",
            f"https://fund.eastmoney.com/pingzhongdata/{fund}.js",
            partial(fund_series, code=fund, cutoff=cutoff),
        )
        for kind in ("jjfl", "jjjl", "fhsp", "jjpj", "jbgk"):
            query(
                kind + "_" + fund,
                "basics",
                f"https://fundf10.eastmoney.com/{kind}_{fund}.html",
                partial(fund_tables, code=fund, kind=kind),
            )

    quote_ids = [r["quote_id"] for r in watch]
    query(
        "flash",
        "articles",
        events.FLASH,
        events.bulletin_index,
        cache_scope="public-flash-v1",
        select=partial(events.select_bulletins, code=code, symbols=quote_ids),
    )
    query("bis", "policy", events.BIS, events.restrictions)

    def data(kind, members, group="companies"):
        if members:
            query(
                kind,
                group,
                events.table_url(kind, members, cutoff),
                partial(events.table_rows, kind=kind, symbols=members, cutoff=cutoff),
            )

    if overseas:
        data("us_financials", symbols)
        data("us_issuers", symbols)
        query("fx", "flows", markets.FX, partial(markets.rates, cutoff=cutoff))
        query("fomc", "policy", markets.FOMC, partial(markets.calendar, cutoff=cutoff))
        month = us_end or end
        real = query(
            "real_yield", "flows", markets.REAL + month.strftime("%Y%m"), partial(markets.real_yield, cutoff=cutoff)
        )
        if len(real) < 5:
            previous = month.replace(day=1) - timedelta(days=1)
            query(
                "previous_yield",
                "flows",
                markets.REAL + previous.strftime("%Y%m"),
                partial(markets.real_yield, cutoff=cutoff),
            )
        if us_end:
            for ticker in ["us.NDX", "usQQQ.OQ", *["us" + s + ".OQ" for s in symbols]]:
                url = markets.PRICE + f"{ticker},day,{us_end - timedelta(days=45)},{us_end},26,"
                query("price_" + ticker, "flows", url, partial(markets.prices, symbol=ticker, cutoff=cutoff))
        for r in watch:
            s = r["symbol"]
            query(
                "news_" + s,
                "companies",
                f"https://stock.finance.sina.com.cn/usstock/quotes/{s}.html",
                partial(events.us_news, symbol=s, name=r["name"]),
                cache_scope=r["name"],
            )
    else:
        industry = "448" if code == "002112" else "1036"
        if symbols:
            url = events.NOTICE + urlencode(
                {"stock_list": ",".join(symbols), "page_size": 100, "page_index": 1, "ann_type": "A"}
            )
            query("notices", "companies", url, partial(events.announcements, symbols=symbols))
            # 合并页可能被一家公司大量公告占满。只为该页没有出现的公司补一次查询。
            if samples["notices"]["status"] == "SAMPLE":
                matched = {r["symbol"] for r in samples["notices"]["rows"]}
                for s in sorted(set(symbols) - matched):
                    query(
                        "notices_" + s,
                        "companies",
                        events.NOTICE + f"stock_list={s}&page_size=10&page_index=1&ann_type=A",
                        partial(events.announcements, symbols=[s]),
                    )
        query(
            "industry",
            "research",
            events.report_url(industry, cutoff, True),
            partial(events.research, code=industry, industry=True),
        )
        board = "BK" + industry.zfill(4)
        query(
            "sector",
            "flows",
            markets.FLOW + board + "&klt=101&lmt=22&fields1=f1,f2,f3&fields2="
            "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63",
            partial(markets.sector, board=board, cutoff=cutoff),
        )
        members = []
        if code == "008888":
            members = query(
                "constituents", "flows", markets.CNI + f"&date={end}", partial(markets.constituents, cutoff=cutoff)
            )
            query(
                "index",
                "flows",
                markets.CHIPS + f"&startDate={end - timedelta(days=40)}&endDate={end}",
                partial(markets.index_quotes, cutoff=cutoff),
            )
            for kind, catalog in (("etf_nav", "1785_child"), ("etf_close", "1815_fund_child")):
                query(
                    kind,
                    "flows",
                    markets.SZSE + catalog + "&TABKEY=tab1&txtDm=159995",
                    partial(markets.exchange, kind=kind, code="159995", cutoff=cutoff),
                )
            for ticker in ("159995", "159801", "159813"):
                query(
                    "size_" + ticker,
                    "flows",
                    markets.SZSE + "scsj_fund_jjgm&TABKEY=tab1&jjlb=ETF"
                    f"&txtStart={end - timedelta(days=12)}&txtEnd={end}&txtDm={ticker}",
                    partial(markets.exchange, kind="size", code=ticker, cutoff=cutoff),
                )
        else:
            query(
                "shibor",
                "flows",
                SHIBOR + f"?startDate={end - timedelta(days=12)}&endDate={end}",
                partial(markets.interbank, cutoff=cutoff),
            )
        data("valuation", set(symbols) | {r["symbol"] for r in members}, "flows")
        dates = [r["trade_date"] for r in samples.get("valuation", {}).get("rows", []) if r["symbol"] in symbols]
        if provider and dates:
            securities = {r["security"] for r in watch}
            for api in ("daily", "moneyflow"):
                if requests >= LIMIT or monotonic() >= deadline:
                    break
                guard()
                requests += 1
                result = provider(api, max(dates), securities)
                record(api, "flows", {**result, "observed_at": clock().isoformat()})
        for kind in ("margin", "blocks", "holders", "unlock"):
            data(kind, symbols, "flows")
        for kind in ("calendar", "earnings", "cashflow", "balance", "guidance", "express", "buybacks", "survey"):
            data(kind, symbols)
        for s in symbols:
            query(
                "report_" + s,
                "research",
                events.report_url(s, cutoff, False),
                partial(events.research, code=s, industry=False),
            )

    # 公开版面可能要求身份核实。停止后仍可使用已取得的基金详情页公开汇总。
    for board in ["of" + code, *(("us" if overseas else "") + s for s in symbols)]:
        query(
            "board_" + board,
            "discussion",
            f"https://guba.eastmoney.com/list,{board}.html",
            partial(_board, code=code, board=board),
            cache_scope=code,
        )
    guard()
    summary = summarize(code, portfolio, samples, cutoff)
    summary["nav_check"] = check_nav(code, samples["series_" + code]["rows"], cutoff)
    return {
        "portfolio": portfolio,
        "samples": samples,
        "summary": summary,
        "elapsed_seconds": round(monotonic() - started, 2),
        "queries_including_cache": requests,
        "sample_only": True,
        "evidence_eligible": False,
    }
