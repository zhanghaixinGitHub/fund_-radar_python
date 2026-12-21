"""阶段 3 的逐字段交接。一个旧键始终占一行，复合项另列依赖，不能由来源样例生成业务结论。"""

from collections import Counter
from datetime import datetime

from app.commands.fund_daily_f01_inventory import OLD, OUTPUTS, enriched
from app.services.direction_1d_protocol import digest
from app.services.fund_stage3_terms import require

CODES = {"002112": 57, "008888": 111, "017437": 35}
TS = "TUSHARE_PRO_FUND"
DB = "DBFUND_OFFICIAL_NAV"
# 同一个接口可以服务多项资料，字段、授权时点及用法仍须分别判断。
API_USE = {
    "daily": ("境内股票", "交易所收盘及停复牌披露", "指定股票周末空表，不能据此判定停牌"),
    "daily_basic": ("境内股票", "交易所交易统计", "缺换手字段或错复权口径不得推算"),
    "fund_daily": ("场内基金", "交易所基金行情", "场内收盘价不能替代基金份额净值"),
    "fund_share": ("场内基金", "基金管理人份额变动披露", "份额与申购额不等价，核单位和拆分"),
    "fund_nav": ("内地基金份额", "对应基金公司净值公告", "境外估值日与公告日错位，空档不得前填"),
    "fund_div": ("内地基金份额", "管理人分红实施公告", "空表不算零，核派息状态和每份金额"),
    "fund_basic": ("内地基金", "管理人产品概要", "主代码不得替代 C 类份额"),
    "fund_manager": ("内地基金", "管理人任职变动公告", "非日期占位不得推为仍在任或离任"),
    "fund_company": ("境内管理人", "法定披露管理人名单", "名称变更、重复或截断均须重核"),
    "index_basic": ("境内指数", "指数编制方目录", "代码后缀与市场及指数全称必须同时相符"),
    "index_classify": ("申万行业", "分类规则原文", "版本切换前后不得串用"),
    "index_daily": ("境内指数", "中证或国证官方同口径数据", "代码错配、晚收和展示精度须分别检查"),
    "index_weight": ("境内指数成份", "编制方调整公告", "调样日需核有效期和完整分页"),
}


def api_cards(first, second, cross, previous):
    grant = first["grants"][TS]
    require(set(first["apis"]) == set(API_USE) == set(grant["apis"]) == set(previous["interfaces"]), "API_COVERAGE")
    require(
        grant["status"] == "REGISTERED"
        and grant["version"] == cross["grant_version"]
        and second["grants"] == first["grants"]
        and grant["rate_per_minute"] > 0
        and grant["retention_days"] > 0,
        "GRANT_CHANGED",
    )
    rows = {}
    for name, (market, fallback, boundary) in API_USE.items():
        source = first["apis"][name]
        ids = source["sample_ids"]
        require(ids and len(ids) == len(set(ids)), "API_SAMPLE_MISSING")
        old = previous["interfaces"][name]
        samples = [first["samples"][key] for key in ids]
        for sample in samples:
            require(
                sample["api"] == name
                and sample["grant_version"] == grant["version"]
                and set(sample["fields"].split(",")) == set(old["fields"])
                and datetime.fromisoformat(grant["verified_at"])
                <= datetime.fromisoformat(sample["started_at"])
                <= datetime.fromisoformat(sample["received_at"]),
                "API_SCOPE",
            )
        ok = [row for row in samples if row["status"] == "SAMPLE"]
        times = [*old["sample_success"], *[row["received_at"] for row in ok]]
        require(Counter(row["status"] for row in samples) == source["counts"], "API_STATUS")
        usual = {"index_daily": "供应商通常约18时，部分次日下午", "fund_nav": "供应商注明20时30分更新"}.get(
            name, source["normal_window"]
        )
        rows[name] = dict(
            primary=previous["endpoint"],
            market=market,
            fallback=fallback,
            grant=TS,
            permission_version=grant["version"],
            fields=old["fields"],
            unit=old["unit"],
            zone="Asia/Shanghai",
            first_success=min(times, default=None),
            last_success=max(times, default=None),
            successful_dates=sorted({d for row in ok for d in row.get("dates", ())}),
            samples=ids,
            current=source["counts"],
            earlier=old["refs"],
            pages=old["pages"],
            boundary=boundary,
            boundary_test=old["boundary"],
            usual=usual,
            latest_guaranteed=None,
            decision="REGISTERED_SAMPLE" if ok else "PROGRAM_REVIEW",
            retest="下一获准批次按基金、查询区间及版本验权。未核同版公开、实收和留存条件不入正式资料。",
        )
    return rows


def index_mapping(first, second, cross):
    """只输出可供接入的代码对照。不同来源的精度容差不自动下放给发布判断。"""
    business, vendor = "000171.SH", "000171.CSI"
    found = second["samples"]["index_basic/" + vendor]
    bar = second["samples"]["index_daily/" + vendor]
    detail = cross["index_000171"]
    require(
        first["samples"]["index_daily/" + business]["status"] == "EMPTY"
        and second["samples"]["index_basic/" + business]["status"] == "EMPTY"
        and found["params"] == {"ts_code": vendor, "market": "CSI"}
        and found["exact_market"]
        and found["exact_fullname"]
        and bar["params"]["ts_code"] == vendor
        and bar["status"] == "SAMPLE"
        and detail["strict_index_parser"] is True,
        "INDEX_MAPPING",
    )
    require(set(detail["checks"]) == {"close", "pre_close", "pct_chg"}, "INDEX_COLUMNS")
    checks = detail["checks"].values()
    if all(x["identical"] for x in checks):
        decision = "MATCH"
    elif all(x["within_half_last_digit"] for x in checks):
        decision = "ROUNDING_REVIEW"
    else:
        decision = "CONFLICT"
    require(detail["status"] == decision, "INDEX_COMPARISON")
    return dict(
        fund_code="002112",
        business_key="CLOSE:" + business,
        vendor_code=vendor,
        market="CSI",
        comparison=decision,
        independent_sources=1,
        production_mapping=False,
        approved=False,
        next="保留原业务键，供应商请求和原始回包保留 CSI 代码。核转换规则、版本及收取窗口后再接入。",
    )


def check_candidates(rows, other, inventory):
    result = {}
    require(len(rows) == 109 and len(other) == 94, "CANDIDATE_COUNT")
    require(
        Counter(r["kind"] for r in rows) == {"QUOTE": 100, "REPORT": 3, "CALENDAR": 2, "ACCOUNT": 4}, "CANDIDATE_SCOPE"
    )
    for group, reused in ((rows, True), (other, False)):
        for r in group:
            n = r["ordinal"]
            require(
                type(n) is int and 1 <= n <= 203 and n not in result and r["accepted"] is False, "CANDIDATE_ORDINAL"
            )
            original = inventory["rows"][n - 1]
            require(
                all(original[k] == r[k] for k in ("fund_code", "field", "required_date", "old_status"))
                and (r["old_status"] == "REUSED_VERIFIED") == reused
                and r["reason"]
                and len(r["receipt_id"]) == 64,
                "CANDIDATE_IDENTITY",
            )
            result[n] = r
    require(len({r["receipt_id"] for r in result.values()}) == 203, "CANDIDATE_RECEIPT")
    return result


def paths(code, field, routes):
    """依赖是本次调查的取件路径，不能替代业务入口逐项验权。"""
    refs = []
    for route in routes:
        fixed = {
            "S01": ["manager", "fund_basic", "fund_company", "fund_manager", "disclosures"],
            "S02": ["notices"],
            "S03": ["calendar"],
            "S04": ["us:FX"],
            "S06": ["us:CLOSE", "us:US_EXCHANGE"] if code == "017437" else ["daily", "daily_basic"],
            "S07": ["us:CLOSE"],
            "S08": ["fund_daily", "fund_share", "fund_nav", "disclosures"],
            "S09": ["disclosures", "notices"],
            "S10": ["policy"],
            "S11": ["us:US_DISCLOSED_REPORT"] if code == "017437" else ["disclosures", "index_classify"],
            "S12": ["research"],
            "S13": ["fund_share", "flows"],
            "S14": ["discussion"],
            "C01": ["fund_nav", "fund_div", "benchmark", "peers"],
            "C02": ["disclosures", "fund_manager"],
            "C03": ["manager", "notices"],
            "C04": ["disclosures", "portfolio"],
            "C05": ["us:FX", "us:US_EXCHANGE", "us:US_VALUATION_RULE", "us:CLOSE"],
            "C06": ["fund_nav", "peers"],
            "C07": ["disclosures", "daily"],
            "C08": ["us:OVERSEAS_NAV", "fund_div", "benchmark", "us:FX", "us:CLOSE"],
            "C09": ["manager", "portfolio", "disclosures"],
            "H01": ["fund_nav", "fund_div", "maturity"],
            "J01": ["frozen"],
            "J02": ["readback"],
            "J03": ["ledger"],
            "J04": ["ledger", "notices", "terms"],
            "J05": ["portfolio", "notices"],
        }
        if route == "S05":
            if field == "CLOSE:159995.SZ":
                refs += ["fund_daily", "fund_share", "fund_nav"]
            elif field == "CLOSE:CBA00203" or field == "analysis_bonds":
                refs += ["bond"]
            else:
                refs += ["index_daily", "index_basic"]
        else:
            refs.extend(fixed[route])
    if code == "017437" and "calendar" in refs:
        refs += ["us:VALUATION_CALENDAR", "us:US_VALUATION_RULE", "us:US_EXCHANGE"]
    if code == "017437" and ("benchmark" in refs or field == "analysis_macro"):
        refs += ["us:FX", "us:CLOSE", "us:US_REAL_YIELD"] if field == "analysis_macro" else ["us:FX", "us:CLOSE"]
    if field in {"analysis_breadth", "analysis_risk", "analysis_flows"}:
        refs += ["index_weight", "index_daily"]
    if field in {"analysis_bonds", "analysis_allocation", "analysis_contribution", "analysis_concentration"}:
        refs += ["portfolio"]
    if field == "CLOSE:000171.SH":
        refs += ["index_mapping"]
    if "benchmark" in refs:
        refs += {
            "002112": ["bond", "index_daily", "deposit"],
            "008888": ["index_daily", "deposit"],
            "017437": ["deposit"],
        }[code]
    return list(dict.fromkeys(refs))


def review_state(item, candidate, topic):
    code, field, _ = item["key"]
    issue = item["reference"]
    _, reason, trigger = item["review"]
    if topic:
        if issue == "OPTIONAL":
            return "OPTIONAL_ONLY", "辅助观察", reason, trigger
        if field == "analysis_macro":
            return (
                "DEVELOPMENT_REQUIRED",
                "取数与计算",
                "财政部实际利率可取，需登记和截点验证。汇率另核。",
                item["next_step"],
            )
        if code == "017437":
            return "ACCESS_UNCONFIRMED", "境外来源", "未匹配行情、财报或跨市规则的生产权限。", item["next_step"]
        return "DEPENDENCIES", "专项分析", reason, item["next_step"]
    if issue == "INDEX_SAMPLE_ONLY":
        return (
            "DEVELOPMENT_REQUIRED",
            "代码映射",
            "业务键 .SH 查询空，供应商 .CSI 全称及市场匹配。两版日线仍有精度差异，旧日无早期回执。",
            "接入显式映射、核定转换规则，再验证新窗口内的实际收取。",
        )
    if field == "NOTICES":
        return (
            "SCOPE_REVIEW",
            "公告核验",
            "原目录命中且正文可读，转载证券列表不含本份额。缺管理人适用性和完整修订证明。",
            "核本份额条款或受影响证券，遇新版重新核对。",
        )
    if candidate["old_status"] == "REUSED_VERIFIED":
        return candidate["status"], "原件与版本", candidate["reason"], candidate["next_check"]
    if issue == "RATING_INPUTS":
        return ("DEPENDENCIES", "评分输入及计算", item["raw"] + "。" + item["dependency"], item["next_step"])
    if code == "017437" and (
        field.startswith("CLOSE:")
        or field in {"FX", "VALUATION_CALENDAR", "prediction_overseas_alignment", "prediction_exposure"}
    ):
        return "ACCESS_UNCONFIRMED", "境外来源", "原轮旧汇总不能证明该项授权、版本、收盘和公开时刻。", item["next_step"]
    if issue in {"BOND", "ACCESS_REQUIRED"}:
        return "ACCESS_UNCONFIRMED" if issue == "BOND" else "ACCESS_REQUIRED", "来源权限", reason, item["next_step"]
    if issue == "NOT_PUBLISHED":
        return "NOT_PUBLISHED", "到期核对", reason, trigger
    states = {
        "INTERNAL": ("ACCOUNT_VERSION_REVIEW", "同账户版本"),
        "HORIZON_REVIEW": ("DEPENDENCIES", "冻结与交接"),
        "DEPENDENCY": ("DEPENDENCIES", "结果读回"),
        "EXPOSURE": ("DEPENDENCIES", "持仓计算"),
        "ADVICE": ("DEPENDENCIES", "建议分析"),
        "EVENTS": ("ORIGINAL_REQUIRED", "事件原件"),
        "DIRECTORY": ("ORIGINAL_REQUIRED", "原文核对"),
        "TARGET": ("TIMING_UNPROVEN", "目标基金"),
        "TRANSFER_PENDING": ("TIMING_UNPROVEN", "跨基金复用"),
        "CHANNEL": ("SCOPE_REVIEW", "交易条件"),
        "CROSS_MARKET_PENDING": ("SCOPE_REVIEW", "估值日历"),
        "MATURITY": ("DEPENDENCIES", "到期归档"),
        "REVIEW_PACKET": ("ORIGINAL_REQUIRED", "旧轮汇总"),
    }
    require(issue in states, "UNCLASSIFIED_FIELD_" + issue)
    return *states[issue], reason, item["next_step"]


def responsibility(status, sources, routes):
    """来源能力、旧轮证据和当前业务通过是三个不同的问题。样本只证明所查接口。"""
    if status == "DEVELOPMENT_REQUIRED":
        return "PROGRAM_DEFECT", "采集程序维护"
    if status in {"ACCESS_REQUIRED", "ACCESS_UNCONFIRMED"}:
        return status, "来源授权核验"
    if status == "NOT_PUBLISHED":
        return status, "到期核对"
    if status == "OPTIONAL_ONLY":
        return status, "风险观察"
    if "ledger" in sources:
        return "ACCOUNT_REVIEW", "账户与交易条件核对"
    if any(r.startswith(("J", "H")) for r in routes):
        return "INTERNAL_DEPENDENCY", "分析发布与读回"
    if any(r.startswith("C") for r in routes):
        return "COMPOSITE_REVIEW", "评分与专项计算"
    if all(source in API_USE and source != "fund_manager" for source in sources):
        return "REGISTERED_INTERFACE_SAMPLE", "行情采集与时间核对"
    return "ORIGINAL_REVIEW", "披露原件核对"


def reconcile(inventory, table, ratings, candidates):
    require(
        table["inventory_hash"] == digest(inventory) == ratings["inventory_digest"]
        and table["original_counts"] == CODES
        and tuple(table["outputs"]) == OUTPUTS,
        "INVENTORY_CHANGED",
    )
    prior = check_candidates(candidates["rows"], candidates["other_rows"], inventory)
    rows, seen = [], set()
    for topic, group in ((False, "rows"), (True, "separate_topics")):
        for n, original in enumerate(inventory[group], 1):
            item = enriched(table, inventory, ratings, n, topic=topic)
            code, field, day = key = tuple(item["key"])
            candidate = None if topic else prior[n]
            require(key not in seen and item["next_step"] and item["level"] in {"A", "B", "C", "到期 A"}, "ROW_KEY")
            seen.add(key)
            routes = original["routes"] if topic else [original["route"]]
            status, step, reason, trigger = review_state(item, candidate, topic)
            require(reason and trigger and set(item["effects"]) == set(OUTPUTS), "MISSING_DISPOSITION")
            require(all(len(v["proposed_sources"]) == 2 for v in item["route_details"]), "PRIMARY_AND_BACKUP")
            sources = paths(code, field, routes)
            require(bool(sources), "NO_SOURCE")
            ability, owner = responsibility(status, sources, routes)
            # 合同、交易日、额度、旧结论分别保留，不能凭当前接口正常反推历史缺项已补齐。
            row = dict(
                key=list(key),
                ordinal=n,
                group=group,
                previous=item["previous"],
                level=item["level"],
                tasks=routes,
                sources=sources,
                stage=step,
                finding=status,
                reason=reason,
                trigger=trigger,
                ability=ability,
                responsible=owner,
                action=trigger
                if candidate
                and candidate["old_status"] == "REUSED_VERIFIED"
                or status == "DEVELOPMENT_REQUIRED"
                or field == "NOTICES"
                else item["next_step"],
                effects=table["effects"].index(list(item["effects"].values())),
                receipt=candidate["receipt_id"] if candidate else item["receipt"],
                original_evidence=item["evidence"],
                old_issue=item["reference"],
                accepted=False,
            )
            rows.append(row)
    require(
        Counter(r["previous"] for r in rows) == {**OLD, "新增": 13}
        and Counter(r["key"][0] for r in rows if r["group"] == "rows") == CODES
        and Counter(r["key"][0] for r in rows if r["group"] != "rows") == {"002112": 4, "008888": 4, "017437": 5}
        and sum(r["finding"] == "OPTIONAL_ONLY" for r in rows) == 1,
        "ROW_COUNTS",
    )
    return rows


def missing_inputs(funds):
    """真实预检中的每个缺项独立保留。分红空表不放行，官网组合与研究对照不得互填。"""
    groups = {
        "contracts": (
            "contract share_terms annual_operation_fee redemption_365 purchase_fee",
            "管理人有效公告、招募书及 C 类费率",
            "核各期生效日、渠道、持有期和税费。",
        ),
        "portfolio": (
            "cash holdings issuer_exposure last_trade restricted_assets turnover flows noncash_denominator",
            "同版本定期报告与持仓变动",
            "核报告期、组合覆盖率、分母和限制资产。披露日后才可用。",
        ),
        "management": (
            "governance manager_duties manager_history strategy report",
            "管理人公告与法定披露平台",
            "按人、职务和任职有效期核原文，不沿用占位日期。",
        ),
        "peers": (
            "peer_group peer_benchmarks peer_eligibility peer_holdings theme_group nasdaq_eligibility",
            "冻结比较组和同期成员档案",
            "按当时资格、版本及适用份额重建，禁止以当前成份回填。",
        ),
        "domestic": (
            "equity_index benchmark_terms_history bond_index cash_rate official_benchmark",
            "合同与发布方同口径序列",
            "按 contracts 对应的分段和缺日先验权，再核原件、交易日和前收。",
        ),
        "us": (
            "cny_fixing cross_market_calendar ndx",
            "逐市场公告、授权中间价及纳指 100",
            "核市场日到估值日映射、汇率方向及同版公开和实收时刻。",
        ),
        "events": ("conversion target_159995", "交易所或管理人实施公告", "分别核换股生效及目标 ETF 净值、份额、收盘。"),
        "dividend": (
            "dividend:012630 dividend:012970",
            "登记分红接口和同类管理人实施公告",
            "核全区间、同份额、除息日和每份金额，空表不能推断无分红。",
        ),
    }
    specs = {field: (k, title, step) for k, (keys, title, step) in groups.items() for field in keys.split()}
    fallback = {
        "contracts": ["manager", "notices", "disclosures"],
        "portfolio": ["portfolio", "disclosures"],
        "management": ["disclosures", "fund_manager"],
        "peers": ["peers", "manager", "disclosures"],
        "dividend": ["fund_div", "notices"],
    }
    specific = {
        "equity_index": ["index_mapping", "index_basic", "index_daily"],
        "benchmark_terms_history": ["manager", "benchmark"],
        "bond_index": ["bond", "benchmark"],
        "cash_rate": ["deposit", "benchmark"],
        "official_benchmark": ["benchmark", "manager"],
        "cny_fixing": ["us:FX", "us:US_VALUATION_RULE"],
        "ndx": ["us:CLOSE", "us:US_EXCHANGE"],
        "conversion": ["disclosures", "notices"],
        "target_159995": ["fund_daily", "fund_nav", "fund_share", "disclosures"],
        "cross_market_calendar": ["us:US_EXCHANGE", "us:VALUATION_CALENDAR", "us:US_VALUATION_RULE"],
    }
    result = {}
    for code in CODES:
        account = funds[code]["account"]
        require(account["positive"] and account["rating_month"] == "2026-11", "ACCOUNT_MONTH")
        fields = account["missing_inputs"]
        require(len(fields) == len(set(fields)) and set(fields) <= specs.keys(), "MISSING_INPUT_UNKNOWN")
        require(set(account["missing_dates"]) <= set(fields), "ORPHAN_MISSING_DATES")
        result[code] = {
            field: dict(
                sources=specific.get(field) or fallback[specs[field][0]],
                month=account["rating_month"],
                group=specs[field][0],
                source=specs[field][1],
                trigger=specs[field][2],
                dates=account["missing_dates"].get(field),
                resolved=False,
            )
            for field in fields
        }
    return result
