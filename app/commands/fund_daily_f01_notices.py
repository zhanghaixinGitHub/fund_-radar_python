"""离线复核两份合并公告及合同。固定历史样例，无业务验收或回写。"""

import re
from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup

from app.commands.fund_daily_rating_dependencies import BASE, DAY, LOCAL, _json, _load
from app.integrations.public_fund_reports import BODY_URL, announcement_body_version, announcement_params
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import ROOT as SHARED
from app.services.fund_rating_market_review import normalized_text
from app.services.fund_workflow_materials import workflow_root
from app.services.original_downloads import _identities, _receipt_path

SAMPLES = {
    "002112": ("AN202612141832680800", "AN202612141832682318", "2026-12-14"),
    "008888": ("AN202612151832714704", "AN202612151832717708", "2026-12-15"),
}
NEWS = workflow_root(None) / "news"


def check(ok, error):
    if not ok:
        raise ValueError("F01_NOTICE_" + error)


def source(code, row):
    article, published = row["article_id"], row["published_date"]
    check(article in SAMPLES[code][:2] and row["fund"] == code and published == SAMPLES[code][2], "CATALOG")
    params = announcement_params(article)
    version = announcement_body_version(row["title_hint"], published)
    ref = _load(NEWS / "body-receipts" / code / (article + ".json"))
    source_key, key = _identities(BODY_URL, "json", params, version)
    shared = _load(_receipt_path("original-downloads", key))
    known = _load(_receipt_path("original-download-sources", source_key))
    sha = shared["sha256"]
    check(re.fullmatch("[a-f0-9]{64}", sha) and ref["params"] == params and ref["url"] == BODY_URL
          and ref["original_version"] == version and ref["sha256"] == known["sha256"] == sha
          and shared["request_hash"] == known["request_hash"] == key and known["multiple_contents"] is False
          and shared["received_at"] == ref["received_at"], "REVISION")
    path = SHARED / "raw" / (sha + ".json")
    check(Path(ref["file"]) == path and shared["file"] == f"raw/{sha}.json"
          and path.resolve() == path and path.stat().st_size == shared["byte_count"], "FILE")
    obj = _json(path, sha)
    data = obj["data"]
    check(obj["success"] == 1 and data["art_code"] == article and data["notice_date"][:10] == published
          and announcement_body_version(data["notice_title"], published) == version, "BODY")
    return data, dict(article=article, published=published, version=version, request=key,
                      received_at=ref["received_at"], sha256=sha, multiple_contents=False)


def terms(code, notice, contract):
    """按正文中特定行、合同全名及 C 代码交叉核对，不能按合并公告的证券列表推定份额。"""
    named = [x["short_name"] for x in contract["security"] if x["stock"] == code]
    check(len(named) == 1 and named[0].endswith("C"), "WRONG_SHARE")
    body, rules = [normalized_text(BeautifulSoup(x["notice_content"], "html.parser").get_text())
                   for x in (notice, contract)]
    if code == "002112":
        product = "德邦鑫星价值灵活配置混合型证券投资基金"
        check(product in body and "德邦鑫星价值T031931" in body and "德邦鑫星价值T0.42%0.40%" in body
              and "基金合同、托管协议自2027年1月1日起生效" in body
              and "T类基金份额开通申购等业务的时间另行公告" in body, "DB_NOTICE")
        check("原有基金份额的申购赎回业务规则以及费率结构均保持不变,不适用本部分约定" in rules, "DB_SCOPE")
        effective, t_code, c_fee, t_fee = "2027-01-01", "031931", "0.5", "0.40"
    elif code == "008888":
        product = "华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金"
        check("华夏国证半导体芯片ETF联接T0331930.20%0.30%" in body
              and "修订内容将自上述涉及基金T类基金份额生效日起生效" in body
              and "另行公告上述涉及基金T类基金份额生效及开放申购、赎回等业务的具体安排" in body, "HX_NOTICE")
        check("投资者申购本基金其他基金份额类别的,按照本基金合同关于相应类别的约定办理" in rules
              and any(x["stock"] == "033193" and x["short_name"].endswith("联接T") for x in contract["security"]),
              "HX_SCOPE")
        effective, t_code, c_fee, t_fee = None, "033193", "0.30", "0.20"
    else:
        raise ValueError("F01_NOTICE_CODE")
    check(contract["notice_title"] == product + "基金合同" and product in rules
          and f"C类基金份额的销售服务费年费率为{c_fee}%" in rules, "CONTRACT")
    securities = {s["stock"] for s in notice["security"]}
    return dict(contract_c_name=named[0], notice_security_count=len(securities), c_in_notice_list=code in securities,
                t_code=t_code, effective=effective, t_open="另行公告", c_service_pct_in_revision=c_fee,
                t_service_pct=t_fee, t_terms_apply_to_c=False)


def corrections(rows, day):
    return sorted({r["article_id"] for r in rows if day <= r["published_date"] <= DAY
                   and re.search("更正|勘误|补充公告|延后|撤销|延期|取消|开放申购|生效公告", r["title_hint"])})


def inspect(code):
    announcement, contract, day = SAMPLES[code]
    run = LOCAL / f"daily-prediction-20261216-fund-{code}"
    discovery = _load(run / "worker-evidence" / code / "observations/discovery.json")
    sample = discovery["details"]["samples"]["notice_catalog_" + code]
    rows = sample["rows"]
    check(discovery["fund_code"] == code and all(row["fund"] == code for row in rows), "FUND")
    selected = {row["article_id"]: row for row in rows}
    check(len(selected) == len(rows) and {announcement, contract} <= set(selected), "MISSING_OR_DUPLICATE")
    notice, notice_ref = source(code, selected[announcement])
    rules, contract_ref = source(code, selected[contract])
    cutoff = datetime.fromisoformat(DAY + "T00:30:00+08:00")
    state = _load(NEWS / "funds" / (code + ".json"))
    check(state["fund_code"] == code and state["coverage"]["end"] == DAY
          and state["items"][contract]["source"]["sha256"] == contract_ref["sha256"], "STATE")
    local_rows = [dict(article_id=k, published_date=v["entry"]["published"], title_hint=v["entry"]["title"])
                  for k, v in state["items"].items()]
    return dict(terms=terms(code, notice, rules), notice=notice_ref, contract=contract_ref,
                catalog_sha256=sample["response_sha256"], catalog_size=len(rows), catalog_time=sample["observed_at"],
                registered_at=state["finished_at"], errors=state["errors"], state_digest=digest(state),
                bodies_received_by_cutoff=all(datetime.fromisoformat(r["received_at"]) <= cutoff
                                              for r in (notice_ref, contract_ref)),
                revision_or_followup_candidates=corrections(rows + local_rows, day))


def main():
    result = dict(day=DAY, production_accepted=0, funds={code: inspect(code) for code in SAMPLES},
                  scope="仅核原目录样本、当日登记标题及四份共用正文。两份修订合同各列C费率，T条款独立。"
                        "收到正文晚于截点，原错误保留。未见更正标题不排除其他版本或后续生效公告，"
                        "仍需核管理人原件、完整修订链及实际开放日。")
    path = BASE / "f01-notices.json"
    check(path == path.resolve(), "REPORT")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(canonical(result).encode())
    check(_json(path) == result, "CHANGED")
    print(canonical({code: data["terms"] for code, data in result["funds"].items()}))


if __name__ == "__main__":
    main()
