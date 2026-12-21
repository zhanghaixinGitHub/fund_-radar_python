"""008888 月评的风险披露和风险排名分开核。此处只安排依赖，正式签收须再重放原件。"""

from decimal import Decimal

from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as documents
from app.services import fund_rating_adjusted_return as returns
from app.services.direction_1d_protocol import digest

FIELD = "rating_risk"
DEPENDENCIES = ("nav", "adjusted_return", "theme_group", "peer_benchmarks")


def _fund_window(proof, dates):
    """复用按本份额复权净值逐日计算的三年窗口。收益排名分和价格指数回撤均不参与。"""
    window = proof["result"]["windows"]["three_year"]
    value = Decimal(window["max_drawdown_pct"])
    peak, trough = window["peak_date"], window["trough_date"]
    if not (proof["source"] == history.TS and proof["field"] == "fund_nav.adj_nav"
            and window["start"] == dates[0] == history.START and window["end"] == dates[-1]
            and window["sessions"] == len(dates) and window["observations"] == len(dates) - 1
            and value.is_finite() and 0 <= value < 100):
        return None
    if value and not (peak in dates and trough in dates and peak < trough):
        return None
    if not value and (peak is not None or trough is not None):
        return None
    return dict(actual_drawdown_pct=window["max_drawdown_pct"], peak_date=peak, trough_date=trough,
                start=window["start"], end=window["end"], sessions=window["sessions"])


def _review(checks, dates):
    theme, comparison = checks["theme_group"], checks["peer_benchmarks"]
    cohort, proof = checks["peer_eligibility"], checks["adjusted_return"]
    # 只处理原来冻结的 12 只产品、6 组指数。目录中的指数号不能证明其现金计提条款相同。
    if not (theme["status"] == "CHECKED" and theme["source"] == documents.SOURCE and theme["review"] == []
            and theme["members"] == list(documents.GROUP) and theme["days"] == len(dates)
            and theme["receipt"] and theme["receipt"] == cohort["receipt"]
            and theme["grant"] and theme["grant"] == proof["grant"]
            and theme["as_of"] == comparison["as_of"] == history.AS_OF
            and theme["frozen"] == comparison["references"] == documents.exposure.MONTHLY
            and comparison["benchmark_ids"] == list(documents.INDEXES)
            and comparison["source"] == "CHIP_DISCLOSURE" and comparison["status"] == "REVIEW_REQUIRED"):
        return None
    window = _fund_window(proof, dates)
    if window is None:
        return None
    return dict(status="COMPOSITE_SERIES_REQUIRED", **window, theme_members=list(documents.GROUP),
                benchmark_ids=list(documents.INDEXES), ranking_verified=False, score=None, published=False,
                version=digest([proof, theme, comparison]))


def adapt(plan, available, dates, peers):
    """仅拆开已核的净值和待核的合同组合基准。旧轮、变版和无回执时不改原有条件。"""
    maintenance = plan["maintenance"]
    if (plan["fund_code"] != history.CODE or plan["as_of"] != history.AS_OF
            or maintenance.get("return_basis") != "REPLAY_ADJUSTED_NAV"
            or available.get("theme_group") is not True or available.get("peer_benchmarks") is True
            or "peer_benchmarks" not in plan["missing"]):
        return
    checks = maintenance["checks"]
    try:
        if not returns.applicable(checks["adjusted_return"], peers, dates, available):
            return
        review = _review(checks, dates)
    except (KeyError, TypeError, ArithmeticError, AttributeError):
        return
    if review:
        # 本基金 980017 的完整合同组合也在 peer_benchmarks 内。即使六条价格齐全仍保留此项。
        # 不改原始回执、授权状态或总待办。分红事件和计息原件仍由各自的任务核实。
        plan["dependencies"][FIELD] = list(DEPENDENCIES)
        maintenance["risk_review"] = review
