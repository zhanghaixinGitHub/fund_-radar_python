"""不续费时的 Tushare 出口。已有来源许可仍须单独核验，只拦新增请求。"""

import json
import math
import os
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.integrations.source_request_budget import ROOT, _locked

# https://tushare.pro/document/1?doc_id=290 和 /document/2?doc_id=27
PER_MINUTE = 50
PER_DAY = 8000
_SHANGHAI = timezone(timedelta(hours=8))
_DAILY_KEYS = frozenset({"ts_code", "trade_date", "start_date", "end_date", "limit", "offset"})


class TushareAccessDenied(RuntimeError):
    """本地策略拒绝。不能当作供应商失败重试，也不含请求正文。"""


_FREE_APIS = frozenset({"daily"})


def is_free(api_name: str) -> bool:
    return api_name in _FREE_APIS


def require_free(api_name: str, params: Mapping) -> None:
    if api_name not in _FREE_APIS or not isinstance(params, Mapping) or not _DAILY_KEYS.issuperset(params):
        raise TushareAccessDenied("PAID_API_DISABLED")


def reserve_free(api_name: str, params: Mapping, rate: int = PER_MINUTE) -> None:
    """发送前逐次扣额，包含失败和重试。跨进程共用，无令牌、证券代码或个人信息。"""
    require_free(api_name, params)
    if not isinstance(rate, int) or rate < 1:
        raise TushareAccessDenied("RATE_LIMITED")
    try:
        _reserve(ROOT, min(rate, PER_MINUTE))
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        # 状态损坏不能清零重算。
        raise TushareAccessDenied("QUOTA_STATE_INVALID") from exc


def _reserve(root: Path, rate: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    state = root / "tushare-free.json"
    deadline = time.monotonic() + 60
    while True:
        with _locked(root / "tushare-free.lock"):
            now = time.time()
            day = datetime.fromtimestamp(now, _SHANGHAI).date().isoformat()
            count, wait = 0, 0.0
            if state.exists():
                prev = json.loads(state.read_text(encoding="utf-8"))
                if (prev["day"] > day or not math.isfinite(prev["next"])
                        or not isinstance(prev["count"], int) or prev["count"] < 0):
                    raise ValueError("QUOTA_STATE_INVALID")
                count = prev["count"] if prev["day"] == day else 0
                wait = prev["next"] - now
            if count >= PER_DAY:
                raise TushareAccessDenied("FREE_DAILY_LIMIT")
            if wait <= 0:
                tmp = state.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"day": day, "count": count + 1, "next": now + 60 / rate}),
                               encoding="utf-8")
                os.replace(tmp, state)
                return
            if time.monotonic() + wait > deadline:
                raise TushareAccessDenied("RATE_LIMITED")
        # 唤醒后重读再扣，避免并发或休眠跨日时同时发包。
        time.sleep(wait)
