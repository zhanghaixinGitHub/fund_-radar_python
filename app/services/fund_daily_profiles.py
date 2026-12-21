"""逐基金补数清单的固定项目、取数来源和当天勾选状态。

每只当前持仓基金长期使用同一份清单。固定项目和来源由基金档案维护，
发现漏项或来源变更时更新档案。清单显示当天的勾选状态和本基金分析规则，不追加往日流水。
任务核实所需日期的数据后才打勾；仍缺数据、来源或日期未核实的项目留空。
"""

import json
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_checklist_dates import (
    KNOWN_AT_CUTOFF,
    MARKET_TIMINGS,
    REVIEW_TIMINGS,
    checklist_clock,
    optional_review_fields,
    public_by_cutoff,
    quote_requirement,
    requirement_timing,
)
from app.services.fund_daily_checklist_view import operation_item, round_appendix
from app.services.fund_daily_refresh import cadence, plan_tasks
from app.services.fund_daily_supplement_history import save_listing
from app.services.fund_daily_topics import active
from app.services.fund_exposure_common import _publish, now, read
from app.services.fund_materials_store import versioned_save
from app.services.fund_supplement_requirements import (
    FX_SOURCE,
    SECTIONS,
    checklist_requirements,
    complete_analysis_rules,
    disclosure_directory,
    nav_sources,
    section_for,
)
from app.services.material_content import source_exists
from app.services.prediction_daily_guidance import (
    CROSS_YEAR_DATE_RULE,
    FUND_SCHEDULE_START,
    scheduled_information_cutoff,
)
from app.services.prediction_window_v2 import is_midnight

TEMPLATES = {
    "domestic": {
        "nav_source": "Tushare fund_nav 的本份额正式净值",
        "nav_fallback": "核对基金管理人或监管披露的本份额同期净值",
        "fx_source": "按本期实际投向核对，境内人民币资产无需换汇",
    },
    "overseas": {
        "nav_source": "Tushare fund_nav 的本份额正式净值",
        "nav_fallback": "所需日期未披露时，仅参考前一个已核实沪深交易日的本份额正式净值",
        "fx_source": "合同指定汇率；缺口保留待办",
    },
}
HORIZONS = ["T1", "T5_V1", "T20_V1", "M6_V1"]
HORIZON_LABELS = {"T1": "一日", "T5_V1": "五日", "T20_V1": "二十日", "M6_V1": "半年"}
CHECKLIST_RULE_HEADING = "## 本基金评分、预测与建议规则"
ANALYSIS_RULE_GUIDANCE = (
    "- 评分先锁定本份额、最近完整评分月和当期正式评分方法。按上方八项清单分别留日期、原件、"
    "计算或核验结果。部分分列明实得分项、原权重覆盖及缺项，取数和方法缺口分别记录。",
    "- 每日预测使用{cutoff}前已公开的信息。每个周期分别写主因、最强反证、对实际持仓的净影响、"
    "持续时间、方向、把握和改判条件。已公开的未来安排按情景评估。"
    "补查后仍缺可能翻转方向的已发生核心事实，保留正式方向缺项，并记录两边条件和实查结果。",
    "- 建议用正式服务核对本人持有偏好。短线优先看五日，均衡看五日和二十日，长线看二十日和半年。"
    "所需方向都偏下时进入减仓判断，否则在资金条件支持时评估持有或暂缓加仓。已确认的风险线、用款、"
    "账本和交易条件优先，条件不足时写清可交付的判断与复查要求。",
)
GENERAL_RATING_RULES = (
    "先用合同、产品资料概要和最新报告核对份额类别、合同基准、真实投向和当前费率，再按该基金类型的正式方法评分。",
    "逐项记录所需日期、来源、计算口径和缺项。已具备正式依据的分项可交部分分，并注明覆盖权重。",
)
GENERAL_PREDICTION_RULES = {
    "T1": "按实际投向查截点前最近已结束且已公开的市场时段。核对主要资产的价格、当天已公开事件以及对净值的影响。",
    "T5_V1": "对比最近几个适用估值日与市场时段，核对价格、资金及本窗口已公开的事件能否持续影响主要持仓。",
    "T20_V1": "按该基金实际投向核对未来约一个月的主要风险和收益来源。已经发生的事实和已公告计划按各自阶段取用。",
    "M6_V1": "按该基金实际资产和合同口径列主要、有利、不利三种情形，写清半年方向、把握及改变判断的条件。",
}
GENERAL_ADVICE_RULES = (
    "按本人确认证据核对持有偏好、账户、用款和风险条件，匹配适用预测周期；可卖份额、费用和到账时间按本份额与实际交易渠道复核。",
)
SOURCE_RESULTS = {
    "ADDRESS_CHANGED": "原地址已确认变更",
    "NOT_PUBLISHED": "所需日期尚未披露",
    "TEMPORARY_FAILURE": "本次暂未取得",
    "ACCESS_REQUIRED": "需要授权或原件",
    "MISMATCH": "返回数据与所需口径不符",
    "REVIEW_REQUIRED": "已核对现有证据，仍需按本项取证或审阅",
    "NOT_ATTEMPTED": "本项没有执行到取数",
}
VERIFIED_SOURCE_RESULTS = {
    "REUSED_VERIFIED": "已核实并复用",
    "NEW_VERIFIED": "已核实并补齐",
}


def profiles():
    path = Path(__file__).resolve().parents[1] / "data/daily_fund_profiles.json"
    return json.loads(path.read_text(encoding="utf-8"))


def trial_reminder(code, cutoff):
    """仅在相应的新轮提示核对变化，旧资料包和原截点不追写。"""
    if not cutoff or not date(2026, 12, 19) <= cutoff.astimezone(ZONE).date() <= date(2026, 12, 31):
        return ""
    if code == "008888":
        return ("本月先核主代码 008887 在 12 月 15 日公布的合同及 18 日更新的招募说明书，"
                "查清条款生效日及对 008888 C 的影响。033193 是 T 类，其费率和返还条款不能套给 C 类。"
                "11 月月评沿用当期证据。免费查询入口及待核使用范围见"
                "[本月清单](../daily-recovery/reports/2026-12-18/008888-free-sources.md)。")
    if code == "002112":
        return ("先核最新披露前十和同日行情。其他观察股不计入已披露持仓。"
                "核 000171 的精度与许可、中债指数身份及基准切换日，保留股债三档情景。"
                "分别核 C 类销售服务费标准与优惠适用期。同步时间不能证明三年无分红。")
    return ""


def holding_checklist_profile(profile):
    """当前持仓统一使用开工清单，档案内容继续来自本份额。"""
    return {**profile, "detailed_checklist": True, "cutoff_checklist": True}


def confirmed_us_exception(code, day, contract):
    """只接受登记过的基金、具体日期及本份额现用条款。"""
    proof = profiles().get(code, {}).get("verified_valuation_dates", {})
    if str(day) not in proof.get("market_dates", {}) or proof.get("fund_code") != code:
        return None
    start, end = [date.fromisoformat(value) for value in proof["scope"]]
    clause = re.sub(r"\s+", "", proof["valuation_day_clause"])
    if start <= day <= end and clause in re.sub(r"\s+", "", contract.get("body", "")):
        return proof
    return None


def _analysis_rule_lines(rules):
    rules = rules or {}
    predictions = rules.get("prediction") or {}
    announcements = rules.get("announcements", ())
    presentation = rules.get("presentation", ())
    pending_note = [] if complete_analysis_rules(rules) else [
        "", "本份额专属规则待补齐。未登记的部分先按下列通用规则及本份额已核实的资料执行。",
    ]
    return [
        *pending_note,
        "", "### 评分规则", "", *(f"- {rule}" for rule in (rules.get("rating") or GENERAL_RATING_RULES)),
        *(["", "### 公告与动态规则", "", *(f"- {rule}" for rule in announcements)] if announcements else []),
        "", "### 四周期预测规则", "",
        f"- **跨年预计目标日**　{CROSS_YEAR_DATE_RULE}",
        *(f"- {rule}" for rule in rules.get("prediction_basis", ())),
        *(f"- **{label}**　{predictions.get(horizon) or GENERAL_PREDICTION_RULES[horizon]}"
          for horizon, label in HORIZON_LABELS.items()),
        "", "### 建议规则", "", *(f"- {rule}" for rule in (rules.get("advice") or GENERAL_ADVICE_RULES)),
        *(["", "### 页面展示与验收", "", *(f"- {rule}" for rule in presentation)] if presentation else []),
    ]


def _guidance(cutoff):
    label = f"北京时间 {cutoff:%H:%M} " if cutoff else "本轮信息截点"
    return tuple(line.format(cutoff=label) for line in ANALYSIS_RULE_GUIDANCE)


def _cutoff_details(code, field, cutoff):
    if not cutoff or cutoff.date() < FUND_SCHEDULE_START or code not in {"002112", "008888", "017437"}:
        return {}
    timing = {"timing": KNOWN_AT_CUTOFF, "information_cutoff": cutoff.isoformat()}
    if code == "017437" and field == "FX":
        return {
            **timing, "required_date": None,
            "data_window": "截至本轮信息截点已公开的最近美元兑人民币中间价",
            "verification": "核原始数值、发布日期和实际公开时刻。基准及目标估值日的合同汇率另作事后核对，不能倒填",
        }
    if field in {"MATERIALS", "NOTICES", "VALUATION_CALENDAR"} or field.startswith("TARGET:"):
        return timing
    return {}


def checklist_rule_block(rules, *, cutoff=None):
    from app.services.fund_rating_chip_composite import REVISION as CHIP_REVISION

    guidance = _guidance(cutoff)
    if (rules or {}).get("rating_method") == CHIP_REVISION:
        guidance = (
            "- 评分先锁定本 C 份额和最近完整评分月，分别记录五项输入、来源日期与取值状态。"
            "经理、稳定性和流动性资料继续用于核对产品事项和持有诊断。",
            guidance[1],
            "- 建议按本人确认的偏好选周期，分别落实现有份额和新增投入的判断。"
            "减仓条件按下方本基金规则逐条核对，已确认的亏损限制、用款和实际交易限制优先。",
        )
    return "\n".join(["", CHECKLIST_RULE_HEADING, "", *guidance, *_analysis_rule_lines(rules), ""])


def _us_market_profile(directory, code, cutoff, entry):
    from app.services.fund_pilot_analysis import exposure

    # 续办沿用首轮已公开的定报范围，实际披露缺失时不臆造持仓。
    path = directory / "fund-profiles.json"
    previous = read(path).get(code, {}) if path.is_file() else {}
    portfolio = previous.get("market_portfolio") if previous.get("market_cutoff") == cutoff.isoformat() else None
    if portfolio is None:
        portfolio = exposure(code, cutoff)
    references = {
        "NDX.US": "https://indexes.nasdaqomx.com/Index/Overview/NDX",
        **{row["security"]: f"https://www.nasdaq.com/market-activity/stocks/{row['symbol'].lower()}/historical"
           for row in portfolio["watch"]},
    }
    return {**entry, "market_cutoff": cutoff.isoformat(), "market_portfolio": portfolio,
            "market_references": {**references, **entry.get("market_references", {})}}


def save_profiles(directory, rows, *, window=None):
    from app.services.nav_repair import domestic_calendar_supported

    records = {}
    configured = profiles()
    lines = ["# 当前正份额持仓资料档案"]
    for row in sorted(rows, key=lambda row: row["fund_code"]):
        code = row["fund_code"]
        saved = configured.get(code, {})
        domestic = domestic_calendar_supported(row)
        template = saved.get("template") or ("domestic" if domestic else None)
        entry = holding_checklist_profile({
            **TEMPLATES.get(template, {}),
            **saved,
            "template": template,
            "name": row["fund_name"],
            **{key: row.get(key) for key in ("fund_type", "source_fund_type", "invest_type")},
            "benchmark": row.get("benchmark"),
            "share_currency": saved.get("share_currency"),
            "retry_time": "按各来源披露时间核定",
        })
        if not entry.get("valuation_policy") and domestic:
            entry["valuation_policy"] = "现有沪深官方日历规则"
        if code == "017437" and is_midnight(window):
            cutoff = scheduled_information_cutoff(window, code)
            if cutoff.date() >= FUND_SCHEDULE_START:
                entry = _us_market_profile(directory, code, cutoff, entry)
        if code == "008888" and is_midnight(window):
            from app.services import fund_008888_daily_scope as chip

            if chip.active(code, window):
                entry = chip.freeze(directory, entry, scheduled_information_cutoff(window, code))
        records[code] = entry
        quote_sources = [
            f"{key} {value or '待核'}" for key, value in entry.get("market_references", {}).items()
        ]
        focus = entry.get("supplement_focus", {})
        note = focus.get("scope_note") if entry.get("analysis_rules") else None
        benchmark = focus.get("benchmark_timing") or entry["benchmark"] or "待核"
        lines.extend([
            "", f"## {code} {entry['name']}", "",
            f"- 份额币种 {entry['share_currency'] or '待核'}",
            f"- 底层基金 {', '.join(entry.get('target_funds', [])) or '见业绩基准及原报告'}",
            f"- 业绩基准 {benchmark}",
            f"- 行情来源 {', '.join(quote_sources) or '待核'}",
            f"- 净值来源 {entry.get('nav_source', '待核')}",
            f"- 净值备用条件 {entry.get('nav_fallback', '待核')}",
            f"- 估值日 {entry.get('valuation_clause') or entry.get('valuation_policy') or '待核本基金条款'}",
            f"- 汇率 {' '.join((entry.get('fx_clause') or entry.get('fx_source') or '待核').split())}",
            f"- 重查 {entry['retry_time']}",
        ])
        if evidence := entry.get("verified_valuation_dates"):
            lines.append(f"- 已核实估值日 {', '.join(evidence['market_dates'])}")
        if note:
            lines.append(f"- 基准适用说明 {note}")
        if source := focus.get("benchmark_source"):
            lines.append(f"- 基准核对来源 {source}")
        if source := focus.get("market_source"):
            lines.append(f"- 行情与公告核对来源 {source}")
        if code == "008888" and is_midnight(window) and chip.active(code, window):
            lines.append(f"- {chip.guidance(entry)}")
        lines.extend(_analysis_rule_lines(entry.get("analysis_rules")))
    if records:
        cutoff = None
        if is_midnight(window) and len(records) == 1:
            cutoff = scheduled_information_cutoff(window, next(iter(records)))
        lines[1:1] = ["", *_guidance(cutoff)]
    versioned_save(directory / "fund-profiles.json", records)
    (directory / "fund-profiles.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return records


def save_fund_checklist(
    folder, code, profile, window, day, tasks=(), ready=(), sources=None, *, verified=None, run_directory=None,
):
    """替换当天清单，返回日常待办条数。"""
    if not re.fullmatch(r"\d{6}", code):
        raise ValueError("INVALID_DAILY_FUND_CODE")
    folder.mkdir(parents=True, exist_ok=True)
    sources = sources or {}
    verified = verified or {}
    pending = {}
    for task in tasks:
        pending.setdefault(task["field"], []).append(task)
    detailed = profile.get("detailed_checklist", False)
    preparation_only = profile.get("cutoff_checklist", False)
    show_refresh = active(code, window)
    requirements = checklist_requirements(code, profile, window=window)
    special_fields = (optional_review_fields(profile)
                      | {row["id"] for row in requirements if row.get("id", "").startswith("CLOSE:")})
    active_requirements = [row for row in requirements if row.get("timing") not in REVIEW_TIMINGS
                           and (not preparation_only or section_for(row["use"]) != "预测结果核验")]
    cutoff, market_day = checklist_clock(
        window, now(), active_requirements, include_domestic=preparation_only, fund_code=code,
    ) if detailed else (None, None)
    item_count = 0
    pending_index = {}
    section = "共同资料"
    lines = [
        f"# {code} {profile['name']}{' 取数与分析操作清单' if detailed else '补数清单'}",
        "",
    ]
    if not detailed:
        lines.extend([
            f"检查日期 {day} · 基准净值日 {window['base_nav_date']} · 目标净值日 {window['target_nav_date']}", "",
            "勾选表示本轮已核对资料及其时点、口径。已有合用资料可复用，只补新增、变化或缺失部分。", "",
        ])

    def item(key, label, source, requirement=None):
        nonlocal item_count
        if detailed:
            item_count += 1
            item_tasks = pending.get(key, ())
            receipt = verified.get(key)
            details = _cutoff_details(code, key, cutoff)
            requirement = requirement or details
            timing = requirement_timing(requirement, window, cutoff, market_day) | details
            if timing.get("timing") in MARKET_TIMINGS and not timing.get("observation_start"):
                required = timing["required_date"]
                older_rows = bool(item_tasks or receipt)
                item_tasks = tuple(t for t in item_tasks if t.get("required_date") == required)
                if receipt and receipt.get("required_date") != required:
                    receipt = None
                if older_rows and not item_tasks and not receipt:
                    item_tasks = ({"next_source": source, "required_date": required},)
            anchor = operation_item(
                lines, item_count, label, source, requirement,
                folder=folder, key=key, tasks=item_tasks, receipt=receipt, timing=timing,
                frequency=cadence(key, profile, window, requirement.get("use"))[1] if show_refresh else None,
            )
            if item_tasks:
                pending_index.setdefault(section, []).append((label, anchor, item_tasks, timing))
            return
        mark = "✓ 已核实" if key in ready and key not in pending else "□ 待核实"
        lines.append(f"- **{mark}**　{label}。来源 {source or '待核'}。")
        if requirement and requirement.get("verification"):
            lines.append(f"  - 时点或区间 {requirement['data_window']}。验收 {requirement['verification']}。")
        for task in pending.get(key, []):
            if len(pending[key]) > 1:
                lines.append(f"  - 所需日期 {task.get('required_date') or '按对应区间'}。")
            if (next_source := task.get("next_source")) and next_source != source:
                lines.append(f"  - 待核位置 {next_source}")
            if followup := task.get("source_review"):
                lines.append(f"  - 本次取件 {SOURCE_RESULTS[followup['status']]}。{followup['summary']}。")
        if receipt := verified.get(key):
            result = VERIFIED_SOURCE_RESULTS[receipt["status"]]
            lines.append(f"  - 本次核对 {result}。{receipt['summary']}。证据 {receipt['evidence_ref']}。")

    benchmark = profile.get("supplement_focus", {}).get("benchmark_timing") or profile.get("benchmark")
    if benchmark:
        lines.extend([f"合同基准 {benchmark}。", ""])
    elif detailed:
        lines.extend(["合同基准待从本份额生效合同核实。", ""])
    if note := profile.get("supplement_focus", {}).get("scope_note"):
        lines.extend([note, ""])
    if reminder := trial_reminder(code, cutoff):
        lines.extend([reminder, ""])
    if (code in {"008888", "002112", "017437"} and is_midnight(window)
            and scheduled_information_cutoff(window, code).date() >= date(2026, 12, 20)):
        lines.extend([
            "评分先读本轮逐项核验结果。只在许可、披露或版本发生变化时复核同一受限原件。"
            "费用查生效条款，持仓查同季披露，分红查事件与期间证明，利率查调整日和计提规则。"
            "计算窗口的天数不能当作缺失文件数。分红空表不能证明未分红。",
            "",
        ])
        if code == "008888":
            lines.extend(["收益排名可用本轮授权复权净值复算。核对同指数联接 C 组、月末、原件和回执。"
                          "该分项不证明已核完现金分配。指数价格不代替含现金的合同基准。", ""])
        elif code == "002112":
            lines.extend(["同类定期开放基金按各自披露频率查变。收益核真实端点，日频风险核相邻实点，"
                          "稳定性核精确月末。缺点不插值，不因缺日删除同类。", ""])
    if code == "008888" and is_midnight(window):
        from app.services import fund_008888_daily_scope as chip

        if chip.active(code, window):
            conflict = any(task.get("disclosure_scope_review") or (task.get("observations") or {}).get(
                "disclosure_scope_review") for task in tasks if task["field"] in {"MATERIALS", "TARGET:159995"})
            lines.extend([chip.REVIEW if conflict else chip.guidance(profile), ""])
    if any(row.get("id", "").startswith("discovery_") for row in active_requirements):
        lines.extend([
            f"本轮初始化后读取原目录 worker-evidence/{code}/observations/discovery.json。"
            "先核 details.portfolio 的报告和分层权重，再看 details.summary 汇总及 details.samples 分项。"
            "对照基础资料、公告、公司、研报、行业、市场、政策和社区。检查未覆盖公司及受限来源。"
            "计划、仅有日期和未确认公开时刻的行情要分别补证。社区只看汇总，缺失不填零。"
            "只把目录当作待查线索。先补公开时刻和原文，排除晚于截点的报道及无关推广。"
            "目录缺失、受限或没有命中时，按下列来源继续查证，保留实际缺口。", "",
        ])
    section_level = "###" if detailed else "##"
    if detailed:
        cutoff_note = f"预测只用北京时间 {cutoff:%H:%M} 前已公开的资料。" if cutoff else ""
        lines.extend([
            "## 开工步骤", "",
            f"1. 确认本轮持仓名单、基金代码、份额类别和原估值窗口。{cutoff_note}按每项的实际日期和公开时间取数。",
            "2. 按下面的完整清单逐项检查已有资料。日期、版本和口径都对得上的可以复用，只补新增、变更和缺失项。",
            "3. 逐项记录实际查了什么、查到什么、证据在哪。尚未公布、缺少权限和已查到部分分别留在本轮待办。",
            "4. 按本文的评分、四周期预测和建议规则生成结果，记录来源、缺项及改判条件。",
            "5. 当天续办从文末本轮记录回到对应取数条目，接着补齐预测所需资料。", "",
            "## 完整取数清单", "",
            "以下是生成本轮评分、预测和建议时要逐项检查的资料。", "",
            f"勾选对应 {day} 这轮。待核对表示本轮尚无逐项核实回执，待补齐表示已查过且仍有缺口。"
            "「已核实」用于资料，「结果已核对」用于读回评分、预测或建议。", "",
        ])
    lines.extend([f"{section_level} {section}", ""])
    if is_midnight(window):
        if not preparation_only:
            lines.append(f"- 基准日正式净值供到期核对。方向审阅可先进行。查询来源 {nav_sources(code)}。")
    else:
        item("NAV", f"本份额正式净值（`{code}.OF`）", nav_sources(code))
        if profile.get("nav_fallback"):
            lines.append(f"  - 备用条件 {profile['nav_fallback']}。")
    notices = disclosure_directory(code)
    item("MATERIALS", "本份额最新报告和披露持仓", "；".join(filter(None, (profile.get("report_source"), notices))))
    item("NOTICES", "本份额公告目录及适用公告", notices)
    valuation = profile.get("valuation_clause") or profile.get("valuation_policy")
    item("VALUATION_CALENDAR", "基金合同和适用的估值日规则",
         "；".join(filter(None, (profile.get("contract_source") or notices,
                                 " ".join(valuation.split()) if valuation else None,
                                 "核实际市场的交易所日历"))))
    if profile.get("template") != "domestic" or "FX" in pending or "FX:VND/USD" in pending:
        fx = profile.get("fx_clause") or profile.get("fx_source")
        key = "FX:VND/USD" if "FX:VND/USD" in pending or "FX:VND/USD" in verified else "FX"
        label = "本份额合同汇率口径及截点前可用汇率" if preparation_only else "估值使用的汇率"
        item(key, label, f"{FX_SOURCE}；" + (" ".join(fx.split()) if fx else "核本份额合同指定渠道"))
    for target in profile.get("target_funds", []):
        item("TARGET:" + target, f"底层基金 `{target}` 最新报告及持仓",
             disclosure_directory(target))
    registered = profile.get("market_references", {})
    retired = profile.get("retired_market_references", {})
    tracked_symbols = {key.split(":", 1)[1] for key in pending.keys() | verified.keys() if key.startswith("CLOSE:")}
    symbols = set(registered) | set(retired) | set(sources) | tracked_symbols
    def quote_item(symbol):
        if "CLOSE:" + symbol in special_fields:
            return
        retirement = retired.get(symbol)
        if retirement and retirement["effective_date"] <= window["base_nav_date"]:
            description = retirement.get("description", "已终止交易，核对摘牌及换股")
            item("CLOSE:" + symbol, f"`{symbol}` {description}", retirement["source"])
            return
        source = sources.get(symbol) or registered.get(symbol)
        if source and symbol == "VN30":
            url = urlsplit(source)
            params = parse_qsl(url.query)
            if {"from", "to"} <= {key for key, _ in params}:
                query = urlencode([(key, value) for key, value in params if key not in {"from", "to"}])
                source = urlunsplit(url._replace(query=query)) + "（from、to 按所需行情日填写）"
        if preparation_only and cutoff:
            item("CLOSE:" + symbol, f"`{symbol}` 截点前最近已公开的收盘行情", source, quote_requirement(symbol))
        else:
            item("CLOSE:" + symbol, f"`{symbol}` 基准日行情", source)
    for symbol in sorted(set(registered) | set(retired)):
        quote_item(symbol)
    for section in SECTIONS:
        if preparation_only and section == "预测结果核验":
            continue
        lines.extend(["", f"{section_level} {section}", ""])
        for requirement in active_requirements:
            use = requirement["use"]
            if section_for(use) == section:
                label = requirement["item"]
                if " · " in use:
                    label = use.split(" · ", 1)[1] + " · " + label
                item(requirement.get("id", requirement["item"]), label, requirement["source"], requirement)
    if securities := sorted(symbols - set(registered) - set(retired)):
        section = "逐证券行情"
        lines.extend([
            "", f"{section_level} {section}", "",
            ("这是资料包的行情取数范围。应核对行情日期和来源。实际持仓及权重以对应日期的基金披露核对。"
             if detailed else
             "这是资料包的行情取数范围。对勾核的是行情日期和来源。实际持仓及权重以对应日期的基金披露核对。"), "",
        ])
        for symbol in securities:
            quote_item(symbol)
    document = "\n".join(lines) + "\n"
    # 旧批次的基金档案快照没有规则时，仍可用本基金已登记的规则更新清单。
    rules = profile.get("analysis_rules") or profiles().get(code, {}).get("analysis_rules")
    if detailed or rules:
        document += checklist_rule_block(rules, cutoff=cutoff)
    if detailed and (appendix := round_appendix(folder, run_directory, code, day, window, pending_index)):
        document += "\n".join(appendix)
    # 单基金试点的核验记录与批次状态一起显示，后续刷新清单时保留。
    pilot_note = folder / f"{code}.pilot-note.md"
    if pilot_note.is_file():
        document = document.rstrip() + "\n\n" + pilot_note.read_text(encoding="utf-8").strip() + "\n"
    _publish(folder / f"{code}.md", document.encode("utf-8"), replace=True)
    if detailed:
        return sum(len(item_tasks) for rows in pending_index.values() for _, _, item_tasks, _ in rows)
    return sum(len(item_tasks) for item_tasks in pending.values())


def fund_checklist_directory(directory):
    from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

    root = directory if (directory / INDEPENDENT_RERUN_TICKET).is_file() else directory.parent
    return root / "fund-supplements"


def read_checklist_profile(directory, code):
    saved = read(directory / "fund-profiles.json")[code]
    configured = {key: value for key, value in profiles().get(code, {}).items() if value is not None}
    if saved.get("market_cutoff"):
        configured["market_references"] = {**saved["market_references"], **configured.get("market_references", {})}
    return holding_checklist_profile({**saved, **configured})


def save_fund_receipts_checklist(directory, code, profile, window, day, rows):
    """把已合并的逐项回执显示在开工清单上，保留证据链接和待补原因。"""
    verified = {row["field"]: row for row in rows if row["status"] in VERIFIED_SOURCE_RESULTS}
    tasks = [{**row, "source_review": row} for row in rows if row["status"] not in VERIFIED_SOURCE_RESULTS]
    return save_fund_checklist(
        fund_checklist_directory(directory), code, profile, window,
        day, tasks, set(verified), verified=verified, run_directory=directory,
    )


def reset_fund_checklists(directory, records, window, day):
    """新的一天沿用固定清单，只清空勾选；同一天续办使用原有核对状态。"""
    folder = fund_checklist_directory(directory)
    for code, profile in sorted(records.items()):
        save_fund_checklist(folder, code, profile, window, day)


def read_source_reviews(directory, day, window):
    """每次只应用同一天和同一估值窗口的实取记录。"""
    path = directory / "source-rechecks.json"
    if not path.is_file():
        return {}
    value = read(path)
    if value.get("day") != day or any(
        value.get(key) != window[key] for key in ("base_nav_date", "target_nav_date")
    ):
        return {}
    return {
        (row["fund_code"], row["field"], row.get("required_date"), "required_date" in row): {
            **row, "summary": " ".join(row["summary"].split()).rstrip("。"),
        }
        for row in value["items"]
        if (row.get("status") in SOURCE_RESULTS
            or (row.get("status") in VERIFIED_SOURCE_RESULTS and row.get("evidence_ref") and "required_date" in row))
        and row.get("summary")
        and (row.get("attempted_at") or "")[:10] == day and row.get("attempted_source")
    }


def save_pending(directory, state, *, records=None, fund_code=None, aggregate=True, inventory=False):
    """用当天的取数核对结果重绘清单，原有业务回执仍供续办和校验使用。"""
    instant = now().astimezone(ZONE)
    window = state["window"]
    current_profiles = read(directory / "fund-profiles.json") if records is None else records
    tasks = []
    folder = fund_checklist_directory(directory)
    day = instant.date().isoformat()
    source_reviews = read_source_reviews(directory, day, window)
    month_end = (instant.date().replace(day=1) - timedelta(days=1)).isoformat()
    advice = {r["fund_code"]: r for r in (state.get("advice") or {}).get("items", [])}

    def add(code, field, attempt, fallback, **details):
        task = {
            "fund_code": code,
            "field": field,
            "required_date": window["base_nav_date"],
            "affects": HORIZONS,
            "attempt": attempt,
            "next_source": fallback,
            "retry_at": None,
            **_cutoff_details(code, field, cutoff),
            **details,
        }
        followup = source_reviews.get((code, field, task["required_date"], True))
        if followup is None and not inventory:
            # 旧版失败回执没有日期，保留旧清单的展示兼容；严格核验不借用旧失败。
            followup = source_reviews.get((code, field, None, False))
        if followup and followup["status"] in SOURCE_RESULTS:
            task["source_review"] = followup
            if followup.get("next_source"):
                task["next_source"] = followup["next_source"]
            if followup.get("retry_at"):
                task["retry_at"] = followup["retry_at"]
        tasks.append(task)

    def save_current_checklist(code, profile, first, ready, cutoff, market_day, observed_sources=None):
        if scope_review:
            for field, target in (("MATERIALS", code), ("TARGET:159995", "159995")):
                ready.discard(field)
                if not any(task["field"] == field for task in tasks[first:]):
                    add(code, field, None, disclosure_directory(target))
                for task in tasks[first:]:
                    if task["field"] == field:
                        task["disclosure_scope_review"] = True
                        task["verification"] = chip.REVIEW
        if inventory:
            # 清单已打勾的项目也要进入同一轮核对，程序的就绪标志只用来定位证据。
            existing = {task["field"] for task in tasks[first:]}
            fallback = disclosure_directory(code)
            sources = {
                "NAV": nav_sources(code), "MATERIALS": profile.get("report_source") or fallback,
                "NOTICES": fallback, "VALUATION_CALENDAR": profile.get("contract_source") or fallback,
                "FX": profile.get("fx_clause") or FX_SOURCE,
                **{"TARGET:" + target: disclosure_directory(target) for target in profile.get("target_funds", [])},
                **{"CLOSE:" + symbol: source for symbol, source in {
                    **profile.get("market_references", {}), **(observed_sources or {}),
                }.items()},
                **{"CLOSE:" + symbol: rule["source"] for symbol, rule in
                   profile.get("retired_market_references", {}).items()},
            }
            for field in sorted(ready - existing):
                if field in sources:
                    timing = {}
                    if profile.get("cutoff_checklist") and field.startswith("CLOSE:"):
                        symbol = field.split(":", 1)[1]
                        if symbol not in profile.get("retired_market_references", {}):
                            timing = requirement_timing(quote_requirement(symbol), window, cutoff, market_day)
                    add(code, field, None, sources[field] or fallback, **timing)
            plan_tasks(directory, state, code, profile, tasks[first:])
            return
        verified, pending = {}, []
        for task in tasks[first:]:
            field = task["field"]
            receipt = source_reviews.get((code, field, task["required_date"], True))
            if (not task.get("disclosure_scope_review") and receipt and receipt["status"] in VERIFIED_SOURCE_RESULTS
                    and receipt["required_date"] == task["required_date"]):
                verified[field] = receipt
            else:
                pending.append(task)
        tasks[first:] = pending
        plan_tasks(directory, state, code, profile, pending)
        save_fund_checklist(folder, code, profile, window, day, pending,
                            ready | verified.keys(), observed_sources, verified=verified, run_directory=directory)

    def add_requirements(code, requirements, ready, cutoff, market_day):
        for requirement in requirements:
            key = requirement.get("id", requirement["item"])
            if requirement.get("timing") in REVIEW_TIMINGS or (key in ready and not inventory):
                continue
            use = requirement["use"]
            section = section_for(use)
            date_key = requirement.get("evidence_date", "base_nav_date")
            outcome_day = window[date_key] if "evidence_date" in requirement else None
            dates = {"评分": month_end, "买卖建议": day, "预测结果核验": outcome_day}
            default_day = day if key == "fund_profile" and cutoff else dates.get(section, window[date_key])
            required_day = requirement.get("required_date", default_day)
            timing = requirement_timing(requirement, window, cutoff, market_day)
            add(code, key, None, requirement["source"], item=requirement["item"], use=use,
                data_window=requirement.get("data_window") or requirement["item"],
                verification=requirement.get("verification") or "核对基金或证券身份、所需时点、数据口径及原件",
                collection=requirement.get("collection", "按已登记取数入口或人工取证"),
                reference_index=requirement.get("reference_index"),
                check_key=requirement.get("check_key"), target_fund=requirement.get("target_fund"),
                **({"affects": requirement.get("horizons", HORIZONS if section == "四周期预测" else []),
                    "required_date": required_day} | timing))

    for code in [fund_code] if fund_code else state["scope"]:
        saved = state["funds"].get(code, {})
        item = saved if saved.get("materials_checklist_day") == day else {}
        profile = current_profiles.get(code, {})
        historical, scope_review = set(), False
        scoped = False
        if code == "008888" and is_midnight(window):
            from app.services import fund_008888_daily_scope as chip

            scoped = chip.active(code, window)
            if scoped and not profile.get("market_portfolio"):
                profile = chip.freeze(directory, profile, scheduled_information_cutoff(window, code))
        preparation_only = profile.get("cutoff_checklist", False)
        requirements = checklist_requirements(code, profile, window=window)
        special_fields = (optional_review_fields(profile)
                          | {row["id"] for row in requirements if row.get("id", "").startswith("CLOSE:")})
        cutoff, market_day = checklist_clock(
            window, instant, requirements, include_domestic=preparation_only, fund_code=code,
        )
        ready, observed_sources = set(), {}
        notices = disclosure_directory(code)
        report_source = "；".join(filter(None, (profile.get("report_source"), notices)))
        first = len(tasks)
        decision = advice.get(code, {})
        if decision.get("read_back") and (decision.get("checked_at") or "").startswith(day):
            ready.update(decision.get("checklist_verified", []))
            if decision.get("checklist_current_predictions"):
                ready.add("advice_predictions")
        reviewed = saved.get("requirement_checks", {})
        if (reviewed.get("day") == day
                and reviewed.get("base_nav_date") == window["base_nav_date"]
                and reviewed.get("target_nav_date") == window["target_nav_date"]):
            for requirement in requirements:
                if requirement.get("check_key") in reviewed.get("verified", []):
                    ready.add(requirement.get("id", requirement["item"]))
        if item.get("calendar_checklist_day") == day:
            ready.add("VALUATION_CALENDAR")
        nav = saved.get("base_nav_refresh", {}) if saved.get("nav_checklist_day") == day else {}

        if nav.get("status") in {"AVAILABLE", "BASE_NAV_PRESENT"}:
            ready.add("NAV")
        elif not is_midnight(window):
            add(code, "NAV", nav, nav_sources(code))
        path = item.get("materials_path")
        material = {}
        if path and source_exists(Path(path)):
            try:
                material = read(Path(path))
            except (ValueError, KeyError, TypeError):
                if not inventory:
                    raise
        if scoped:
            historical, scope_review = chip.assess(profile, window, material, item)
        if not material or (inventory and material.get("fund_code") != code):
            add(code, "MATERIALS", item.get("failure"), report_source)
            add(code, "NOTICES", None, notices)
            if "VALUATION_CALENDAR" not in ready:
                add(code, "VALUATION_CALENDAR", None, profile.get("contract_source") or notices)
            if profile.get("template") == "overseas":
                add(code, "FX", None, FX_SOURCE + "；" + (profile.get("fx_clause") or "核对本份额合同指定汇率"))
            for target in profile.get("target_funds", []):
                add(code, "TARGET:" + target, None, disclosure_directory(target))
            for symbol, source in profile.get("market_references", {}).items():
                if "CLOSE:" + symbol not in special_fields:
                    timing = (requirement_timing(quote_requirement(symbol), window, cutoff, market_day)
                              if preparation_only else {})
                    add(code, "CLOSE:" + symbol, None, source, **timing)
            add_requirements(code, requirements, ready, cutoff, market_day)
            save_current_checklist(code, profile, first, ready, cutoff, market_day)
            continue
        if material["fund_code"] != code:
            raise ValueError("DAILY_CHECKLIST_MATERIAL_FUND_MISMATCH")
        docs = {doc["id"]: doc for doc in material["documents"]}
        for requirement in requirements:
            prefix = requirement.get("base_fact_prefix")
            timing = requirement_timing(requirement, window, cutoff, market_day)
            if timing.get("timing") in REVIEW_TIMINGS:
                continue
            required_day = window[requirement.get("evidence_date", "base_nav_date")]
            if timing:
                required_day = timing["required_date"]
                if required_day is None:
                    continue
            oldest = (date.fromisoformat(required_day)
                      - timedelta(days=requirement.get("max_source_age_days", 0))).isoformat()
            if prefix and any(
                key.startswith(prefix) and any(
                    ref in docs and docs[ref].get("raw_sha256")
                    and oldest <= (docs[ref].get("published_date") or "") <= required_day
                    and (not timing or public_by_cutoff(docs[ref], cutoff, overseas=code == "017437"))
                    for ref in fact.get("source_refs", [])
                )
                for key, fact in material.get("facts", {}).items()
            ):
                ready.add(requirement.get("id", requirement["item"]))
        latest = item.get("latest_report") or {}
        manifest = material.get("source_manifest", {})
        report = manifest.get("latest_partial_report", {}).get("report") or material.get("report", {})
        if (latest.get("id") and latest["id"] == report.get("id")) or item.get("report_checklist_day") == day:
            ready.add("MATERIALS")
        else:
            add(code, "MATERIALS", None, report_source)
        notices = manifest.get("current_notice_check", {})
        if (notices.get("status") == "SUCCEEDED"
                and notices.get("coverage", {}).get("end", "") >= day
                and not notices.get("publication_time_required")):
            ready.add("NOTICES")
        else:
            add(code, "NOTICES", notices, disclosure_directory(code))
        if profile.get("template") == "domestic" and profile.get("valuation_policy"):
            ready.add("VALUATION_CALENDAR")
        for target, reference in manifest.get("target_partial_reports", {}).items():
            if reference.get("report", {}).get("id"):
                ready.add("TARGET:" + target)
        for target in profile.get("target_funds", []):
            if "TARGET:" + target not in ready:
                add(code, "TARGET:" + target, None, disclosure_directory(target))
        quotes = {symbol: {} for symbol in profile.get("market_references", {})}
        quotes.update({c["code"]: c.get("quote") or {} for c in material.get("companies", [])
                       if c["code"] not in historical})
        quotes.update(material.get("market", {}))
        attempts = {
            a.get("security") or a.get("code"): a
            for key in ("market_attempts", "hk_attempts", "overseas_attempts")
            for a in item.get(key, []) or [] if isinstance(a, dict)
        }
        retired = {symbol for symbol, retirement in profile.get("retired_market_references", {}).items()
                   if retirement["effective_date"] <= window["base_nav_date"]}
        ready.update("CLOSE:" + symbol for symbol in retired)
        for symbol, quote in quotes.items():
            if symbol in retired or "CLOSE:" + symbol in special_fields:
                continue
            source = docs.get(quote.get("source_ref"), {})
            if source.get("url"):
                observed_sources[symbol] = source["url"]
            timing = (requirement_timing(quote_requirement(symbol), window, cutoff, market_day)
                      if preparation_only else {})
            required = timing.get("required_date", window["base_nav_date"])
            if (not required or quote.get("date") != required or quote.get("change_pct") is None
                    or (timing and not public_by_cutoff(source, cutoff, overseas=code == "017437"))):
                add(code, "CLOSE:" + symbol, {"last_source": source.get("url"),
                                        "last_obtained_at": source.get("available_at"),
                                        "last_date": quote.get("date"),
                                        "latest_attempt": attempts.get(symbol)},
                    profile.get("market_references", {}).get(symbol) or source.get("url"), **timing)
            elif source.get("url"):
                ready.add("CLOSE:" + symbol)
        fx = next((row for row in item.get("overseas_attempts", [])
                   if isinstance(row, dict) and row.get("kind") == "OFFICIAL_FX"), None)
        if profile.get("valuation_policy") == "QDII_CNY_VN_CONTRACT_SESSION_V1":
            from app.services.vietnam_valuation_contract import assess_vietnam_valuation

            status = assess_vietnam_valuation({"fund_name": profile["name"]}, material, docs, window, as_of=instant)
            if not status["supported"]:
                add(code, "VALUATION_CALENDAR", status["gaps"], profile.get("contract_source"))
            else:
                ready.add("VALUATION_CALENDAR")
            if not status["fx_ready"]:
                add(code, "FX:VND/USD", status["gaps"], "估值日伦敦 16:00 彭博折算率，或合同指定的托管人来源")
            else:
                ready.add("FX")
        elif _cutoff_details(code, "FX", cutoff):
            add(code, "FX", fx, FX_SOURCE + "；核对截点前可用的中间价和实际公开时间")
        elif fx:
            if fx.get("status") == "SUCCEEDED":
                ready.add("FX")
            else:
                add(code, "FX", fx, fx.get("planned_url") or profile.get("fx_clause") or "核对本份额合同指定汇率")
        elif profile.get("template") == "overseas":
            add(code, "FX", None, FX_SOURCE + "；" + (profile.get("fx_clause") or "核对本份额合同指定汇率"))
        if "VALUATION_CALENDAR" not in ready and profile.get("valuation_policy") != "QDII_CNY_VN_CONTRACT_SESSION_V1":
            add(code, "VALUATION_CALENDAR", None, profile.get("contract_source") or disclosure_directory(code))
        add_requirements(code, requirements, ready, cutoff, market_day)
        save_current_checklist(code, profile, first, ready, cutoff, market_day, observed_sources)
    if len(state["scope"]) == 1:
        from app.services.fund_daily_topics import prioritize

        only = state["scope"][0]
        tasks = prioritize(tasks, only, window, current_profiles.get(only, {}).get("market_portfolio"))
    if aggregate and not inventory:
        save_listing(
            directory / "supplement-tasks.json",
            {"window": window, "checked_at": instant.isoformat(), "tasks": tasks},
        )
    return tasks
