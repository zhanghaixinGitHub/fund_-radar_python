"""沿用已有 Tushare 凭据和进程间限速。仅输出查询名单，不持久化令牌及其他证券。"""

from datetime import UTC, date, datetime

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.integrations.fund_pilot_markets import number
from app.integrations.tushare import TushareFundClient, TushareIntegrationError
from app.repositories.fund_sync import (
    TUSHARE_AUTHORIZED_API_NAMES,
    TUSHARE_SOURCE_CODE,
    TUSHARE_SOURCE_LICENSE_SCOPE,
    TUSHARE_SOURCE_RATE_LIMIT_PER_MINUTE,
)
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_quotes import permission

API = "https://api.tushare.pro"
FIELDS = {
    "daily": ("pct_chg", "amount", "vol"),
    "moneyflow": ("net_mf_amount", "buy_lg_amount", "sell_lg_amount", "buy_elg_amount", "sell_elg_amount"),
}


def select_rows(kind, items, securities, stamp):
    if len(items) >= 6000:
        raise ValueError("PROVIDER_TRUNCATED")
    found = {}
    for item in items:
        key = item["ts_code"]
        if key not in securities:
            continue
        if key in found or item["trade_date"] != stamp.replace("-", ""):
            raise ValueError("MARKET_SCOPE")
        values = {k: number(item[k]) for k in FIELDS[kind]}
        if kind == "daily":
            if min(values["amount"], values["vol"]) < 0:
                raise ValueError("MARKET_QUANTITY")
            values = {
                "amount_1000_cny": values["amount"],
                "volume_lots": values["vol"],
                "change_pct": values["pct_chg"],
            }
        else:
            values = {k + "_10k_cny": v for k, v in values.items()}
        found[key] = {"trade_date": stamp, "security": key, **values}
    return list(found.values())


def _request_rate(kind):
    """解析旧样本不授予新取数权限。每次发出请求前核对本机用途和当前登记。"""
    if kind not in FIELDS or kind not in TUSHARE_AUTHORIZED_API_NAMES:
        return None
    try:
        source = permission()
    except (SQLAlchemyError, LookupError, TypeError, ValueError):
        return None
    names = source.get("authorized_api_names")
    verified = source.get("authorization_verified_at")
    rate, retention = source.get("rate_limit_per_minute"), source.get("retention_days")
    if (
        source.get("source_code") == TUSHARE_SOURCE_CODE
        and source.get("enabled") is True
        and source.get("license_scope") == TUSHARE_SOURCE_LICENSE_SCOPE
        and isinstance(names, list)
        and kind in names
        and isinstance(verified, datetime)
        and verified.utcoffset() is not None
        and verified <= datetime.now(UTC)
        and type(retention) is int
        and retention > 0
        and type(rate) is int
        and rate > 0
    ):
        return min(rate, TUSHARE_SOURCE_RATE_LIMIT_PER_MINUTE)
    return None


def domestic_sample(kind, stamp, securities):
    params = {"trade_date": date.fromisoformat(stamp).strftime("%Y%m%d")}
    meta = {"url": API, "api": kind, "params": params, "rows": []}
    settings = get_settings()
    token = settings.tushare_token.get_secret_value()
    if not token or not token.strip() or settings.tushare_api_url.rstrip("/") != API:
        return {**meta, "status": "ACCESS_REQUIRED"}
    rate = _request_rate(kind)
    if rate is None:
        return {**meta, "status": "ACCESS_REQUIRED"}
    try:
        with TushareFundClient(
            token=token,
            api_url=API,
            connect_timeout_seconds=3,
            read_timeout_seconds=4,
            max_retries=0,
            catalog_max_rows_per_query=6000,
            request_rate_limit_per_minute=rate,
        ) as client:
            rows = client._query(kind, params=params, fields=",".join(("trade_date", "ts_code", *FIELDS[kind])))
        selected = select_rows(kind, rows, securities, stamp)
    except TushareIntegrationError as exc:
        return {**meta, "status": "NETWORK_FAILURE" if exc.retryable else "PROVIDER_REJECTED"}
    except (KeyError, TypeError, ValueError):
        return {**meta, "status": "FORMAT_CHANGED"}
    return {
        **meta,
        "status": "SAMPLE" if selected else "NO_MATCH_IN_SAMPLE",
        "rows": selected,
        "selection_sha256": digest(selected),
        "missing": sorted(set(securities) - {r["security"] for r in selected}),
    }
