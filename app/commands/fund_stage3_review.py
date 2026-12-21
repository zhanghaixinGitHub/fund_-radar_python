"""第三阶段 T09、T10。复读固定回执、本地原件和只读登记，不发起行情请求、补跑或授权。"""

import argparse
import json
from collections import Counter
from hashlib import sha256

from app.commands import fund_daily_f01_qualification as f01
from app.commands import fund_daily_source_audit as baseline
from app.commands import fund_stage3_candidates as candidates
from app.commands import fund_stage3_domestic as domestic
from app.commands import fund_stage3_history as history_check
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import now
from app.services.fund_stage3_matrix import CODES, TS, api_cards, index_mapping, missing_inputs, reconcile
from app.services.fund_stage3_notices import inspect
from app.services.fund_stage3_overseas_treasury import review_treasury
from app.services.fund_stage3_terms import ISSUERS, inspect_terms, require
from app.services.prediction_trial_v2 import storage_check

ROOT = baseline.BASELINE.parent
OUT = ROOT / "stage3-review.json"
PINS = {
    "ready-preflight": baseline.EXPECTED,
    "r01-source-audit": "662ebbc4b996b8a274d91ffc2344a8059388a889d38818c82c1230824868f8c6",
    "ready-sources": "f8d48dd739d3c8bdb05653e172e01ece401719b05b3f4db6f2ee62ff8adb13e8",
    "stage3-domestic": domestic.FIRST_HASH,
    "stage3-domestic-followup": domestic.FOLLOW_HASH,
    "stage3-domestic-crosscheck": domestic.MATCH_HASH,
    "stage3-candidates": "3991caa48fee9cbbb149e8705f726ff2a31a7a092cc11c50bf6c3443e1c809e7",
    "stage3-overseas": "c735c2499cb8d6dd9fc0cb908a8bc65fcdf50e0b743861d75b66ad1bc702ada7",
    "stage3-grant-history": "636b40309a460ce59e69658a18fc0e5225e890c91ac00011da7dc1ba6a0484c0",
    "stage3-history": "695de1de1ad813309663026758df3c5b70620661c39ccfcd39f165bc09efed92",
}
# 所有指针都指向原回执，不把查询样例和试算复制成新的事实包。
OTHER = {
    "disclosures": ("ORIGINAL_REQUIRED", "管理人、交易所或公司披露原文", "同版法定披露及更正", "f01-inventory"),
    "notices": ("SCOPE_REVIEW", "本份额公告及合同正文", "法定披露平台同版全文", "notices"),
    "calendar": ("PERIOD_REVIEW", "境内交易日历", "管理人估值与暂停安排", "calendar-ledger-review"),
    "benchmark": ("BASIS_REVIEW", "各期管理人合同及组合基准", "同口径授权分项逐期复核", "terms"),
    "deposit": ("BASIS_REVIEW", "管理人指定的存款利率表", "人民银行原件只作口径对照", "terms"),
    "bond": ("ACCESS_UNCONFIRMED", "中债综合全价总值授权原件", "同名不替换，待编制方确认", "terms"),
    "index_mapping": ("DEVELOPMENT_REQUIRED", "000171.CSI", "中证 000171 同版原件", "index_mapping"),
    "peers": ("PERIOD_REVIEW", "当月冻结成员及原始净值分红", "同期管理人披露", "rating-dependencies"),
    "policy": ("ORIGINAL_REQUIRED", "发文机关正式政策", "主管机关执行文件及实际落实记录", "f01-inventory"),
    "research": ("MANUAL_ONLY", "有公开使用依据的机构原文", "公司或监管披露独立核实事实部分", "f01-inventory"),
    "discussion": ("MANUAL_ONLY", "获许可的公开讨论", "无许可则保留线索，不作方向依据", "f01-inventory"),
    "flows": ("ORIGINAL_REQUIRED", "交易所份额与成交", "基金定报，不以估算流量替代申赎", "f01-inventory"),
    "terms": ("NEW_BATCH_REQUIRED", "当期申赎、持有期与渠道条款", "最新适用的管理人变更公告", "notices"),
    "ledger": ("NEW_BATCH_REQUIRED", "当前本人正份额账本", "仅允许同账户同版本回放", "stage3-candidates"),
    "portfolio": ("PERIOD_REVIEW", "报告期及本期实际披露", "报告更正及股权变动公告", "stage3-candidates"),
    "frozen": ("DEPENDENCIES", "同批冻结资料及四周期分析", "同版冻结证据回放", "f01-inventory"),
    "readback": ("DEPENDENCIES", "本批评分及预测发布", "同发布编号原始记录", "f01-inventory"),
    "maturity": ("DUE_ONLY", "已到期预测对应正式净值", "同估值日管理人公告", "f01-inventory"),
}


def load(path, expected, cap=262144):
    require(path.resolve() == path.absolute() and 0 < path.stat().st_size <= cap, "INPUT_BOUNDARY")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, "INPUT_CHANGED_" + path.stem)
    return json.loads(raw)


def inputs():
    data = {k: load(ROOT / (k + ".json"), v) for k, v in PINS.items()}
    old, hashes = f01.load_reports()
    require(
        sha256((f01.BASE / "f01-rating.json").read_bytes()).hexdigest()
        == data["stage3-domestic-followup"]["prior_rating_sha256"],
        "RATING_RECEIPT",
    )
    for name in (
        "f01-qualification",
        "rating-dependencies",
        "candidate-integrity",
        "calendar-ledger-review",
        "market-timing-review",
        "f01-review",
        "f02-replay",
    ):
        path = f01.BASE / (name + ".json")
        hashes[name] = sha256(f01.small_file(path, 1048576)).hexdigest()
        old[name] = load(path, hashes[name], 1048576)
    require(old["f01-qualification"]["input_sha256"] == {k: hashes[k] for k in f01.CORE}, "F01_LINKS")
    candidates.verify(data["stage3-candidates"], old["inventory-audit"])
    history_check.verify(data["stage3-history"])
    require(all(hashes[k] == v for k, v in data["stage3-candidates"]["input_sha256"].items()), "CANDIDATE_LINKS")
    return {**old, **data}, hashes


def us_checks(report, history):
    tasks = report["access"]["tasks"]
    keys = {(r["field"], r["period"]) for r in tasks}
    require(
        len(keys) == len(tasks) == 31
        and len(report["access"]["sources"]) == 8
        and all(not r["accepted"] and r["authorization"] == "NO_MATCH" for r in tasks),
        "US_ACCESS_CHANGED",
    )
    require(
        report["market"]["cutoff"] == "2026-12-17T07:00:00+08:00"
        and history["historical_cutoff"] == "2026-12-16T00:30:00+08:00",
        "US_CUTOFF",
    )
    hist = history["rows"]
    require(
        len(hist) == 19
        and len({r["receipt_id"] for r in hist}) == 19
        and {r["request_id"] for r in hist} == history["requests"].keys()
        and len(history["requests"]) == 12
        and not any(r["production_accepted"] for r in hist)
        and Counter(h for r in hist for h in r["horizons"]) == history["by_horizon"],
        "US_HISTORY",
    )
    treasury = report["treasury"]
    require(
        treasury["control"]["matches"]
        and not treasury["before_cutoff_proven"]
        and treasury["status"] == "SAMPLE_VERIFIED"
        and treasury["count"] == 19,
        "UST",
    )
    require(
        len(report["quarters"]["rows"]) == 3 and all(not x["automatic_fill"] for x in report["quarters"]["rows"]),
        "QUARTER_MAPPING",
    )
    return {
        "tasks": len(tasks),
        "matched_grants": 0,
        "categories": 8,
        "pending_by_horizon": history["by_horizon"],
        "historical_clues": 19,
        "original_requests": 12,
        "verified_yield_samples": treasury["count"],
        "approval": False,
        "reference": "stage3-overseas.json",
        "historical_reference": "stage3-history.json",
    }


def qualified(data):
    first, second, cross = (data["stage3-domestic" + k] for k in ("", "-followup", "-crosscheck"))
    old = data["f01-qualification"]
    grant = first["grants"][TS]
    require(
        first["period"] == "2026-12-16"
        and second["historical_quarantine_lifted"] is False
        and all(not d["production_accepted"] and not d["production_writes"] for d in (first, second, cross)),
        "DOMESTIC_SCOPE",
    )
    require(
        set(first["nav_checks"]) == set(CODES)
        and set(first["index_checks"]) == set(data["r01-source-audit"]["domestic"])
        and all(not v["receipts_before_cutoff"] for v in first["index_checks"].values()),
        "CAPTURE_STATUS",
    )
    require(
        set(first["peer_dividends"]) == {"012630", "012970"}
        and not any(v["zero_inferred"] for v in first["peer_dividends"].values()),
        "DIVIDEND_ASSUMPTION",
    )
    range_check = second["samples"]["fund_nav/002112.OF"]
    require(
        range_check["outside_count"] == 0
        and not range_check["missing_dates"]
        and len(range_check["days"]) == 4
        and all(range_check["matched_all_requested_values"].values())
        and set(range_check["days"]) == set(range_check["matched_all_requested_values"]),
        "NAV_RANGE",
    )
    require(grant["verified_at"] == data["r01-source-audit"]["registration_screen"][TS]["verified_at"], "TERMS_CHANGED")
    checks = f01.sample_switches()
    require(
        checks == old["synthetic"]
        and len(checks) == 20
        and {k: v["decision"] for k, v in checks.items()} == first["boundaries"]["isolated"],
        "SWITCH_REPLAY",
    )
    return {
        "apis": api_cards(first, second, cross, old["provider_cards"]),
        "index_mapping": index_mapping(first, second, cross),
        "grants": first["grants"],
        "nav_checks": first["nav_checks"],
        "index_checks": first["index_checks"],
        "dividends": first["peer_dividends"],
        "historical_nav": {"days": range_check["days"], "status": range_check["status"], "old_response": "QUARANTINED"},
        "switch_examples": first["boundaries"]["isolated"],
    }


def historical_permission(record, terms):
    initial, quote = record["earlier_registry_snapshot"], record["index_980017"]
    require(
        not record["production_accepted"]
        and not record["production_writes"]
        and initial["same_registry_row"]
        and initial["same_api_list"]
        and initial["verified_files"] == 13
        and "index_daily" in initial["authorized_api_names"]
        and quote["rows"] == 726
        and not quote["scope_proven"]
        and not quote["has_grant_version"]
        and quote["original"]["sha256"] == terms["proofs"]["index"]["sha256"]
        and quote["acquired_at"] == terms["proofs"]["index"]["received_at"]
        and record["conclusions"]["eligibility"] == "HISTORICAL_SCOPE_NOT_PROVEN",
        "HISTORY_GRANT",
    )
    return {"reference": "stage3-grant-history.json", **record["conclusions"]}


def source_catalog(data, cards):
    catalog = {k: dict(status=v[0], primary=v[1], backup=v[2], proof=v[3]) for k, v in OTHER.items()}
    catalog.update(
        {
            k: dict(
                status=r["decision"], primary=r["primary"], backup=r["fallback"], proof="stage3-domestic.json#apis/" + k
            )
            for k, r in cards["apis"].items()
        }
    )
    catalog["manager"] = {
        "status": "BY_FUND_AND_FIELD",
        "primary": ISSUERS,
        "backup": "同份额法定披露与登记接口",
        "proof": "stage3-domestic.json#nav_checks",
    }
    for k, r in data["stage3-overseas"]["access"]["sources"].items():
        status = "DEVELOPMENT_REQUIRED" if k == "US_REAL_YIELD" else "ACCESS_UNCONFIRMED"
        catalog["us:" + k] = dict(
            status=status,
            primary=r["primary"],
            backup=r["fallback"],
            proof="stage3-overseas.json#access/sources/" + k,
            next=r["next"],
        )
    for name, row in catalog.items():
        # 用途和有效期只从对应的登记取。没有登记的公开网页始终保留未核。
        grant = cards["grants"][TS] if name in cards["apis"] else {}
        row.update(
            allowed_use=grant.get("allowed_use"),
            verified_at=grant.get("verified_at"),
            valid_until=grant.get("valid_until"),
            retention_days=grant.get("retention_days"),
            version=grant.get("version"),
            production_approved=False,
        )
    catalog["manager"]["nav_by_share"] = {code: r["production_route"] for code, r in cards["nav_checks"].items()}
    catalog["manager"]["registered_nav_only"] = {"002112": "DBFUND_OFFICIAL_NAV"}
    catalog["us:US_REAL_YIELD"].update(
        license_reference="stage3-overseas.json#treasury", allowed_use="CC0 1.0 公开候选。尚未登记为本项目生产来源。"
    )
    return catalog


def handoff():
    return [
        ("002112", "000171.SH", "DEVELOPMENT_REQUIRED", "供应商代码映射、原始回包与显示精度并验", "index_mapping"),
        (
            "002112",
            "fund_manager",
            "PROGRAM_REVIEW",
            "离任日期文本占位与管理人公告逐人比对",
            "stage3-domestic-crosscheck",
        ),
        ("002112", "CBA00203", "ACCESS_UNCONFIRMED", "用途书面许可及两套内部编号对应关系", "terms"),
        ("002112", "旧净值区间", "HISTORY_ONLY", "新请求4日相符，旧越界包不得解除隔离", "stage3-domestic-followup"),
        ("008888", "official_benchmark", "ACCESS_UNCONFIRMED", "限38个缺日，先核准官网版本和保留范围", "terms"),
        ("008888", "012630/012970", "EMPTY_UNRESOLVED", "核实施公告及完整历史，空表不按零处理", "stage3-domestic"),
        (
            "017437",
            "US_REAL_YIELD",
            "DEVELOPMENT_REQUIRED",
            "CC0 样本已核。登记后核实际公开和实收时刻",
            "stage3-overseas",
        ),
        ("017437", "境外行情及汇率", "ACCESS_UNCONFIRMED", "核31项权限及三个周日估值映射", "stage3-overseas"),
        ("017437", "旧目录", "HISTORY_ONLY", "收到同请求、同版早期凭据再复查", "stage3-history"),
        ("008888/017437", "人民币活期", "BASIS_REVIEW", "核来源、利率有效期和税后日计提方法", "terms"),
        ("002112/008888", "四指数", "WINDOW_REQUIRED", "仅在获准且窗口有效时收取，同源只收一次", "stage3-domestic"),
        ("全部", "公告", "SCOPE_REVIEW", "按份额及生效日解读合并公告，核更正和正式持仓", "notices"),
        ("全部", "执行条件", "NEW_BATCH_REQUIRED", "原轮未启动，不从历史交易规则推断当前可执行", "ready-preflight"),
    ]


def build(data, hashes, live, replay):
    base = data["r01-source-audit"]
    require(
        {k: v for k, v in base.items() if k != "checked_at"} == {k: v for k, v in live.items() if k != "checked_at"},
        "REFRESH_BASELINE_REQUIRED",
    )
    dossier = data["f01-inventory"]
    rows = reconcile(data["inventory-audit"], dossier, data["rating-dependencies"], data["stage3-candidates"])
    cards = qualified(data)
    sources = source_catalog(data, cards)
    require({k for r in rows for k in r["sources"]} == sources.keys(), "SOURCE_LINK")
    require(all(r["original_evidence"].removesuffix(".json") in hashes for r in rows), "UNLINKED_RECEIPT")
    terms = inspect_terms(base, live, data["ready-sources"]["bond"])
    cards["grant_history"] = historical_permission(data["stage3-grant-history"], terms)
    notices = {code: inspect(code, data["f01-notices"]) for code in CODES}
    us = us_checks(data["stage3-overseas"], data["stage3-history"])
    require(review_treasury(probe=False) == data["stage3-overseas"]["treasury"], "TREASURY_RECEIPT_CHANGE")
    funds = data["ready-preflight"]["funds"]
    tasks = missing_inputs(funds)
    require(
        all(set(t["sources"]) <= sources.keys() for items in tasks.values() for t in items.values()),
        "INPUT_SOURCE_LINK",
    )
    require({k: len(v) for k, v in tasks.items()} == {"002112": 22, "008888": 16, "017437": 22}, "PREFLIGHT_COVERAGE")
    return dict(
        scope="STAGE3_20261217_REVIEW_ONLY",
        production_accepted=0,
        production_writes=False,
        automatic_grants_issued=0,
        market_requests_on_replay=0,
        input_sha256=PINS,
        original_sha256=hashes,
        old_cutoff=data["stage3-candidates"]["cutoff"],
        cutoffs={k: v["cutoff"] for k, v in funds.items()},
        counts={
            "old": CODES,
            "states": dossier["original_status"],
            "total": len(rows),
            "topics": 12,
            "optional": 1,
            "ability": dict(Counter(r["ability"] for r in rows)),
            "current": dict(Counter(r["finding"] for r in rows)),
            "missing_inputs": {k: len(v) for k, v in tasks.items()},
        },
        replay=replay,
        output_columns=dossier["outputs"],
        impacts=dossier["effects"],
        route_definitions=data["inventory-audit"]["routes"],
        source_catalog=sources,
        rows=rows,
        terms=terms,
        notices=notices,
        domestic=cards,
        overseas=us,
        missing_inputs=tasks,
        action_columns=["范围", "字段", "状态", "下一步及复查条件", "依据"],
        actions=handoff(),
        limits="按固定样本复核，每行保留原键及全部输出影响。时间、原件和许可分别判断。"
        "未获许可的渠道不查询。未取得正常或边界实样的项目仍待核，模拟样例不等于真实生产通过。",
    )


def verify(report, data):
    expected = reconcile(
        data["inventory-audit"], data["f01-inventory"], data["rating-dependencies"], data["stage3-candidates"]
    )
    require(
        report["production_writes"] is False
        and report["market_requests_on_replay"] == 0
        and all(row["production_approved"] is False for row in report["source_catalog"].values()),
        "UNEXPECTED_APPROVAL",
    )
    require(
        report["rows"] == expected
        and not report["production_accepted"]
        and not report["automatic_grants_issued"]
        and report["input_sha256"] == PINS
        and len(report["rows"]) == 216,
        "REPORT_MISMATCH",
    )
    require(report["content_hash"] == digest({k: v for k, v in report.items() if k != "content_hash"}), "REPORT_HASH")


def run(save=False):
    storage_check("2026-12-17T00:00:00+08:00")
    data, hashes = inputs()
    replay = {"f01": f01.crosscheck(), "domestic": domestic.review()}
    live = baseline.audit()
    report = build(data, hashes, live, replay)
    report = json.loads(canonical(report))
    report["content_hash"] = digest(report)
    verify(report, data)
    raw = canonical(report).encode()
    require(len(raw) < 512 * 1024 and OUT.resolve() == OUT, "OUTPUT_BOUNDARY")
    storage_check("2026-12-17T00:00:00+08:00")
    if save and not OUT.exists():
        with OUT.open("xb") as fp:
            fp.write(raw)
    if OUT.exists():
        saved = load(OUT, sha256(raw).hexdigest(), 512 * 1024)
        verify(saved, data)
    return {
        "checked_at": now().isoformat(),
        "status": "REVIEW_ONLY",
        "summary": report["counts"],
        "live_checked_at": live["checked_at"],
        "read_back": OUT.exists(),
        "bytes": len(raw),
        "sha256": sha256(raw).hexdigest(),
        "production_accepted": 0,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="首次写入固定日期的调查回执。重跑只读回，不覆盖。")
    print(canonical(run(parser.parse_args().save)))
