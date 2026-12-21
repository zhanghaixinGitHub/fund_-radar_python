"""第三阶段 017437，按预检原截点核授权和证据。默认只读，不回填或触发生产。"""

import argparse
import json
from collections import Counter
from datetime import date, datetime, timedelta
from hashlib import sha256

from app.commands import fund_daily_source_audit as baseline
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_market_clock import latest_us_close, us_close
from app.services.fund_daily_quality import CROSS_MARKET_FIELDS
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_ready_overseas import NEXT
from app.services.fund_ready_overseas_history import inspect_history
from app.services.fund_ready_overseas_sources import CODE, PARSERS, RULE, RULE_URL, identity
from app.services.fund_stage3_overseas_treasury import review_treasury
from app.services.original_downloads import lookup_original
from app.services.prediction_trial_v2 import storage_check

ROOT = baseline.BASELINE.parent
CALENDARS = PROJECT / "app/data/calendars"
CUTOFF = "2026-12-17T07:00:00+08:00"
SOURCE_HASHES = {
    "2026-12-17/r01-source-audit.json": "662ebbc4b996b8a274d91ffc2344a8059388a889d38818c82c1230824868f8c6",
    "2026-12-17/ready-overseas.json": "a1d89b7256db8cfc9eb5daaee9ad667bd58ece26c7402079f766503c9c1e2092",
    "2026-12-16/f01-overseas.json": "67d01b55c5627b063e053c1b69de35d59e403d9a5c8c79542b53ea5e79bc254c",
    "2026-12-16/f01-overseas-probe.json": "f08efb9544b967bf9fc52623182ae396f1814ba9e2752c2ccb34bb8efe753e52",
}
TERMS = {
    "CLOSE": (
        "https://www.nasdaq.com/legal",
        "腾讯日线未核自动取用及保存权限。纳斯达克网站条款也不能替代行情许可。",
        "查可保存原始常规收盘的持牌源，分别核个股、NDX 和 QQQ。",
    ),
    "US_EXCHANGE": (
        "https://www.nasdaqtrader.com/TraderNews.aspx?id=UTP2026-37",
        "休市通知可以核计划，实际停市和会话状态还须独立证据。",
        "交易所状态及临时停牌公告",
    ),
    "FX": (
        "https://www.chinamoney.com.cn/chinese/legaldeclaration/",
        "电子抓取须核书面授权。未调用。",
        "外汇局每百美元表仅人工核对，不当作独立定价。",
    ),
    "US_REAL_YIELD": (
        "https://catalog.data.gov/dataset/daily-treasury-real-yield-curve-rates",
        "公开 CC0 数据允许核样，未据此签发系统生产授权。",
        "联储 DFII10 仅核同口径，不替代实收",
    ),
    "US_VALUATION_RULE": (RULE_URL, "本地可核当版条款，需另核修订、期间、保存和使用要求。", "华宝官网招募书及修订公告"),
    "OVERSEAS_NAV": (
        "https://www.fsfund.com/fund/017437/fundDetail.shtml",
        "核实际 C 类净值版本、时点及许可。",
        "已获准的基金净值接口，按相同估值日和份额比较",
    ),
    "VALUATION_CALENDAR": (RULE_URL, "估值日、开放日、市场日和汇率日分开核。", "基金公司公告及正式估值记录"),
    "US_DISCLOSED_REPORT": (
        "https://www.fsfund.com/fund/017437/fundDetail.shtml",
        "同一组合披露需核日期及报告修订。",
        "基金公司定期报告和法定披露原文",
    ),
}


def _require(ok, code):
    if not ok:
        raise ValueError(code)


def _keys(snapshot):
    result = {}
    for grant, dates in snapshot["by_grant"].items():
        _require(grant in {"NO_MATCH", "SCOPE_OR_TIME_MISMATCH", "GRANT_ONLY"}, "UNKNOWN_GRANT")
        for day, fields in dates.items():
            for field in fields:
                key = field, day
                _require(key not in result, "DUPLICATE_TASK")
                result[key] = grant
    _require(len(result) == snapshot["tasks"] == 31 and snapshot["disclosed"] == 10, "OVERSEAS_SCOPE_CHANGED")
    return result


def permissions(current, prior):
    actual = _keys(current)
    _require(
        actual.keys() == _keys(prior).keys()
        and current["api_screen"].keys() == prior["api_screen"].keys()
        and len(current["api_screen"]) == 8,
        "OVERSEAS_KEYS_CHANGED",
    )
    tasks = []
    for (field, day), grant in sorted(actual.items()):
        provider, resource, _, entity, market, basis, _ = identity(field)
        category = field.split(":")[0]
        tasks.append(
            dict(
                field=field,
                period=day,
                provider=provider,
                resource=resource,
                entity=entity,
                market=market,
                basis=basis,
                category=category,
                authorization=grant,
                accepted=False,
                usage="CONTROL_ONLY" if field == "CLOSE:QQQ.US" else "CHECK_BEFORE_USE",
            )
        )
    sources = {}
    for category, (link, note, alternative) in TERMS.items():
        field = "CLOSE:NDX.US" if category == "CLOSE" else category
        provider, resource, url, *_ = identity(field)
        sources[category] = dict(
            provider=provider,
            resource=resource,
            primary=url,
            review_url=link,
            finding=note,
            fallback=alternative,
            next=NEXT[category],
            registry_screen=current["api_screen"][field],
        )
    return dict(
        tasks=tasks,
        grants=dict(Counter(actual.values())),
        sources=sources,
        note="接口初筛和授权不证明原件、实收或公开时间。净值另核。未匹配项的授权期及留存期未知。",
    )


def _prior_session(day, closed):
    for lag in range(1, 16):
        candidate = day - timedelta(days=lag)
        if candidate.weekday() < 5 and not closed(candidate.isoformat()):
            return candidate.isoformat()
    raise ValueError("NO_PRIOR_MARKET_DAY")


def quarters(days):
    ny = baseline._pinned(CALENDARS / "nyse_cash_2021_2024_v1.json", None)
    cn = baseline._pinned(CALENDARS / "cn_a_share_2021_2025_v1.json", None)
    ranges = {year["year"]: year["closed_ranges"] for year in cn["years"]}
    result = []
    for iso in days:
        day = date.fromisoformat(iso)
        _require(ny["start"] <= iso <= ny["end"] and day.weekday() == 6 and day.year in ranges, "QUARTER_SCOPE")
        us = _prior_session(day, lambda d: d in ny["holidays"])
        domestic = _prior_session(day, lambda d: any(start <= d <= end for start, end in ranges[int(d[:4])]))
        result.append(
            dict(
                nav_record=iso,
                previous_us_plan=us,
                previous_cn_plan=domestic,
                same_session=us == domestic,
                valuation_mapping=None,
                fixing_date=None,
                automatic_fill=False,
                check="核该期合同、强制披露依据、实际行情日和中间价采用规则。",
            )
        )
    return dict(
        rows=result,
        calendar_versions=[ny["calendar_id"], cn["version"]],
        schedules_sha256=digest([ny, cn]),
        good_friday="https://ir.theice.com/press/news-details/2021/"
        "NYSE-Group-Announces-2022-2023-and-2024-Holiday-and-Early-Closings-Calendar/default.aspx",
    )


def market_checks(history, old, probe):
    raw, receipt = lookup_original(RULE_URL, "html", 512 * 1024) or (None, None)
    _require(raw and sha256(raw).hexdigest() == receipt["sha256"], "RULE_ORIGINAL_REQUIRED")
    (rule,) = PARSERS["PROSPECTUS_V1", RULE](raw).values()
    notice = history["huabo"]
    dates = notice["non_open_dates"]
    _require(len(set(dates)) == len(dates) == 9 and notice["normalized_copy_matches"], "NOTICE_CHANGED")
    early = us_close(date(2026, 11, 27))
    _require(us_close(date(2026, 11, 26)) is None and early.hour == 13, "HOLIDAY_CHANGED")
    close = latest_us_close(datetime.fromisoformat(CUTOFF))
    examples = {}
    for day in ("2026-07-14", "2026-11-27", "2026-12-16", "2026-12-24"):
        examples[day] = us_close(date.fromisoformat(day)).astimezone(ZONE).isoformat()
    filing = old["filing"]
    # 原件在 inspect_history 内由历史读取器重核。只把官方目录可公开核对的元数据交给下一阶段。
    _require(
        filing["fields"]["TradingSymbol"] == "NVDA"
        and filing["index"]["size_listed"] == 1665600
        and filing["index_size_difference"] == history["sec_size_difference"],
        "FILING_SCOPE",
    )
    return {
        "cutoff": CUTOFF,
        "scheduled_close": close.isoformat(),
        "beijing": close.astimezone(ZONE).isoformat(),
        "actual_session_verified": False,
        "publication_at": None,
        "received_at_by_cutoff": False,
        "session_examples_beijing": examples,
        "holiday_example": "2026-11-26",
        "basis": rule,
        "contract_receipt": {k: receipt[k] for k in ("request_hash", "received_at", "sha256")},
        "contract": "90%人民币汇率调整后的纳斯达克100指数收益率，10%人民币活期存款税后利率。",
        "huabo": notice,
        "planned_us_closed": [d for d in dates if us_close(date.fromisoformat(d)) is None],
        "execution": {
            p: {field: "NEW_BATCH_ACCOUNT_AND_RULES_REQUIRED" for field in CROSS_MARKET_FIELDS}
            for p in ("T1", "T5_V1", "T20_V1", "M6_V1")
        },
        "year_boundary": "非开放日不等于估值日。缺跨年完整映射时保留预计目标，不能确认正式日期。",
        "historical": {
            "by_field": history["by_field"],
            "requests": history["request_checks"],
            "cutoff": history["historical_cutoff"],
            "market_span": [old["market"]["first"], old["market"]["last"]],
            "symbols": len(old["market"]["samples"]),
            "sessions_each": old["market"]["sessions_each"],
            "fx_control": probe["comparison"],
            "fx_source": "https://www.safe.gov.cn/safe/rmbhlzjj/index.html",
            "fx_unit": "每百美元除以100，人民币元/美元。仅供人工对照。",
            "historical_acceptances": 0,
        },
        "filing": {
            "directory": filing["index"],
            "receipt": filing["receipt"],
            "identity": filing["fields"],
            "official_index_checked_on": "2026-12-17",
            "bytes_difference": filing["index_size_difference"],
            "status": "VERSION_REVIEW_REQUIRED",
            "published_at": None,
            "next": "同一提交编号查正文、修订和公开时刻。目录长度差异不能凭脚本推断同版。",
            "fair_access": "https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data",
            "limits": "公开接口须如实申明请求方，遵守总频率每秒最多10次。未提交自动请求。",
        },
    }


def audit(*, probe=False):
    storage_check("2026-12-17T00:00:00+08:00")
    pinned = [baseline._pinned(ROOT.parent / k, v) for k, v in SOURCE_HASHES.items()]
    snapshot, previous, old, comparison = pinned
    baseline_data = baseline._pinned(baseline.BASELINE, baseline.EXPECTED)["funds"][CODE]
    owner = digest(baseline._pinned(baseline.LOCAL / "automation-owner/account.json", None, 4096)["owner_user_id"])
    scope = baseline.index.Scope(owner, CODE, "source-audit-20261217", CUTOFF)
    at = now()
    reader = baseline.AccountReaders(baseline.LOCAL, clock=lambda: at)
    _require(
        baseline_data["cutoff"] == CUTOFF
        and baseline_data["account"]["positive"]
        and reader.positions(scope)["positive"],
        "SOURCE_AUDIT_POSITION_CHANGED",
    )
    with baseline.get_nav_sample_storage_engine().begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.exec_driver_sql("SET LOCAL statement_timeout='3s'")
        sources = baseline.ReadySources(conn, budget=baseline._no_fetch, clock=lambda: at)
        current = baseline._overseas(sources, scope, at)
    permission = permissions(current, snapshot["overseas"])
    history = inspect_history()
    _require(history["by_field"] == previous["by_field"], "HISTORICAL_KEY_CHANGE")
    market = market_checks(history, old, comparison)
    rating = snapshot["ratings"][CODE]
    valuation = quarters(rating["calendar_review"]["weekend_dates"])
    treasury = review_treasury(probe=probe)
    return dict(
        fund_code=CODE,
        mode="SOURCE_QUALIFICATION_ONLY",
        checked_at=at.isoformat(),
        scope_sha256=SOURCE_HASHES,
        access=permission,
        market=market,
        quarters=valuation,
        rating_gaps=rating["missing_days"],
        treasury=treasury,
        production_writes=0,
        production_accepted=0,
        original_probe_requests=treasury["market_requests"],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-treasury", action="store_true", help="只在共享原件缺失时检查一个财政部月份")
    print(json.dumps(audit(probe=parser.parse_args().probe_treasury), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
