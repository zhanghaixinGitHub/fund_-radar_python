"""按实际缺项重试基准日净值；复用既有规范入库，不填前值、不重提全量作业。"""

import hashlib
import json
import re
from datetime import date
from pathlib import Path

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import get_nav_preview_engine
from app.integrations import tushare_access
from app.models.fund import FundShareClass
from app.services.fund_exposure_common import now
from app.services.fund_materials_store import versioned_save
from app.services.fund_prediction_nav_identity import current_nav_identity, nav_identity
from app.services.official_fund_nav import DBFUND_SOURCE_CODE, OFFICIAL_NAV_CODES, sync_official_nav
from app.services.tushare_fund_sync import TushareFundSyncService


def market_source_code(code: str) -> str:
    """同一份额的既有目录代码保留场内后缀。"""
    with get_nav_preview_engine().connect() as connection:
        registered = connection.scalar(
            select(FundShareClass.source_fund_code).where(FundShareClass.fund_code == code)
        )
    if registered is None:
        return code + ".OF"
    if not re.fullmatch(r"[0-9]{6}\.[A-Z]+", registered) or registered.split(".")[0] != code:
        raise ValueError("BASE_NAV_MARKET_SOURCE_MISMATCH")
    return registered


def _official_only(code, day, output, before):
    """仅用已授权的管理人来源补指定日，仍以正式净值库读回为准。"""
    result = dict(fund_code=code, base_nav_date=str(day), attempted_at=now().isoformat(),
                  status="PAID_API_DISABLED", nav_input_hash=before, receipts=[])
    if code in OFFICIAL_NAV_CODES:
        result.update(source=DBFUND_SOURCE_CODE, status="SOURCE_READ_FAILED")
        try:
            item = sync_official_nav(code, day, day)
            if not item or item["source"] != DBFUND_SOURCE_CODE or item["fund_code"] != code:
                raise ValueError("OFFICIAL_NAV_BINDING")
            after = current_nav_identity(code, day)
            result["receipts"].append(dict(source=item["source"], sha256=item["receipt_sha256"],
                                           rows=item["fetched_count"], day=str(day)))
            if item["fetched_count"] == 1 and item["latest_nav_date"] == day and after != before:
                result.update(status="AVAILABLE", nav_input_hash=after)
            elif item["fetched_count"] == 0:
                result["status"] = "WAITING_NAV"
        except Exception as error:
            result["failure"] = type(error).__name__
    versioned_save(output / "receipt.json", result)
    return result


def refresh_missing_nav(code, base_date, output, *, service_factory=TushareFundSyncService):
    day = date.fromisoformat(str(base_date))
    before = current_nav_identity(code, day)
    if before != nav_identity([], day):
        return {"status": "BASE_NAV_PRESENT", "nav_input_hash": before}
    output = Path(output)
    if not tushare_access.is_free("fund_nav"):
        return _official_only(code, day, output, before)
    receipts = []
    secret = get_settings().tushare_token.get_secret_value().encode()
    service = service_factory()

    def capture(response):
        response.read()
        request = json.loads(response.request.content)
        raw = response.content
        if len(raw) > 2_000_000 or (secret and secret in raw):
            raise ValueError("BASE_NAV_RESPONSE_NOT_SAFE_TO_ARCHIVE")
        key = hashlib.sha256(raw).hexdigest()
        path = output / "raw" / (key + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(raw)
        try:
            body = json.loads(raw)
            data = body.get("data") or {}
            items = data.get("items") if isinstance(data, dict) else None
            api_code, row_count = body.get("code"), len(items) if isinstance(items, list) else None
        except (ValueError, AttributeError):
            api_code, row_count = None, None
        receipts.append({"api": request["api_name"], "params": request.get("params", {}),
                         "http_status": response.status_code, "sha256": key,
                         "api_code": api_code, "rows": row_count,
                         "raw_path": str(path.resolve()), "received_at": now().isoformat()})

    result = {"fund_code": code, "base_nav_date": str(day), "attempted_at": now().isoformat()}
    try:
        symbol = market_source_code(code)
        result["source_symbol"] = symbol
        service._provider._client.event_hooks["response"].append(capture)
        outcome = service.sync_market_nav_history((symbol,), start_date=day, end_date=day)
        result["sync"] = outcome.to_payload()
    except Exception as error:
        result["failure"] = type(error).__name__
    finally:
        service.close()
    after = current_nav_identity(code, day)
    last = receipts[-1] if receipts else {}
    confirmed_empty = (last.get("http_status") == 200 and last.get("api_code") == 0 and last.get("rows") == 0)
    result.update(status="AVAILABLE" if after != nav_identity([], day)
                  else "WAITING_NAV" if confirmed_empty else "SOURCE_READ_FAILED",
                  nav_input_hash=after, receipts=receipts)
    versioned_save(output / "receipt.json", result)
    return result
