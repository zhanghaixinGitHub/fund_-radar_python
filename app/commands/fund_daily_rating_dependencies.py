"""F01 固定旧批次的评分诊断。只读选定的月评输入，不访问账户、已发布分数或外部服务。"""

import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from bs4 import BeautifulSoup

from app.commands.fund_daily_inventory_audit import DAY, PROJECT, _load
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_rating_chip_composite import NAMES, calculate
from app.services.fund_rating_market_review import annual_fee_score, fee_profile, normalized_text
from app.services.fund_rating_period import last_completed_month

MONTH = last_completed_month(date.fromisoformat(DAY)).isoformat()
LOCAL = PROJECT / ".local-runs"
BASE = LOCAL / "daily-recovery/reports" / DAY
ROOT = PROJECT / "data/fund-insights/ratings"
LIMIT = 320 * 1024
NEXT = {
    "002112": {
        "return": "冻结原347只比较产品，核同日净值、分红和新旧合同基准。",
        "risk": "逐日核001728与本C共同估值日和缺日，禁止插值。",
        "stability": "查001728的2024年1、7、10月及2025年7月实际月末，重算滚动区间。",
        "execution": "以11月30日合同变更分段，核各段执行约束及真实股债仓位。",
        "management": "核经理任期、交接及治理原件，接入当期管理输入。",
        "holdings": "对齐完整中报、三季报和同月比较组，核集中度及未披露部分。",
        "liquidity": "追查换股后可流通资格、终止上市区间、申赎、受限资产及成交。",
        "cost": "核11月30日生效条件和修订记录，再交费用专项。",
        "product_detail": "汇合比较组、权益暴露、集中度及换股退市证据。",
        "C06": "核冻结名单及逐日、月末真实净值后交收益、风险和稳定性。",
        "C07": "对照发行人和交易所公告逐券核换股、停牌及摘牌日期。",
    },
    "008888": {
        "execution": "补齐到11月末的一年本C净值、分红、980017及税后活期日序列，重算偏离。",
        "return": "核同指数联接C类名单及一年、三年起止日含分红净值。",
        "risk": "逐日重建各合同基准和本C的三年回撤，复核去重。",
        "holdings": "核同报告期联接及159995直接和间接持仓，复算单只及前十。",
        "cost": "核本C有效申购及365日赎回原文，运作费单列。",
        "product_detail": "核同日159995、980017和联接仓位，分解实际暴露及跟踪差。",
    },
    "017437": {
        "return": "校验人民币纳指100、税后活期计息、跨市错日和可比组。",
        "risk": "核9月29日复权空值、分红和缺日，按实际估值日重算回撤。",
        "stability": "核共同估值日和现金利率序列，逐月及滚动重算。",
        "execution": "核纳斯达克合格证券、非现金分母、合格现金及结算备付。",
        "management": "核治理及连续任职原件和交接，不以已读分数作证。",
        "holdings": "补11月底完整持仓及受限明细，三季报前十仅作部分披露。",
        "liquidity": "补11月实际申赎、合格现金、受限资产和成交。",
        "cost": "核11月条款变动和C类适用性，12月概要只作事后对照。",
        "product_detail": "对齐主动持股、当日纳指权重及人民币调整后的超额。",
        "C08": "分别核本C估值日净值、分红和人民币合同基准再交历史计算。",
        "C09": "分别核管理与策略、完整持仓、成交、申赎和未披露范围。",
    },
}


def _check(ok, reason):
    if not ok:
        raise ValueError("RATING_PROBE_" + reason)


def _json(path, checksum=None):
    _check(path == path.resolve() and path.stat().st_size <= LIMIT, "PATH_OR_SIZE")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    _check(len(raw) <= LIMIT and (not checksum or sha256(raw).hexdigest() == checksum), "BYTES")
    return json.loads(raw)


def _archive(ref):
    checksum = ref["sha256"]
    name = f"sources/pipeline/{checksum}.json"
    _check(re.fullmatch("[a-f0-9]{64}", checksum) and ref["file"] == name, "ARCHIVE")
    return _json(ROOT / name, checksum)


def _input(bundle, key):
    block = bundle[key]
    inputs = _archive(block["input_archive"])
    _check(inputs == block["inputs"] and inputs["as_of_date"] == MONTH, "INPUT_BINDING")
    return inputs


def _original(inputs, role, sources):
    checksum = inputs[role]
    ref = inputs["sources"][checksum]
    _check(ref["sha256"] == checksum and ref["archive_kind"] == "ORIGINAL", "SOURCE")
    doc = _archive(ref)
    sources[role] = checksum
    return doc, ref


def _notice(inputs, role, sources, title):
    doc, ref = _original(inputs, role, sources)
    data = doc["data"]
    published = date.fromisoformat(data["notice_date"][:10]).isoformat()
    _check(doc["success"] == 1 and published == ref["published_on"] and published <= MONTH
           and title in data["notice_title"]
           and normalized_text(inputs["legal_name"]) in normalized_text(data["notice_title"]), "NOTICE")
    body = BeautifulSoup(data["notice_content"], "html.parser").get_text("\n", strip=True)
    _check(normalized_text(inputs["legal_name"]) in normalized_text(body), "PRODUCT")
    return body, published


def _nav(inputs, sources):
    doc, ref = _original(inputs, "target_nav_ref", sources)
    data = doc["data"]
    columns = data["fields"]
    _check(doc["code"] == 0 and data["has_more"] is False and len(columns) == len(set(columns)), "NAV_PAGE")
    rows = [dict(zip(columns, row, strict=True)) for row in data["items"]]
    days = [date.fromisoformat(row["nav_date"]) for row in rows]
    params = ref["params_without_credentials"]
    _check(days and params["ts_code"] == "002112.OF" and all(r["ts_code"] == params["ts_code"] for r in rows)
           and len(set(days)) == len(days) and max(days).isoformat() == MONTH, "NAV_SCOPE")
    end = rows[days.index(max(days))]
    _check(Decimal(str(end["unit_nav"])) > 0 and date.fromisoformat(end["ann_date"]).isoformat() < DAY,
           "NAV_END")
    lower, upper = (date.fromisoformat(params[k]) for k in ("start_date", "end_date"))
    _check(lower <= max(days) <= upper, "NAV_REQUEST")
    return dict(month_end=MONTH, requested=[str(lower), str(upper)], observed=[str(min(days)), str(max(days))],
                rows=len(days), outside_request=sum(not lower <= day <= upper for day in days),
                next_step="核请求参数和响应范围的关联，范围外数据隔离。单个端点不足以证明历史齐全。")


def _active(code, bundle):
    domestic = code == "002112"
    key = "active_r5_partial_calculation" if domestic else "fee_calculation"
    inputs = _input(bundle, key)
    _check(inputs["fund_code"] == code and inputs["share_class"] == "C"
           and inputs["legal_name"] == bundle["identity"]["legal_name"], "FEE_IDENTITY")
    sources = {}
    prefix = "fee_" if domestic else ""
    summary, published = _notice(inputs, prefix + "summary_ref", sources, "产品资料概要")
    prospectus, _ = _notice(inputs, prefix + "prospectus_ref", sources, "招募说明书")
    # 仅运行原有纯提取函数，绕开持久化解析缓存。只交付历史费用场景，不生成评分。
    fees = fee_profile.__wrapped__(summary, code=code, share_class="C", legal_name=inputs["legal_name"],
                                   supporting_text=prospectus, published_on=published)["fees"]
    role = "current_report_ref" if domestic else "primary_ref"
    report, report_date = _notice(inputs, role, sources, "季度报告")
    management = inputs if domestic else _input(bundle, "management_calculation")
    claims = management["current_claims" if domestic else "claims"]
    _check(code in report and claims and all(c["source_hash"] == inputs[role] and c["quote"].strip()
           and normalized_text(c["quote"]) in normalized_text(report) for c in claims), "MANAGER_QUOTES")
    facts = dict(input_archive=bundle[key]["input_archive"]["sha256"], originals=sources,
                 fee_publication=published, cost_10000_cny_365d=annual_fee_score(fees)["cost_cny"],
                 report_publication=report_date, report_quotes=len(claims))
    if domestic:
        facts.update(nav=_nav(inputs, sources), selected=inputs["selected_dimensions"],
                     absent_components=[k for k in ("monthly_performance_ref", "monthly_portfolio_ref")
                                        if not inputs.get(k)])
    else:
        facts["management_archive"] = bundle["management_calculation"]["input_archive"]["sha256"]
    return facts


def _chip(bundle):
    ref = bundle["research_archive"]
    doc = _archive(ref)
    _check(set(doc["observations"]) == set(NAMES), "CHIP_DEFAULT")
    # 只用归档观测重放，原公式会为缺项生成默认分，故独立拒绝空项或超期项。
    replay = calculate(dict(bundle, reviewed_document=doc))["dimensions"]
    _check(all(row["state"] != "默认分" for row in replay.values()), "CHIP_DEFAULT")
    return dict(observation_archive=ref["sha256"], observations={
        name: dict(as_of=item["as_of"], state=replay[name]["state"], links=len(item["sources"]),
                   hashes=sum(bool(src.get("sha256")) for src in item["sources"]))
        for name, item in doc["observations"].items()
    }, holding_date=doc["observations"]["holdings"]["values"]["report_date"],
        fee_date=doc["observations"]["fee"]["values"]["disclosure_date"])


def _diagnosis(code, key, facts):
    if code == "008888":
        item = facts["observations"].get("fee" if key == "cost" else key)
        if item:
            return "归档观测有来源链接，底层原件待定位", "观测重算成功，" + item["state"]
        return "同日穿透原件待核", "五项公式不覆盖该专项"
    if key == "cost":
        return "已核概要及招募书原文", "已重算万元持有365天费用，条款延续性待核"
    if key == "management":
        return "已核季报引文，任期与治理未全核", "待补完整管理输入后重算"
    if key in {"risk", "return", "stability", "C06", "C08"}:
        return ("已核本C月末端点，响应范围待核" if code == "002112" else "历史序列未核"), "缺同口径历史输入"
    return "有季报，专项覆盖未核", "待核分项输入及计算"


def inspect_fund(code, index):
    folder = LOCAL / f"daily-prediction-{DAY.replace('-', '')}-fund-{code}"
    receipt = _load(folder / "supplement-funds" / f"{code}.json")
    catalog = _load(folder / "supplement-catalog.json")
    control = _load(folder / "commander.json")
    monthly = _load(folder / "monthly-compilation-status.json")
    identity = control["identity"]
    _check(identity["scope"] == monthly["scope"] == [code] and identity["day"] == receipt["day"] == DAY
           and all(identity[k] == receipt[k] == catalog[k] for k in ("job_id", "window"))
           and index["inputs"][code] == {"catalog_hash": digest(catalog), "receipt_hash": digest(receipt)},
           "BATCH")
    month, = monthly["items"]
    _check(month["fund_code"] == code and month["as_of_date"] == MONTH
           and month["required_month"] == MONTH[:7], "MONTH")
    if code == "008888":
        bundle, = _json(LOCAL / "rating-008888-composite-202611/dossier.json")["entries"]
    else:
        path = folder / "monthly" / MONTH[:7] / code / "reviewed-bundle.json"
        _check(Path(month["reviewed_bundle_path"]) == path, "BUNDLE_PATH")
        bundle = _json(path)
    _check(bundle["fund_code"] == code and bundle["as_of_date"] == MONTH and bundle["share_class"] == "C",
           "BUNDLE_SCOPE")
    facts = _chip(bundle) if code == "008888" else _active(code, bundle)
    tasks = {r["field"]: r for r in catalog["tasks"]}
    old = {r["field"]: r for r in receipt["items"]}
    rows, seen = [], set()
    for row in index["rows"]:
        if row["fund_code"] != code or row["output"] != "评分":
            continue
        field = row["field"]
        key = field.removeprefix("rating_") if field.startswith("rating_") else row["route"]
        _check(key in NEXT[code] and key not in seen and old[field]["status"] == row["old_status"]
               and old[field]["required_date"] == row["required_date"] == tasks[field]["required_date"] == MONTH,
               "ROW")
        seen.add(key)
        raw, calculation = _diagnosis(code, key, facts)
        rows.append(dict(field=field, required_date=MONTH, route=row["route"], old_status=row["old_status"],
                         collection=tasks[field].get("collection"), raw=raw, calculation=calculation,
                         next_step=NEXT[code][key]))
    _check(seen == set(NEXT[code]), "COVERAGE")
    return dict(month=MONTH, monthly_status=month["status"], input_digest=digest(bundle),
                handoff=dict(assigned=code in control["assignments"], accepted=code in control["acceptances"],
                             events=dict(Counter(e["action"] for e in control["events"]))),
                facts=facts, rows=rows)


def main():
    index = _json(BASE / "inventory-audit.json")
    _check(index["day"] == DAY and index["matched"] == 203, "INDEX")
    funds = {code: inspect_fund(code, index) for code in NEXT}
    rows = [row for fund in funds.values() for row in fund["rows"]]
    totals = dict(rows=len(rows), rating_unattempted=sum(row["old_status"] == "NOT_ATTEMPTED"
                  and row["field"].startswith("rating_") for row in rows),
                  old_statuses=dict(Counter(row["old_status"] for row in rows)), accepted_now=0)
    result = dict(day=DAY, summary=totals, funds=funds, inventory_digest=digest(index),
                  scope="只核当轮索引和指定月评档案。交接按基金统计，接收不代表逐项通过。"
                        "未核来源授权、全部修订、完整披露或正式发布。下一步含旧档线索，须按原始资料再查。",
                  integration="日常取证先读已发布输入，再查 evidence_v1 或 typed_disclosure。"
                              "本次直接查主动分项输入、芯片五项观测及费用与管理独立输入，均需适配。"
                              "旧回执未记录实际回退分支，不据此断定当时调用原因。")
    path = BASE / "rating-dependencies.json"
    _check(path.resolve() == path, "OUTPUT")
    raw = canonical(result).encode("utf-8")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    _check(_json(path) == result, "READBACK")
    print(canonical(totals))


if __name__ == "__main__":
    main()
