"""只核对 12 月 16 日底稿与原始登记。只取索引，不访问原件、账本、网络或生产业务。"""

import json
import re
from collections import Counter
from pathlib import Path

from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_topics import OPTIONAL, TOPICS

PROJECT = Path(__file__).resolve().parents[2]
DAY = "2026-12-16"
PERIODS = {"一日": ["T1"], "五日": ["T5_V1"], "二十日": ["T20_V1"], "半年": ["M6_V1"], "未列": []}
PERIODS["四期"] = ["T1", "T5_V1", "T20_V1", "M6_V1"]
WORK = {"S": "来源核查", "C": "数据准备与计算", "J": "分析或业务读回", "H": "到期核对"}
# 这里只列拟核对的来源类别。是否有权访问、原件是否可读及数据是否可用一律另验。
SOURCES = {
    "S01": ("管理人正式文件", "法定披露平台"), "S02": ("管理人公告", "法定披露平台"),
    "S03": ("基金估值与申赎公告", "交易所日历"), "S04": ("合同约定汇率", "官方汇率对照"),
    "S05": ("指数发布方或目标基金", "获授权同口径行情"), "S06": ("交易所正式收盘", "获授权同口径行情"),
    "S07": ("常规时段收盘", "获授权行情对照"), "S08": ("联接与目标基金定报", "指数发布方"),
    "S09": ("公司原始公告", "法定披露平台"), "S10": ("发布机关原文", "执行单位披露"),
    "S11": ("公司财报", "交易所披露"), "S12": ("机构原始研究", "公开论据"),
    "S13": ("管理人份额披露", "交易所成交对照"), "S14": ("合规公开讨论", "回到原始披露"),
    "C01": ("本类净值分红与基准", "同月比较组归档"), "C02": ("定期报告", "交易所及管理人披露"),
    "C03": ("本类合同及费率", "更新招募书"), "C04": ("定报权重和正式收盘", "持仓变动披露"),
    "C05": ("境外收盘与合同汇率", "估值与申赎日历"), "C06": ("历史比较组", "同月净值归档"),
    "C07": ("交易所公司行动", "发行人公告"), "C08": ("本类净值及分红", "合同人民币基准"),
    "C09": ("完整持仓定报", "管理人申赎披露"), "J01": ("本轮冻结事实", "同批发布回执"),
    "J02": ("同账户正式记录", "同批版本归档"), "J03": ("同账户有效账本", "同账户业务版本回执"),
    "J04": ("本类交易条款", "当期申赎公告"), "J05": ("同账户穿透持仓", "适用份额公告"),
    "H01": ("到期实际净值", "同日分红核验"),
}
STEPS = {
    "C01": "核评分月份与净值分红序列，再查计算和归档",
    "C02": "核评分月披露覆盖及原始分项，再查计算和归档",
    "C03": "核评分月本类有效条款，再查计算和归档",
    "C04": "对齐持仓和收盘后核敞口计算",
    "C06": "查当月比较组及净值缺日", "C07": "查特殊证券公司行动和停牌区间",
    "J01": "核本周期冻结输入、分析交接与发布版本",
    "J05": "核建议上游依赖与业务读回入口", "S09": "核公司与持仓关联及原文采集入口",
}


def _index(rows, code):
    result = {}
    for row in rows:
        key = (row["fund_code"], row["field"], row["required_date"])
        if key in result or key[0] != code:
            raise ValueError("INVENTORY_DUPLICATE_OR_WRONG_FUND")
        result[key] = row
    return result


def _annex(text):
    routes, rows, topics, counts = {}, {}, {}, {}
    code = None
    for line in text.splitlines():
        if match := re.fullmatch(r"## (\d{6}) 共 (\d+) 项", line):
            code, size = match.groups()
            if code in counts:
                raise ValueError("INVENTORY_DUPLICATE_SECTION")
            counts[code] = int(size)
        if not line.startswith("| "):
            continue
        cells = [s.strip().strip(chr(96)) for s in line.strip("|").split("|")]
        if re.fullmatch(r"[SCJH]\d\d", cells[0]):
            route, level, title, action = cells
            if route in routes or route not in SOURCES:
                raise ValueError("INVENTORY_ROUTE_INVALID")
            routes[route] = dict(work=WORK[route[0]], importance=level, category=title, check=action,
                                 proposed_sources=SOURCES[route])
        elif len(cells) == 4 and re.fullmatch(r"\d{6}", cells[0]):
            fund, field, routes_text, _ = cells
            if (fund, field) in topics:
                raise ValueError("INVENTORY_TOPIC_DUPLICATE")
            topics[fund, field] = re.findall(r"[SCJH]\d\d", routes_text)
        elif code and cells[0].isdigit():
            _, field, day, status, affects, route = cells
            key = (code, field, None if day == "未填" else day)
            if key in rows or route not in routes or affects not in PERIODS:
                raise ValueError("INVENTORY_ANNEX_INVALID")
            rows[key] = (status, PERIODS[affects], route)
    if not rows or Counter(k[0] for k in rows) != counts:
        raise ValueError("INVENTORY_COUNT_CHANGED")
    return rows, routes, topics, counts


def _nested(value):
    if isinstance(value, dict):
        for key, sha in (("raw_path", "raw_sha256"), ("file", "sha256")):
            if isinstance(value.get(key), str) and value[key].strip() and re.fullmatch(
                r"[a-fA-F0-9]{64}", str(value.get(sha, ""))
            ):
                yield key
        for child in value.values():
            yield from _nested(child)
    elif isinstance(value, list):
        for child in value:
            yield from _nested(child)


def _triage(status, route, nested):
    if route == "J03":
        return "内部账本待核", "只核本人账户、对应时点和业务版本"
    if status == "NOT_ATTEMPTED":
        return "取数或验收入口待定位", STEPS.get(route, "核任务交接与采集实现")
    if status == "REUSED_VERIFIED":
        if nested:
            return "嵌套候选待验", "回读候选原件并核摘要、公开时间、适用范围及同版查变"
        return "来源待定位", "查原估值日历版本、生效范围与当轮回执" if route == "S03" else "定位独立原始证据"
    if status == "NOT_PUBLISHED":
        return "旧登记未公布", "待到期实际值公布再单独核对"
    if status == "ACCESS_REQUIRED":
        return "旧登记受限", "权限确认或合规公开来源可用后复查"
    if status == "NEW_VERIFIED":
        return "旧新核待复验", "按本路径复核原始证据、时点和版本"
    return "可得性未明", "按本路径核实未决依赖与适用口径"


def audit(annex, batches):
    expected, routes, topics, counts = _annex(annex)
    if set(counts) != set(batches):
        raise ValueError("INVENTORY_FUNDS_CHANGED")
    rows, inputs = [], {}
    for code, (catalog, receipt) in batches.items():
        if (receipt["day"] != DAY or receipt["fund_code"] != code or not receipt["job_id"]
                or not receipt["window"] or any(receipt[k] != catalog[k] for k in ("job_id", "window"))):
            raise ValueError("INVENTORY_BATCH_CHANGED")
        tasks = _index(catalog["tasks"], code)
        items = _index(receipt["items"], code)
        if tasks.keys() != items.keys() or tasks.keys() != {k for k in expected if k[0] == code}:
            raise ValueError("INVENTORY_KEY_MISMATCH")
        inputs[code] = {"catalog_hash": digest(catalog), "receipt_hash": digest(receipt)}
        for key, item in items.items():
            status, affects, route = expected[key]
            if item["status"] != status or tasks[key]["affects"] != affects:
                raise ValueError("INVENTORY_HISTORY_MISMATCH")
            # 未尝试登记里也有文件字段。文件只能算嵌套线索，不能据此更改旧状态。
            nested = sorted(set(_nested(item.get("observations"))))
            gap, action = _triage(status, route, nested)
            ref = str(item.get("evidence_ref", "")).replace("\\", "/")
            output = ("评分" if key[1].startswith("rating_") or route in {"C06", "C07", "C08", "C09"}
                      else "建议" if key[1].startswith("advice_") else "到期核对" if route == "H01" else "预测")
            rows.append(dict(fund_code=code, field=key[1], required_date=key[2], old_status=status, affects=affects,
                             output=output, route=route, gap=gap, next_step=action, nested=nested,
                             self_ref=ref.endswith(f"/supplement-funds/{code}.json"),
                             top_hash=bool(item.get("evidence_sha256")), public_ref=bool(item.get("public_sources"))))
    actual = {(code, "analysis_" + name) for code in counts for name in TOPICS.get(code, {})}
    if "017437" in counts:
        actual.add(("017437", OPTIONAL))
    if topics.keys() != actual or any(not ids or set(ids) - routes.keys() for ids in topics.values()):
        raise ValueError("INVENTORY_TOPICS_CHANGED")
    reuse = [r for r in rows if r["old_status"] == "REUSED_VERIFIED"]
    return dict(day=DAY, scope="仅核历史登记。来源为拟核主源与对照，权限、可得性、原件和业务结果均未验。",
                inputs=inputs, annex_hash=digest(annex), matched=len(rows), counts=counts, verified_now=0,
                statuses=Counter(r["old_status"] for r in rows), gaps=Counter(r["gap"] for r in rows),
                not_attempted_routes=Counter(r["route"] for r in rows if r["old_status"] == "NOT_ATTEMPTED"),
                reused_candidates=Counter("+".join(r["nested"]) or "none" for r in reuse),
                reused_self_without_sources=sum(
                    r["self_ref"] and not r["top_hash"] and not r["public_ref"] for r in reuse
                ),
                routes=routes, rows=rows, separate_topics=[
                    dict(fund_code=c, field=f, optional=f == OPTIONAL, routes=ids, status="另行待核")
                    for (c, f), ids in topics.items()])


def _load(path):
    if path.absolute() != path.resolve() or path.stat().st_size > 1_000_000:
        raise ValueError("INVENTORY_INDEX_PATH_INVALID")
    record = json.loads(path.read_bytes())
    if set(record) != {"payload", "hash"} or digest(record["payload"]) != record["hash"]:
        raise ValueError("INVENTORY_INDEX_HASH_CHANGED")
    return record["payload"]


def main():
    annex = (PROJECT / "docs_zhx/requirements" / f"fund-research-inventory-{DAY}.md").read_text(encoding="utf-8")
    local = PROJECT / ".local-runs"
    batches = {}
    for code in _annex(annex)[3]:
        root = local / f"daily-prediction-{DAY.replace('-', '')}-fund-{code}"
        batches[code] = (_load(root / "supplement-catalog.json"), _load(root / "supplement-funds" / f"{code}.json"))
    result = audit(annex, batches)
    report = local / "daily-recovery/reports" / DAY / "inventory-audit.json"
    if report.absolute() != report.resolve():
        raise ValueError("INVENTORY_REPORT_PATH_INVALID")
    raw = canonical(result).encode("utf-8")
    if not report.exists():
        with report.open("xb") as stream:
            stream.write(raw)
    if report.read_bytes() != raw:
        raise ValueError("INVENTORY_REPORT_MISMATCH")
    print(canonical({k: v for k, v in result.items() if k not in {"routes", "rows", "inputs", "separate_topics"}}))


if __name__ == "__main__":
    main()
