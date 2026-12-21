"""多周期证据仓储：绑定参数、短事务及数据库约束保证幂等和不可变。"""

import json
from datetime import datetime
from uuid import uuid4

from sqlalchemy import text

from app.db.session import get_engine
from app.services.prediction_contract import fingerprint


def encode(value):
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)


def rows(connection, sql, **params):
    return [dict(row) for row in connection.execute(text(sql), params).mappings()]


def one(connection, sql, **params):
    return next(iter(rows(connection, sql, **params)), None)


def snapshot(connection, fund_code, cutoff, payload):
    # 新快照恢复完整原有业务载荷；历史引用包继续由读取兼容层还原，不强制写资料库。
    from app.services.fund_prediction_snapshot_compat import check_reuse

    data = payload.get("data", payload)
    code = data.get("fund_code", data.get("fundCode"))
    as_of = data.get("as_of", data.get("knowledgeCutoff"))
    if code != fund_code or not as_of or datetime.fromisoformat(as_of) != cutoff:
        raise ValueError("PREDICTION_FEATURE_SCOPE_MISMATCH")
    content_hash = fingerprint(payload)
    inserted = connection.execute(
        text("""
        INSERT INTO prediction_feature_snapshot(snapshot_id,fund_code,knowledge_cutoff,content_hash,payload)
        VALUES(:id,:code,:cutoff,:hash,CAST(:payload AS jsonb)) ON CONFLICT(content_hash) DO NOTHING
        RETURNING snapshot_id
    """),
        {"id": uuid4(), "code": fund_code, "cutoff": cutoff, "hash": content_hash, "payload": encode(payload)},
    ).scalar()
    if inserted is not None:
        return inserted
    # 哈希冲突时核对原基金、信息截点和完整业务内容，不能仅凭索引返回旧编号。
    stored = one(
        connection,
        """SELECT snapshot_id,fund_code,knowledge_cutoff,content_hash,payload
           FROM prediction_feature_snapshot WHERE content_hash=:hash""",
        hash=content_hash,
    )
    if (
        not stored
        or stored["fund_code"] != fund_code
        or stored["knowledge_cutoff"] != cutoff
        or stored["content_hash"] != content_hash
    ):
        raise ValueError("PREDICTION_FEATURE_SCOPE_MISMATCH")
    try:
        check_reuse(stored["payload"], content_hash, payload)
    except (KeyError, TypeError, IndexError, AttributeError, FileNotFoundError) as exc:
        raise ValueError("PREDICTION_INPUT_SNAPSHOT_HASH_INVALID") from exc
    return stored["snapshot_id"]


def save_prediction(connection, payload, period_key):
    """保存超时可用 period_key 重新读取；冲突返回首份原文，不重算独立样本。"""
    inserted = connection.execute(
        text("""
      INSERT INTO fund_prediction_record(prediction_id,period_key,fund_code,horizon_id,mode,model_id,
        activation_revision,generated_at,content_hash,payload)
      VALUES(:id,:key,:fund,:horizon,:mode,:model,:revision,:generated,:hash,CAST(:payload AS jsonb))
      ON CONFLICT(period_key) DO NOTHING RETURNING prediction_id
    """),
        {
            "id": payload["predictionId"],
            "key": period_key,
            "fund": payload["fundCode"],
            "horizon": payload["horizonId"],
            "mode": payload["mode"],
            "model": payload["modelId"],
            "revision": payload["activationRevision"],
            "generated": payload["generatedAt"],
            "hash": fingerprint(payload),
            "payload": encode(payload),
        },
    ).scalar()
    stored = one(
        connection, "SELECT payload,content_hash FROM fund_prediction_record WHERE period_key=:key", key=period_key
    )
    if fingerprint(stored["payload"]) != stored["content_hash"]:
        raise ValueError("PREDICTION_EVIDENCE_HASH_MISMATCH")
    return stored["payload"], inserted is not None


def history(fund_code, *, limit=30, before=None, before_id=None, dates=None):
    # 指定可见日期一次读齐最新三个周期，不受按生成时刻翻页的边界影响。
    selection = "DISTINCT ON (p.payload->>'startDate',p.horizon_id)" if dates is not None else ""
    ordering = (
        "p.payload->>'startDate',p.horizon_id,generated_at DESC,prediction_id DESC"
        if dates is not None
        else "generated_at DESC,prediction_id"
    )
    with get_engine().connect() as connection:
        return rows(
            connection,
            f"""
          SELECT {selection} p.payload, (SELECT r.payload FROM prediction_target_resolution r
            WHERE r.prediction_id=p.prediction_id ORDER BY r.created_at DESC LIMIT 1) resolution,
            (SELECT jsonb_build_object('status',s.status,'details',s.payload,'lastAttemptAt',s.last_attempt_at)
             FROM prediction_check_state s WHERE s.prediction_id=p.prediction_id) "outcomeCheck",
            (SELECT jsonb_agg(o.payload ORDER BY o.checked_at)
            FROM prediction_outcome o WHERE o.prediction_id=p.prediction_id) outcomes
          FROM fund_prediction_record p WHERE fund_code=:code AND mode='LIVE' AND payload->>'role'='PRIMARY'
          AND (CAST(:dates AS text[]) IS NULL OR p.payload->>'startDate'=ANY(CAST(:dates AS text[])))
          AND (CAST(:before AS timestamptz) IS NULL OR generated_at<:before
            OR (generated_at=:before AND prediction_id>CAST(:before_id AS uuid)))
          ORDER BY {ordering} LIMIT :limit
        """,
            code=fund_code,
            before=before,
            before_id=before_id,
            dates=dates,
            limit=min(150 if dates is not None else 100, limit),
        )
