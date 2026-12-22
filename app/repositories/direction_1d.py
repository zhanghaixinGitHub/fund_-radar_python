"""1日公共证据仓储；不访问fund_core或用户身份。"""

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import text

from app.db.session import get_engine
from app.services.direction_1d_protocol import ZONE, canonical, digest


def clock() -> datetime:
    with get_engine().connect() as c:
        return c.execute(text("SELECT clock_timestamp()")).scalar_one()


def source(c):
    row = c.execute(text("SELECT * FROM source_registry WHERE source_code='TUSHARE_PRO_FUND'")).mappings().one_or_none()
    if not row or not row["enabled"] or "fund_nav" not in row["authorized_api_names"] or row["retention_days"] <= 0:
        raise ValueError("SOURCE_UNAVAILABLE")
    return row


def profiles(c, codes):
    return [
        dict(r)
        for r in c.execute(
            text("""
      SELECT s.*,p.benchmark,p.invest_type,p.source_fund_type,p.market,p.content_hash AS profile_hash,
             m.manager_name,m.fund_name AS master_name,p.found_date
      FROM fund_share_class s JOIN fund_master m USING(fund_master_id)
      LEFT JOIN fund_profile p ON p.fund_code=s.fund_code
        AND p.source_id=(SELECT source_id FROM source_registry WHERE source_code=s.source_code)
      WHERE s.fund_code=ANY(:codes) ORDER BY s.fund_code
    """),
            {"codes": list(codes)},
        ).mappings()
    ]


def navs(c, code, source_id, start, end):
    return [
        dict(r)
        for r in c.execute(
            text("""
      SELECT nav_date,unit_nav,ann_date,content_hash,updated_at FROM nav_daily
      WHERE fund_code=:code AND source_id=:source AND nav_date BETWEEN :start AND :end ORDER BY nav_date
    """),
            {"code": code, "source": source_id, "start": start, "end": end},
        ).mappings()
    ]


def observe(c, code, source_row, rows, now, *, existing_only=False, missing_versions=None):
    """旧库首次加入时只记现在读取；同值版本重用且不续期，后来修订追加。"""
    result = []
    for row in rows:
        if row["ann_date"] and row["ann_date"] > now.astimezone(ZONE).date():
            raise ValueError("SOURCE_FUTURE_ANNOUNCEMENT")
        payload = {
            "nav_date": str(row["nav_date"]),
            "unit_nav": str(row["unit_nav"]),
            "ann_date": str(row["ann_date"]) if row["ann_date"] else None,
            "upstream_hash": row["content_hash"],
            "source_id": str(source_row["source_id"]),
        }
        h = digest(payload)
        if not existing_only:
            c.execute(
                text("""
          INSERT INTO
          direction_1d_source_version(version_id,fund_code,source_id,kind,business_date,content_hash,payload,received_at,expires_at)
          VALUES(:id,:code,:source,'NAV',:day,:hash,CAST(:payload AS jsonb),:now,:expires)
          ON CONFLICT(fund_code,source_id,kind,business_date,content_hash) DO NOTHING
        """),
                {
                    "id": uuid4(),
                    "code": code,
                    "source": source_row["source_id"],
                    "day": row["nav_date"],
                    "hash": h,
                    "payload": canonical(payload),
                    "now": now,
                    "expires": now + timedelta(days=source_row["retention_days"]),
                },
            )
        version = (
            c.execute(
                text("""SELECT version_id,received_at,expires_at FROM direction_1d_source_version
          WHERE fund_code=:code AND source_id=:source AND kind='NAV' AND business_date=:day AND content_hash=:hash"""),
                {"code": code, "source": source_row["source_id"], "day": row["nav_date"], "hash": h},
            )
            .mappings()
            .one_or_none()
        )
        if (existing_only and missing_versions is not None
                and (version is None or version["received_at"] > now)):
            # 截点后新登记的行仍算当时未登记。不能返回给预测或倒填首次收取时间。
            missing_versions.append(payload["nav_date"])
            continue
        if version is None:
            raise ValueError("NAV_VERSION_MISSING")
        if existing_only and version["received_at"] > now:
            raise ValueError("NAV_VERSION_AFTER_CUTOFF")
        if version["expires_at"] <= now:
            raise ValueError("EVIDENCE_EXPIRED")
        result.append(
            {
                **payload,
                "version_id": str(version["version_id"]),
                "content_hash": h,
                "observed_at": version["received_at"].isoformat(),
                "expires_at": version["expires_at"].isoformat(),
            }
        )
    return result


def save_snapshot(c, kind, key, payload, now, expires):
    sid, h = uuid4(), digest(payload)
    c.execute(
        text("""INSERT INTO direction_1d_snapshot(snapshot_id,kind,task_key,as_of,payload,content_hash,expires_at)
      VALUES(:id,:kind,:key,:now,CAST(:payload AS jsonb),:hash,:expires)"""),
        {"id": sid, "kind": kind, "key": key, "now": now, "payload": canonical(payload), "hash": h, "expires": expires},
    )
    return str(sid), h


@contextmanager
def label_transaction(engine, body, *, repeatable=False):
    """同一原预测的首次核对与更正串行，其他预测可并行。"""
    params = {"key": canonical([body["task_key"], body["input_snapshot_id"]])}
    if not repeatable:
        with engine.begin() as c:
            c.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key,721130))"), params)
            yield c
        return
    # 可重复读的首条查询会冻结视图。先在同一连接等锁，再开事务读取前一笔提交。
    with engine.connect() as c:
        try:
            with c.begin():
                c.execute(text("SELECT pg_advisory_lock(hashtextextended(:key,721130))"), params)
            with c.execution_options(isolation_level="REPEATABLE READ").begin():
                yield c
        finally:
            if not c.invalidated:
                try:
                    with c.begin():
                        c.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key,721130))"), params)
                except Exception:
                    c.invalidate()  # 解锁失败时连接不得带锁回池。
                    raise


def cached_label(c, body, revision, now):
    """只复用原预测输入的同版答案；到期、损坏或串基金时不补写旧行。"""
    previous = (
        c.execute(
            text("""SELECT snapshot_id,payload,content_hash,expires_at FROM direction_1d_snapshot
              WHERE kind='LABEL' AND task_key=:key AND payload->>'revision_key'=:hash
                AND payload->>'input_snapshot_id'=:input_id ORDER BY as_of,snapshot_id LIMIT 1"""),
            {"key": body["task_key"], "hash": revision, "input_id": body["input_snapshot_id"]},
        )
        .mappings()
        .first()
    )
    if not previous:
        return None
    if previous["expires_at"] <= now:
        return {"status": "EVIDENCE_EXPIRED"}
    payload = previous["payload"]
    if not isinstance(payload, dict) or digest(payload) != previous["content_hash"]:
        raise ValueError("LABEL_HASH_MISMATCH")
    base, target = payload.get("base_source"), payload.get("target_source")
    if (
        previous["expires_at"] != datetime.fromisoformat(body["expires_at"])
        or payload.get("kind") != "FORWARD_ORIGINAL"
        or payload.get("status") != "AVAILABLE"
        or payload.get("revision_key") != revision
        or any(
            payload.get(k) != body[k] for k in ("task_key", "input_snapshot_id", "target_nav_date", "target_definition")
        )
        or not isinstance(base, dict)
        or not isinstance(target, dict)
        or base.get("nav_date") != body["base_nav_date"]
        or target.get("nav_date") != body["target_nav_date"]
    ):
        raise ValueError("LABEL_SCOPE_MISMATCH")
    # 旧版净值模型的键包含分红事件，新分析的键包含基金身份，两者不可互换。
    identity = {"base": base.get("content_hash"), "target": target.get("content_hash")}
    if "fund_code" in payload:
        if any(source.get("fund_code") != body["fund_code"] for source in (payload, base, target)):
            raise ValueError("LABEL_SCOPE_MISMATCH")
        identity["fund_code"] = body["fund_code"]
    else:
        identity["events"] = payload.get("events")
    if digest(identity) != revision:
        raise ValueError("LABEL_REVISION_MISMATCH")
    return {
        "snapshot_id": str(previous["snapshot_id"]),
        "content_hash": previous["content_hash"],
        "payload": payload,
        "payload_json": canonical(payload),
    }


def models(c):
    return [
        dict(r) for r in c.execute(text("SELECT * FROM direction_1d_model ORDER BY registered_at,model_id")).mappings()
    ]


def get_job(job_id):
    with get_engine().connect() as c:
        r = c.execute(text("SELECT * FROM direction_1d_job WHERE job_id=:id"), {"id": job_id}).mappings().first()
        return json.loads(canonical(dict(r))) if r else None
