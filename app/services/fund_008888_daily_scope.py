"""008888 每日核价范围。最新两份同季披露决定必查证券，旧全量包仅保留历史观察。"""

from datetime import date, datetime
from decimal import Decimal

from app.services import fund_008888_quotes as quotes
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import read
from app.services.fund_pilot_analysis import exposure
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_window_v2 import is_midnight
from app.services.prediction_window_v2 import window as planned_window

FIRST = datetime(2026, 12, 20, 0, 30, tzinfo=ZONE)
CODE, TARGET = "008888", "159995"
INDICES = ("000300.SH", "000905.SH", "980017.SZ")
REVIEW = "基金或目标基金的当期披露、来源或持仓版本变化，保留现有查价范围，复核完整名单后再确认。"
# 仅对已逐项核对过的半年报来源与 75 只股票生效。公司增删或报告换版要重新确认适用性。
HISTORICAL = "643fa177fd169113bce7f496e65806ac53ee0583903b38fea90c0996189bc9c2"


def active(code, window):
    return (code == CODE and is_midnight(window) and bool(window.get("window_open_at"))
            and scheduled_information_cutoff(window, code) >= FIRST)


def _require(value):
    if not value:
        raise ValueError("CHIP_DISCLOSURE_SCOPE")


def trading_day(window, cutoff):
    """净值计划可指向当天。凌晨行情只能取截至截点已收盘的最近交易日。"""
    day = quotes.required_session(cutoff)
    if is_midnight(window):
        plan = planned_window(cutoff)
        _require(all(window[k] == plan[k] for k in ("base_nav_date", "calendar_version", "window_open_at")))
    else:
        _require(window["base_nav_date"] == day)
    _require(date.fromisoformat(day) < cutoff.astimezone(ZONE).date())
    return day


def _verified(entry, cutoff):
    name = entry["name"].replace("-", "").replace(" ", "")
    sources = entry["market_references"]
    _require(name in {"华夏国证半导体芯片ETF联接C", "华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金C"}
             and entry["target_funds"] == [TARGET]
             and sources[quotes.TARGET] == quotes.URL and all(sources.get(s, quotes.URL) == quotes.URL
                                                              for s in INDICES))
    # 原件解析同时校验基金代码、份额、正文、披露日、收件时间、权重和当前最新版本。
    book = quotes.documents.active_book(cutoff)
    if book is None:
        roster = quotes._roster(cutoff)
        portfolio = exposure(CODE, cutoff)
    else:
        roster = quotes._book_roster(book, cutoff)
        portfolio = quotes.documents.as_portfolio(book, cutoff)
    _require(set(roster["reports"]) == set(portfolio["reports"]) == {CODE, TARGET}
             and portfolio["basis"] == "DISCLOSED_ONLY" and not portfolio["weight_missing"]
             and portfolio["target_fund_pct"] and roster["symbols"][0] == quotes.TARGET
             and [row["security"] for row in portfolio["watch"]] == roster["symbols"][1:])
    for code, ref in roster["reports"].items():
        report = portfolio["reports"][code]
        _require(report["id"] == ref["version"] and report["endDate"] == roster["as_of"]
                 and report["publishedDate"] == ref["published_on"] and bool(report["sourceUrl"])
                 and date.fromisoformat(report["endDate"]) <= date.fromisoformat(ref["published_on"]) < cutoff.date()
                 and stamp(ref["received_at"]) <= stamp(cutoff))
    return dict(portfolio, fund_code=CODE, share="C", target=TARGET, as_of=roster["as_of"],
                roster_version=digest(roster))


def freeze(directory, entry, cutoff):
    """同一批只绑定一次。续办出现不同披露时不刷掉原有样本。"""
    path = directory / "fund-profiles.json"
    previous = read(path).get(CODE, {}) if path.is_file() else {}
    if previous.get("market_cutoff") == cutoff.isoformat() and previous.get("market_portfolio"):
        portfolio = previous["market_portfolio"]
    else:
        try:
            portfolio = _verified(entry, cutoff)
        except quotes.INVALID:
            portfolio = dict(fund_code=CODE, basis="REVIEW_REQUIRED", reports={}, watch=[])
    symbols = [*INDICES, quotes.TARGET, *(r["security"] for r in portfolio["watch"])]
    return dict(entry, market_cutoff=cutoff.isoformat(), market_portfolio=portfolio,
                market_references={**dict.fromkeys(symbols, quotes.URL), **entry.get("market_references", {})})


def _same_report(report, frozen, code):
    expected = frozen["reports"][code]
    _require(all(report[k] == expected[k] for k in ("endDate", "publishedDate", "id", "sourceUrl")))
    field = "direct_pct" if code == CODE else "etf_pct"
    watch = {r["security"]: Decimal(str(r[field])) for r in frozen["watch"]}
    holdings = {r["stockCode"]: Decimal(str(r["weightPct"])) for r in report["holdings"]}
    _require(len(report["holdings"]) == len(watch) and holdings == watch)


def _source(material, entry, frozen, code, cutoff):
    _same_report(entry["report"], frozen, code)
    doc, = [row for row in material["documents"] if row["id"] == entry["source_ref"]]
    _require(doc["kind"] == "REPORT" and code in doc["codes"]
             and doc["raw_sha256"] == entry["report"]["id"] and stamp(doc["available_at"]) <= stamp(cutoff)
             and datetime.fromisoformat(doc["available_at"]).astimezone(ZONE).date() >= date.fromisoformat(
                 doc["published_date"])
             and doc["published_date"] == entry["report"]["publishedDate"])


def assess(profile, window, material, item):
    """只在两份最新报告与本轮绑定相符、旧公司清单确属更早报告时移出逐日派工。"""
    cutoff = scheduled_information_cutoff(window, CODE)
    try:
        _require(cutoff >= FIRST and profile["market_cutoff"] == cutoff.isoformat())
        frozen = profile["market_portfolio"]
        _require(frozen == _verified(profile, cutoff))
        watch = {r["security"] for r in frozen["watch"]}
        _require(item.get("fund_code", CODE) == CODE and all(profile["market_references"][s] == quotes.URL
                                                           for s in watch | set(INDICES) | {quotes.TARGET}))
        if item.get("latest_report"):
            _same_report(item["latest_report"], frozen, CODE)
        for row in item.get("target_reports") or []:
            _require(row["target_fund_code"] == TARGET and row["owner_fund_code"] == CODE
                     and row["status"] in {"ORIGINAL_REUSED", "PUBLISHED"}
                     and row["report_id"] == frozen["reports"][TARGET]["id"])
            _same_report(row["report"], frozen, TARGET)
        if not material:
            return set(), False
        _require(material["fund_code"] == CODE and material["exposure_chain"] == [CODE, TARGET])
        manifest = material["source_manifest"]
        direct = manifest["latest_partial_report"]
        _source(material, direct, frozen, CODE, cutoff)
        _source(material, manifest["target_partial_reports"][TARGET], frozen, TARGET, cutoff)
        old = material["report"]
        if old["endDate"] == frozen["as_of"]:
            _same_report(old, frozen, CODE)
            return set(), False
        _require(direct["periods_not_merged"] is True and direct["latest_partial_weights_only"] is True
                 and direct["undisclosed_positions_unknown"] is True and old == direct["previous_full_report"]
                 and date.fromisoformat(old["endDate"]) < date.fromisoformat(frozen["as_of"])
                 and date.fromisoformat(old["publishedDate"]) < cutoff.date())
        historical = {r["code"] for r in material["companies"]}
        _require(len(historical) == len(material["companies"]) and watch <= historical
                 and digest([old, sorted(historical)]) == HISTORICAL)
        # 专门列出的证券和市场参照仍按原规则核实，不以成分股名单推断基金已卖出。
        return historical - watch - set(profile["market_references"]) - set(material.get("market", {})), False
    except quotes.INVALID:
        return set(), True


def recovery(directory, window, material, latest, target_reports):
    """通过整包恢复的入口也读取原轮档案，档案不可核实时不得缩小派工范围。"""
    path = directory / "fund-profiles.json"
    profile = read(path).get(CODE, {}) if path.is_file() else {}
    historical, review = assess(profile, window, material, dict(
        fund_code=CODE, latest_report=latest, target_reports=target_reports))
    return historical, dict(historical_observation_only=sorted(historical), disclosure_scope_review=review,
                            market_cutoff=profile.get("market_cutoff"),
                            guidance=REVIEW if review else guidance(profile))


def guidance(profile):
    portfolio = profile.get("market_portfolio") or {}
    if portfolio.get("basis") != "DISCLOSED_ONLY":
        return REVIEW
    return (f"按 {portfolio['as_of']} 本基金和目标基金披露核价。更早报告的其他公司保留历史观察，"
            "不能据此推断当前持有或已卖出。指数涨跌广度另核当期成分股和截点前行情，不能用披露前十替代。"
            "新披露、更正或两份原件不一致时，重新核实证券范围。")
