"""008888 本地复算月评的可验证部分。与正式评分的授权、分红及发布验收分开。"""

from datetime import timedelta
from decimal import Decimal

from app.services import fund_008888_history as history
from app.services import fund_rating_adjusted_return as returns
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require, stamp
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import _session


def _curves(session, scope, cutoff, item):
    grant = history._grant_info(session)
    require(scope.owner_hash == digest(history.owner_id()) and grant and "fund_nav" in grant.apis
            and grant.verified <= cutoff < history.NEXT_MONTH, "NAV_SCOPE")
    days = history._calendar()
    previous = history._old(item["r5_inputs"], cutoff, days)
    saved = history._saved(session, cutoff)
    levels, receipts = {}, {}
    for code in returns.GROUP:
        table, proof = history._read_back(grant, code, "fund_nav", cutoff)
        received = stamp(proof["received_at"])
        require(grant.verified <= received <= cutoff and now() < received + timedelta(days=grant.retention),
                "NAV_RETENTION")
        eligible, conflicts = history._compare(table, previous[code], saved if code == history.CODE else {},
                                               days, cutoff)
        require(not conflicts and eligible == days, "NAV_CONFLICT_OR_GAP")
        levels[code] = returns._series(code, days, table, cutoff)
        receipts[code] = proof["receipt"]
    return returns._calculate(levels, days), receipts


def analyze(directory, cutoff, as_of):
    scope = scope_of(read(directory / "run.json"))
    require(scope.fund_code == history.CODE and stamp(scope.cutoff) == cutoff <= as_of < history.NEXT_MONTH,
            "NAV_MONTH")
    item = history._inputs(cutoff)
    with _session() as session:
        result, receipts = _curves(session, scope, cutoff, item)
    year, full = (result["windows"][key] for key in ("one_year", "three_year"))
    brief = dict(month_end=history.AS_OF, days=full["sessions"], one_year_pct=year["return_pct"],
                 three_year_annualized_pct=full["annualized_return_pct"], ranks=result["ranks"],
                 return_score=result["score"], max_drawdown_pct=full["max_drawdown_pct"],
                 peak=full["peak_date"], trough=full["trough_date"])
    return dict(brief=brief, details=result, sources=dict(nav=receipts, month=history.MONTHLY),
                gaps=["最大回撤只属于本份额。分红、合同基准、同类基准和跟踪误差另核。"])


def fees(directory, cutoff, as_of):
    require(cutoff <= as_of < history.NEXT_MONTH, "FEE_MONTH")
    result = history._fees(history._inputs(cutoff), cutoff)
    return dict(brief={k: result[k] for k in ("as_of", "purchase_pct", "redemption_lt_7d_pct",
                "redemption_365_pct", "annual_operating_pct", "fees_exclude_target")},
                details=result, sources={k: result[k] for k in ("version", "supporting", "catalog", "quarterly")},
                gaps=["仅核月评版本。运作费与申赎费分列，实际费用按份额批次、渠道及届时规则复核。"])


def reconcile(directory, cutoff, end, packet, parts):
    original = read(directory / "worker-evidence/008888/derived/rating-check.json")
    current, history_check = original["current"], original["history"]
    benchmark = original["benchmark"]
    require(cutoff <= stamp(original["checked"]) <= end and current["read_back"] is True
            and current["owner_hash"] == scope_of(read(directory / "run.json")).owner_hash
            and history_check["as_of"] == benchmark["as_of"] == packet["rating"]["as_of"]
            and current["fund_code"] == benchmark["fund_code"] == history.CODE
            and stamp(current["published_at"]) <= cutoff and current["value"]["asOfDate"] == history_check["as_of"]
            and Decimal(current["value"]["score"]) == Decimal(packet["rating"]["score"]), "RATING_RECEIPT")
    nav = parts["nav"]
    if "details" in nav:
        require(all(v == history_check["history"][c]["nav"]["receipt"] for c, v in nav["sources"]["nav"].items())
                and Decimal(nav["brief"]["return_score"]) == Decimal(packet["rating"]["dimensions"]["同类收益排名"]),
                "RANK_RECEIPT")
    if "details" in parts["fees"]:
        require(all(history_check["fees"][k] == v for k, v in parts["fees"]["details"].items()), "FEE_VERSION")
    contract = benchmark["official"]
    missing = contract["missing_dates"]
    require(len(set(missing)) == len(missing) == benchmark["sessions"] - contract["observed"]
            and set(missing) <= set(history._calendar()), "BENCHMARK_DATES")
    # 只传达基准缺口。未获许可的曲线及其派生统计一律不供模型使用。
    return dict(as_of=benchmark["as_of"], benchmark_missing=len(missing),
                authorized_days=contract["usable"], coverage_end=contract["latest_observed"],
                dependencies={field: sorted(set(keys) & set(original["gaps"]["missing"]))
                              for field, keys in original["gaps"]["dependencies"].items()},
                receipt=digest(original))
