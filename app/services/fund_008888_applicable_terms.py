"""008888 的 11 月评分工单。按公式拆开计分、随分披露和产品核验，不签发评分凭证。"""

import re

from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as documents
from app.services.direction_1d_protocol import digest

TRADE = ("purchase_fee", "redemption_365")
SEPARATE = ("contract", "share_terms", "annual_operation_fee")
REPORTS = ("report", "target_159995")


def _hash(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) is not None


def _catalog(available, checks, key, members, dates):
    # 目录中的 C 类身份可独立核对。目录没有申赎费，也不能证明实际持仓。
    row, source = checks.get(key, {}), checks.get("fund_history", {})
    cohort = checks.get("peer_eligibility", {})
    adjusted = checks.get("adjusted_return", {})
    if adjusted.get("status") == "CHECKED" and (
            adjusted.get("cohort") != digest(cohort) or adjusted.get("grant") != row.get("grant")):
        return False
    return (available.get(key) is True and row.get("source") == documents.SOURCE
            and row.get("status") == "CHECKED" and row.get("review") == []
            and row.get("as_of") == history.AS_OF and row.get("days") == len(dates)
            and row.get("members") == list(members) and row.get("frozen") == exposure.MONTHLY
            and _hash(row.get("receipt")) and row["receipt"] == cohort.get("receipt")
            and _hash(row.get("grant")) and _hash(row.get("nav_history"))
            and row["grant"] == source.get("grant") and row["nav_history"] == source.get("history"))


def _same_fees(available, checks, missing):
    """两项申赎条款须来自本月同版凭证。未获许可时只能明确待办，不取数。"""
    source = checks.get("fund_history", {})
    if source.get("fees") != "MONTHLY_TERMS_CHECKED" or source.get("summary") != history.SUMMARY:
        return False
    refs = checks.get(TRADE[0], {}).get("references")
    if (not isinstance(refs, dict) or set(refs) != {"product", "prospectus", "catalog", "quarterly"}
            or refs["product"] != history.SUMMARY or not all(_hash(v) for v in refs.values())):
        return False
    versions = dict(version=refs["product"], supporting=refs["prospectus"],
                    catalog=refs["catalog"], quarterly=refs["quarterly"])
    for key in TRADE:
        row = checks.get(key, {})
        local = row.get("local_verification", {})
        if (row.get("source") != documents.SOURCE or row.get("references") != refs
                or local.get("version") != digest([history.AS_OF, key, versions])):
            return False
        permitted = key in source.get("permitted_fields", ())
        if key in missing:
            if (permitted or available.get(key) is True or row.get("status") != "NO_PERMISSION"
                    or local.get("status") != "PARTIAL" or not local.get("remaining")):
                return False
        elif (not permitted or available.get(key) is not True or row.get("status") != "CHECKED"
              or local.get("status") != "CHECKED" or local.get("remaining") != ""):
            return False
    return True


def _combined_book(available, checks):
    # 只有 holdings 自身已核两份同季原件及该用途的两份许可，才能免去集中度工单里的重复报告。
    # 不在产品专项中反向借用这两份许可，也不免除任何主题样本的穿透核查。
    row = checks.get("holdings", {})
    local = row.get("local_verification", {})
    expected = digest(["holdings", exposure.MONTHLY, exposure.REPORT_REFS, exposure.BOOK_REFS, exposure.PEER_REFS])
    return (available.get("holdings") is True and row.get("source") == "CHIP_DISCLOSURE"
            and row.get("as_of") == exposure.END and row.get("version") == expected and row.get("source_count") == 2
            and _hash(row.get("grant")) and row.get("status") == local.get("status") == "CHECKED"
            and _hash(local.get("version")) and local.get("remaining") == "")


def adapt(plan, available, dates, peers):
    """在新规则入口内分离月评依赖。全局缺口、授权检查和验收结果沿用原数据。"""
    if (plan.get("fund_code") != history.CODE or plan.get("as_of") != history.AS_OF
            or tuple(peers) != history.PEERS or list(dates) != history._calendar()
            or "official_month_end" in plan["missing"]):
        return
    maintenance, dependencies = plan["maintenance"], plan["dependencies"]
    checks, missing = maintenance["checks"], set(plan["missing"])
    if checks != available.get("_rating_checks"):
        return
    try:
        identity = ("peer_eligibility" not in missing
                    and _catalog(available, checks, "peer_eligibility", (history.CODE, *peers), dates))
        cost = identity and _same_fees(available, checks, missing)
        book = (not missing.intersection({"holdings", "theme_group"})
                and _catalog(available, checks, "theme_group", documents.GROUP, dates)
                and _combined_book(available, checks))
    except (KeyError, TypeError, ValueError, AttributeError):
        return
    if cost:
        dependencies["rating_cost"] = [k for k in dependencies["rating_cost"] if k not in SEPARATE]
        independent = maintenance.get("independent_checks", [])
        maintenance["independent_checks"] = list(dict.fromkeys([*independent, *SEPARATE]))
    if book:
        dependencies["rating_holdings"] = [k for k in dependencies["rating_holdings"] if k not in REPORTS]

    def summary(key, **details):
        required = dependencies[key]
        return dict(required=list(required), pending=[k for k in required if k in missing], **details)

    maintenance["terms_review"] = dict(
        as_of=history.AS_OF, report_period=exposure.Q3,
        rating_cost=summary("rating_cost", catalog_identity=identity, same_version=cost,
                            score_inputs=list(TRADE), disclosure=["annual_operation_fee"],
                            disclosure_pending="annual_operation_fee" in missing),
        rating_holdings=summary("rating_holdings", combined_reports=book),
        rating_product_detail=summary("rating_product_detail", scored=False))
