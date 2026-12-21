"""只供原批次调用的附加维护步骤。接收采集回执，不赋予任何预测使用权。"""

import re
from datetime import datetime
from pathlib import Path

from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_impact import require

VERSION = "FUND_MAINTENANCE_V1"
MAX_RECORD_BYTES = 24576


def _checks_path(directory, key):
    require(isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key), "MAINTENANCE_CHECKS_KEY")
    root = Path(directory).resolve()
    path = root / "rating-checks" / (key + ".json")
    require(path.resolve() == path, "MAINTENANCE_CHECKS_PATH")
    return path


def _summary(checks):
    return {key: {"digest": digest(row), **({"status": row["status"]}
                                           if isinstance(row, dict) and "status" in row else {})}
            for key, row in checks.items()}


def _pack_rating(record, options):
    # 只拆分已由本轮评分计划核过的明细。临时补查的回执、工作清单和所有缺项原样保留。
    rating = record["parts"]["rating"]
    known = options.get("available", {}).get("_rating_checks", {})
    checks = rating.get("checks", {})
    frozen = {k: v for k, v in checks.items() if k in known and known[k] == v}
    if not frozen:
        return None
    details = {"scope": record["scope"], "plan_hash": rating["plan_hash"], "checks": frozen}
    record["parts"]["rating"] = {
        **rating, "checks": {k: v for k, v in checks.items() if k not in frozen},
        "checks_ref": digest(details), "checks_summary": _summary(frozen),
    }
    return details


def _check_details(directory, record):
    rating = record["parts"]["rating"]
    key = rating["checks_ref"]
    details = read(_checks_path(directory, key))
    require(digest(details) == key and details["scope"] == record["scope"]
            and details["plan_hash"] == rating["plan_hash"] and details["checks"]
            and not set(details["checks"]).intersection(rating["checks"])
            and _summary(details["checks"]) == rating["checks_summary"], "MAINTENANCE_CHECKS_CHANGED")


def maintain(service, market):
    from app.services import fund_stage4_rating, fund_stage4_treasury

    scope = service.scope
    code = scope.fund_code
    options = service._options[code]
    guard = service.guard
    guard()
    before = service.readers.positions(scope)
    require(
        before["positive"] and scope.keys() == service.opened_scope and market["scope"] == [code], "MAINTENANCE_SCOPE"
    )
    parts = {}
    if code == "017437":
        # 原事务内仅收取本来源。失败回滚，不能提交孤立的事实或用途回执。
        with service.conn.begin() as tx:
            treasury = fund_stage4_treasury.maintain(service.adapters, scope, budget=guard, clock=service.clock)
            guard()
            require(
                treasury.get("fund_code") == code and treasury.get("status") in {"CAPTURED", "PENDING"},
                "MAINTENANCE_US",
            )
            if treasury["status"] != "CAPTURED":
                tx.rollback()
            parts["treasury"] = treasury
    parts["rating"] = fund_stage4_rating.maintain(
        scope, options=options, directory=service.directory, budget=guard, clock=service.clock
    )
    guard()
    after = service.readers.positions(scope)
    require(after["positive"] and before["business_version"] == after["business_version"], "MAINTENANCE_POSITION")
    record = dict(
        version=VERSION,
        scope=digest(scope.keys()),
        position=before["business_version"],
        observed_at=service.clock().astimezone(ZONE).isoformat(),
        market=digest(market),
        approved=False,
        parts=parts,
    )
    # 原文、所有缺日、密钥和完整输入都不进入运行状态。
    if len(canonical({**record, "receipt": digest(record)}).encode()) > MAX_RECORD_BYTES:
        details = _pack_rating(record, options)
        require(details and len(canonical({**record, "receipt": digest(record)}).encode()) <= MAX_RECORD_BYTES,
                "MAINTENANCE_SIZE")
        guard()
        path = _checks_path(service.directory, record["parts"]["rating"]["checks_ref"])
        if not path.is_file():
            save(path, details, share_materials=False)
        _check_details(service.directory, record)
    return {**record, "receipt": digest(record)}


def checked(scope, market, *, directory=None):
    record = market["maintenance"]
    code = scope.fund_code
    parts = record["parts"]
    rating = parts["rating"]
    require(
        isinstance(rating, dict)
        and rating.get("fund_code") == code
        and rating.get("rating_published") is False
        and rating.get("frozen_changed") is False
        and rating.get("status") in {"INPUTS_PRESENT", "REVIEW_REQUIRED"}
        and rating.get("plan_hash"),
        "MAINTENANCE_RATING",
    )
    if code == "017437":
        treasury = parts["treasury"]
        require(treasury["fund_code"] == code and treasury["status"] in {"CAPTURED", "PENDING"}, "MAINTENANCE_US")
    require(
        record["version"] == VERSION
        and record["scope"] == digest(scope.keys())
        and record["approved"] is False
        and record["receipt"] == digest({k: v for k, v in record.items() if k != "receipt"})
        and record["market"] == digest({k: v for k, v in market.items() if k != "maintenance"})
        and set(parts) == ({"rating", "treasury"} if code == "017437" else {"rating"})
        and market["scope"] == [code]
        and market["information_cutoff"] == scope.cutoff
        and datetime.fromisoformat(record["observed_at"]) >= datetime.fromisoformat(scope.cutoff),
        "MAINTENANCE_RECEIPT",
    )
    if directory is not None and "checks_ref" in rating:
        _check_details(directory, record)
    return {"receipt": record["receipt"], "fields": sorted(parts), "approved": False}
