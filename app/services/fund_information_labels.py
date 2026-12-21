"""新分析的单位净值核对：基准未公布时仍保持原比较日期，答案不进入训练。"""

from datetime import date, datetime

from app.db.session import get_engine
from app.repositories import direction_1d as repo
from app.services.direction_1d_protocol import ZONE, canonical, digest, label


def labels(body):
    now = repo.clock()
    target, base = date.fromisoformat(body["target_nav_date"]), date.fromisoformat(body["base_nav_date"])
    if target > now.astimezone(ZONE).date():
        return {"status": "PENDING_TARGET"}
    if now >= datetime.fromisoformat(body["expires_at"]):
        return {"status": "EVIDENCE_EXPIRED"}
    code = body["fund_code"]
    if len(code) != 6 or not code.isdigit():
        raise ValueError("LABEL_FUND_INVALID")
    with repo.label_transaction(get_engine(), body) as c:
        source = repo.source(c)
        if str(source["source_id"]) != body["input"]["source_id"]:
            raise ValueError("LABEL_SOURCE_CHANGED")
        rows = repo.navs(c, code, source["source_id"], base, target)
        by_day = {r["nav_date"]: r for r in rows}
        if base not in by_day or target not in by_day:
            return {"status": "PENDING_NAV"}
        a, b = repo.observe(c, code, source, [by_day[base], by_day[target]], now)
        # 基金身份进入答案摘要；旧版误取002112的答案保留，但不能被同日期缓存复用。
        a, b = {**a, "fund_code": code}, {**b, "fund_code": code}
        key_hash = digest({"fund_code": code, "base": a["content_hash"], "target": b["content_hash"]})
        previous = repo.cached_label(c, body, key_hash, now)
        if previous:
            return previous
        frozen = next((v for v in body["input"]["values"] if v["nav_date"] == str(base)), None)
        payload = {
            **label(a["unit_nav"], b["unit_nav"]),
            "fund_code": code,
            "task_key": body["task_key"],
            "input_snapshot_id": body["input_snapshot_id"],
            "target_nav_date": str(target),
            "target_definition": body["target_definition"],
            "kind": "FORWARD_ORIGINAL",
            "status": "AVAILABLE",
            "base_source": a,
            "target_source": b,
            "label_observed_at": now.isoformat(),
            "base_revised": bool(frozen and a["content_hash"] != frozen["content_hash"]),
            "base_initially_missing": frozen is None,
            "training_eligible": False,
            "revision_key": key_hash,
            "event_status": "UNKNOWN",
            "events": [],
        }
        sid, content_hash = repo.save_snapshot(
            c, "LABEL", body["task_key"], payload, now, datetime.fromisoformat(body["expires_at"])
        )
    return {"snapshot_id": sid, "content_hash": content_hash, "payload": payload, "payload_json": canonical(payload)}
