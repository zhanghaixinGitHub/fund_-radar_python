"""阶段 3，按原件核对合同分段、利率和华夏官网缺日。只生成需求，不改月评事实。"""

from datetime import date, datetime

from app.commands.fund_daily_source_audit import _review
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_source import RawArchive
from app.services.fund_ready_account_chip import OFFICIAL, _index_days, _official

CUTOVER = "2026-11-30"
PBC = "https://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125440/125838/125885/125896/"
ISSUERS = {
    "002112": "https://www.dbfund.com.cn/products/hunhe/002112/index.html",
    "008888": "https://m.chinaamc.com/fund/008888/index.shtml",
    "017437": "https://www.fsfund.com/fund/017437/fundDetail.shtml",
}
CHANGE = "https://www.howbuy.com/fund/info/dtl/0219125661938.htm"
BOND = "https://valuation.chinabond.com.cn/cbweb-mn/indices/single_index_query?locale=zh_CN"
CNI = "https://www.cnindex.com.cn/zh_services/data_licensing/index.html?act_menu=4&act_service=3"


def require(ok, reason):
    if not ok:
        raise ValueError("STAGE3_" + reason)


def period_plan(days, index_dates, official_dates):
    """新基准第一天收益还需要前一交易日点位。合同需要和独立研究观察不能混算。"""
    require(days == sorted(set(days)) and all(str(date.fromisoformat(d)) == d for d in days), "CALENDAR")
    require(CUTOVER in days and days.index(CUTOVER) >= 1, "CUTOVER")
    require(len(index_dates) == len(set(index_dates)) and set(index_dates) <= set(days), "INDEX_DATES")
    require(len(official_dates) == len(set(official_dates)), "DUPLICATE_BENCHMARK")
    old = [day for day in days if day < CUTOVER]
    new = [day for day in days if day >= CUTOVER]
    gap = sorted(set(days) - set(official_dates))
    return {
        "002112": {
            "manager": ISSUERS["002112"],
            "change_notice": CHANGE,
            "item": 4,
            "effective": CUTOVER,
            "term_deposit_after_tax": {
                "first": old[0],
                "last": old[-1],
                "sessions": len(old),
                "dates_hash": digest(old),
                "tenor": "1Y",
            },
            "new_returns": new,
            "levels_required": [old[-1], *new],
            "weights_pct": {"000171.SH": 85, "CBA00203": 15},
            "basis_check": "旧段核一年期银行定存税后口径。新段核战略新兴产业成份和中债综合全价总值，"
            "前收只作收益起点。首日衔接算法仍需管理人确认，原独立研究对照不删。",
        },
        "008888": {
            "manager": ISSUERS["008888"],
            "official": OFFICIAL,
            "weights_pct": {"980017.SZ": 95, "demand_after_tax": 5},
            "sessions": len(days),
            "index_present": len(index_dates),
            "official_present": len(days) - len(gap),
            "official_missing": gap,
            "index_missing": sorted(set(days) - set(index_dates)),
            "missing_also_without_index": sorted(set(gap) - set(index_dates)),
            "basis_check": "官网组合基准与裸指数分开。按日期交集列缺，不插值，不将试算转为实测。",
        },
        "017437": {
            "manager": ISSUERS["017437"],
            "weights_pct": {"currency_adjusted_NDX": 90, "demand_after_tax": 10},
            "basis_check": "美元收盘、人民币汇率、估值日和计提日分别核实。美债实际利率不参与人民币存款计提。",
        },
    }


def rates(table, directory):
    table, directory = ("".join(v.split()) for v in (table, directory))
    title = "金融机构人民币存款基准利率调整表（2015年10月24日）"
    require(
        title in directory and title in table and "单位：年利率%" in table and "2015年8月26日2015年10月24日" in table,
        "RATE_VERSION",
    )
    require("一、活期存款0.350.35" in table and "半年1.551.30一年1.751.50二年" in table, "RATE_COLUMNS")
    return {
        "published_on": "2015-10-24",
        "annual_pct": {"demand": "0.35", "term_1y": "1.50"},
        "basis": "金融机构人民币存款基准利率，仅供口径核对",
        "production_usable": False,
        "unresolved": [
            "管理人指定利率来源及历次变更",
            "适用税后口径",
            "计提天数及节假日顺延",
            "同版收取、自动调用、研究及保存许可",
        ],
        "alternative": "可优先取管理人同口径完整业绩比较基准。不能混用商业银行挂牌利率或默认税率。",
    }


def inspect_terms(baseline, live, bond):
    sessions, _ = calendar()
    days = [str(day) for day in sessions if "2023-11-30" <= str(day) <= CUTOVER]
    require(len(days) == 726 and days[-2:] == ["2026-11-27", CUTOVER], "MONTHLY_SCOPE")
    inputs = _review("008888")
    perf = inputs["performance"]
    require(
        perf["fund_code"] == "008888" and perf["share_class"] == "C" and perf["as_of_date"] == CUTOVER, "WRONG_SHARE"
    )
    keys = {name: perf[name + "_ref"] for name in ("cash_rate", "cash_rate_directory", "index", "official_benchmark")}
    refs = {v: perf["sources"][v] for v in keys.values()}
    require(all(inputs["sources"][k] == v for k, v in refs.items()), "WRONG_ARCHIVE")
    archive = RawArchive(dict(perf, sources=refs), archive_root())
    require(
        archive.original(keys["cash_rate"])["url"] == PBC + "2968995/index.html"
        and archive.original(keys["cash_rate_directory"])["url"] == PBC + "index.html",
        "RATE_PROVIDER",
    )
    cash = rates(archive.body(keys["cash_rate"]), archive.body(keys["cash_rate_directory"]))
    index_days = _index_days(archive, keys["index"], days)
    official = _official(archive, keys["official_benchmark"])
    plan = period_plan(days, index_days, list(official))
    require(
        plan["008888"]["official_missing"] == baseline["ratings"]["008888"]["benchmark_dates_to_check"]
        and len(index_days) == 726
        and len(plan["008888"]["official_missing"]) == 38,
        "COVERAGE_CHANGED",
    )
    old = live["originals"]["002112_old_contract"]
    require(old["term_found"] and old == baseline["originals"]["002112_old_contract"], "OLD_CONTRACT")
    plan["002112"]["original"] = old
    require(
        bond["field"] == "CLOSE:CBA00203"
        and len(set(bond["identities"])) == 2
        and bond["official_mapping_verified"] is False,
        "BOND_IDS",
    )
    plan["002112"]["bond"] = {
        **bond,
        "rights_url": BOND,
        "use": "NO_GRANT_OR_CONFIRMED_MAPPING",
        "next": "核清中债内部编号、全价总值字段及基准用途书面许可，再取两日点位。",
    }
    plan["008888"].update(
        latest_observed=max(official),
        license_info=CNI,
        prior_grant_verified=False,
        next_check="管理人提供含缺日的同口径版本并核准使用后，按日期和更正记录查变。",
    )
    proof = {
        name: {"url": refs[key]["url"], "sha256": key, "received_at": refs[key]["acquired_at"]}
        for name, key in keys.items()
    }
    prior = datetime.fromisoformat(proof["index"]["received_at"])
    checked = datetime.fromisoformat(live["index_daily"]["valid_from"])
    require(prior < checked, "GRANT_TIMING_CHANGED")
    return {
        "contracts": plan,
        "proofs": proof,
        "pbc": cash,
        "cash_overlap": live["cash_rate_review"],
        "index_grant_verified_at": checked.isoformat(),
        "coverage_only": True,
        "production_accepted": 0,
    }
