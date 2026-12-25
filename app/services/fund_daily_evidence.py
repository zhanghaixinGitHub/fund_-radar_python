"""每日三只基金共用的公开时点、原件与引用链检查。只读引用到的材料，不重新联网。"""

import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import ParseError

from app.core.workspace_paths import PYTHON_ROOT, SOURCE_ROOT, runtime_material_path
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.material_file_access import original_bytes
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, scheduled_information_cutoff

_PILOT = {"002112", "008888", "017437"}
_SHA = re.compile(r"[0-9a-f]{64}")
_RATES_DOMAINS = ("chinamoney.com.cn", "chinamoney.org.cn", "safe.gov.cn", "pbc.gov.cn")


def _official_fx(host):
    return any(host == domain or host.endswith("." + domain) for domain in _RATES_DOMAINS)


def strict_daily_evidence(code, cutoff, *, window=None):
    """按本轮所属日切换，不改变已经冻结的旧批次或其他基金的验收口径。"""
    if code not in _PILOT:
        return False
    if window and window.get("window_open_at"):
        cutoff = scheduled_information_cutoff(window, code)
    return cutoff.tzinfo is not None and cutoff.astimezone(ZONE).date() >= FUND_SCHEDULE_START


def reject_directory_evidence(source):
    """同时检查原件、嵌套来源及其路径，换名称、换批次或复制目录都不能升级成原件。"""
    if isinstance(source, list):
        for item in source:
            reject_directory_evidence(item)
    elif isinstance(source, dict):
        if (source.get("evidence_eligible") is False
                or source.get("kind") in {"DIRECTORY", "DISCOVERY"}
                or {"observed_at", "rows", "response_sha256", "url"} <= source.keys()):
            raise ValueError("COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE")
        for field, item in source.items():
            if isinstance(item, (dict, list)):
                reject_directory_evidence(item)
            elif field in {"evidence_ref", "raw_path", "file", "path", "url", "source_path", "quote_source"}:
                parts = unquote(str(item)).replace("\\", "/").casefold().split("?", 1)[0].split("/")
                if "daily-directory-samples" in parts or "discovery.json" in parts:
                    raise ValueError("COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE")


def _check_original(raw):
    if not raw or re.search(rb'"evidence_eligible"\s*:\s*false\b', raw):
        raise ValueError("COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE")
    # 目录缓存与 discovery 的格式不同。复制后改名也不算原件。
    if b'"observed_at"' in raw and b'"response_sha256"' in raw and b'"rows"' in raw:
        try:
            sample = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return
        reject_directory_evidence(sample)


def _original_path(source):
    metadata = source.get("raw_source") or {}
    name = source.get("raw_path") or metadata.get("file")
    expected = source.get("raw_sha256") or metadata.get("sha256")
    if not name or not isinstance(expected, str) or not _SHA.fullmatch(expected):
        raise ValueError("DAILY_ORIGINAL_IDENTITY_REQUIRED")
    path = Path(name)
    if not path.is_absolute():
        if path.parts and path.parts[0] in {".local-runs", "data"}:
            path = PYTHON_ROOT / path
        else:
            path = PYTHON_ROOT / ".local-runs/fund-exposure-002112" / path
    path = runtime_material_path(path)
    roots = (PYTHON_ROOT / ".local-runs", PYTHON_ROOT / "data/fund-materials",
             PYTHON_ROOT / "data/fund-insights", SOURCE_ROOT)
    if not any(path.is_relative_to(root) for root in roots) or path.resolve() != path:
        raise ValueError("DAILY_ORIGINAL_LOCATION_INVALID")
    return path, expected


def _raw_bytes(path, expected):
    raw = original_bytes(path)
    _check_original(raw)
    if sha256(raw).hexdigest() != expected:
        raise ValueError("DAILY_ORIGINAL_DIGEST_MISMATCH")
    return raw


def _public_source(source, code, cutoff):
    reject_directory_evidence(source)
    uri = urlsplit(source.get("url") or "")
    if uri.scheme not in {"https", "http"} or not uri.hostname or uri.username or uri.password:
        raise ValueError("DAILY_ORIGINAL_URL_REQUIRED")
    overseas = (code == "017437" and not _official_fx(uri.hostname)) or uri.hostname.endswith(".gov")
    if not public_by_cutoff(source, cutoff, overseas=overseas):
        raise ValueError("V2_SOURCE_NOT_VISIBLE_AT_INFORMATION_CUTOFF")
    return uri.hostname


def _quote_time(source, cutoff):
    """交易日期只用于定位日线。精确公开时间优先，其次取同版原件最迟已收到的时刻。"""
    stamp = datetime.fromisoformat(source.get("published_at") or source.get("available_at") or "")
    if stamp.tzinfo is None or stamp > cutoff or not public_by_cutoff(source, cutoff):
        raise ValueError("DAILY_QUOTE_NOT_VISIBLE_AT_CUTOFF")
    return stamp


def _tushare_matches(original, body, cutoff, stamp):
    """支持单行和多日表。多出来的日期别名必须指向同一天。"""
    fields = original["data"]["fields"]
    if (original["code"] != 0 or original["data"].get("has_more")
            or len(fields) != len(set(fields))):
        return False
    values = [dict(zip(fields, row, strict=True)) for row in original["data"]["items"]]
    rows = body if isinstance(body, list) else [body]
    seen = set()
    for row in rows:
        symbol, day = row["ts_code"], row["trade_date"]
        if (symbol, day) in seen:
            return False
        seen.add((symbol, day))
        value = Decimal(str(row["close"]))
        if not value.is_finite() or value <= 0:
            return False
        if symbol.endswith((".SH", ".SZ", ".BJ", ".CSI")):
            close = datetime.combine(date.fromisoformat(day), datetime.min.time(), ZONE).replace(hour=15)
            if stamp < close:
                return False
        candidates = [v for v in values if v["ts_code"] == symbol and v["trade_date"] == day]
        if (not row.get("close") or len(candidates) != 1 or date.fromisoformat(day) >= cutoff.astimezone(ZONE).date()
                or any(candidates[0].get(k) != v for k, v in row.items() if k != "date")
                or ("date" in row and row["date"].replace("-", "") != day)):
            return False
    return bool(rows)


def _public_quote_row(doc, raw, cutoff, code):
    """按实际首收重放官网日线，不接受改址、截点后下载、借用其他持仓或只核收盘价。"""
    from app.integrations import fund_008888_public_quotes as public
    from app.services import fund_008888_free_close as close

    body = json.loads(doc["body"])
    symbol, day = body["ts_code"], date.fromisoformat(body["trade_date"])
    if (code != "008888" or symbol not in public.SOURCES or doc.get("codes", [code]) != [code]
            or day >= cutoff.astimezone(ZONE).date() or doc["kind"] != "MARKET_DATA"
            or doc["body_scope"] != "VERIFIED_SOURCE_TRANSFORM" or doc["body_hash"] != digest(doc["body"])):
        raise ValueError("DAILY_PUBLIC_QUOTE_SCOPE")
    query = close.request(symbol, day.isoformat())
    path, checksum = _original_path(doc)
    if (doc["url"] != query["url"] or path != close.raw_path(checksum)
            or checksum != doc["source_hash"] or checksum != sha256(raw).hexdigest()
            or doc["id"] != f"reference-quote:{symbol}:{checksum}" or not _SHA.fullmatch(doc["receipt"])):
        raise ValueError("DAILY_PUBLIC_QUOTE_SOURCE")
    item, original = close.original(doc["receipt"])
    if (digest(item) != doc["receipt"] or item["sha256"] != checksum or original != raw
            or any(item.get(k) != v for k, v in query.items())
            or not all(_SHA.fullmatch(item[k]) for k in ("grant", "owner_hash"))):
        raise ValueError("DAILY_PUBLIC_QUOTE_RECEIPT")
    received = datetime.fromisoformat(item["received_at"])
    # 仅有交易日，不能把收盘或零点当精确发布时间。按收到完整原件的时刻核最迟已公开。
    if (not datetime.combine(day, datetime.min.time(), ZONE).replace(hour=15) <= received <= cutoff
            or _quote_time(doc, cutoff) != received
            or any(datetime.fromisoformat(doc[k]) != received for k in ("received_at", "available_at"))):
        raise ValueError("DAILY_PUBLIC_QUOTE_TIME")
    values = public.parse(query, raw)
    if canonical(values) != doc["body"]:
        raise ValueError("DAILY_PUBLIC_QUOTE_BODY")
    return values


def _price_matches(doc, raw, cutoff, host, code):
    """对已接入的报价接口重放实际响应。不同日期、代码、币种或数值都不能借同一份摘要过关。"""
    from app.integrations.fund_pilot_markets import index_quotes, prices, rates, real_yield

    try:
        body = json.loads(doc["body"])
        if host == "api.tushare.pro" and (isinstance(body, list) or "ts_code" in body):
            return _tushare_matches(json.loads(raw), body, cutoff, _quote_time(doc, cutoff))
        if not isinstance(body, dict):
            return False
        if host in {"www.csindex.com.cn", "hq.cnindex.com.cn", "www.szse.cn"} and (
                str(doc.get("id", "")).startswith("reference-quote:") or "pre_close" in body
                or ("ts_code" in body and "receipt" in doc)):
            return host == urlsplit(doc["url"]).hostname and bool(_public_quote_row(doc, raw, cutoff, code))
        if "USD_CNY" in body or doc["kind"] == "FX_REFERENCE_DATA":
            if (not _official_fx(host) or not body.get("USD_CNY")
                    or date.fromisoformat(body["date"]) >= cutoff.astimezone(ZONE).date()):
                return False
            original = json.loads(raw)
            if original == body:
                return True
            matches = [r["usd_cny"] for r in rates(raw, cutoff) if r["trade_date"] == body["date"]]
            return len(matches) == 1 and Decimal(str(matches[0])) == Decimal(str(body["USD_CNY"]))
        if host == "home.treasury.gov" and "real_10y_pct" in body:
            matches = [r for r in real_yield(raw, cutoff) if r["trade_date"] == body["trade_date"]]
            return (len(matches) == 1 and matches[0]["updated_at"] == body["updated_at"]
                    and Decimal(str(matches[0]["real_10y_pct"])) == Decimal(str(body["real_10y_pct"])))
        if "close" in body:
            day = date.fromisoformat(body["trade_date"])
            stamp = _quote_time(doc, cutoff)
            if code == "017437" and (body.get("currency") == "USD" or body.get("symbol", "").lower().startswith("us")):
                # 间接经由事实引用的美股也要证明在常规盘收盘后已公开。
                from app.services.fund_daily_market_clock import us_close

                close = us_close(day)
                if (not close or not close <= stamp <= cutoff or body.get("currency") != "USD"
                        or ("closed_at" in body and datetime.fromisoformat(body["closed_at"]) != close)
                        or body.get("session", "REGULAR_CLOSE") != "REGULAR_CLOSE"):
                    return False
            elif day >= cutoff.astimezone(ZONE).date():
                return False
        original = json.loads(raw)
        if original == body:
            return bool(body)
        if "close" not in body:
            return False
        if host == "web.ifzq.gtimg.cn":
            rows = prices(raw, body["symbol"], cutoff)
        elif host == "hq.cnindex.com.cn" and (body.get("symbol") == "980017" or body.get("ts_code") == "980017.SZ"):
            rows = index_quotes(raw, cutoff)
        else:
            return False
        quotes = [q for q in rows if q["trade_date"] == body["trade_date"]]
        return (len(quotes) == 1 and Decimal(str(quotes[0]["close"])) == Decimal(str(body["close"]))
                and quotes[0].get("currency", "CNY") == body.get("currency", "CNY"))
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, InvalidOperation, OverflowError,
            ParseError, FileNotFoundError):
        return False


def validate_reading_evidence(data, reading, cutoff):
    """审阅中的事实、引文、反证、情景和各专项检查都应能从已读范围追到独立原件。"""
    code = data["fund_code"]
    documents = {doc["id"]: doc for doc in data["documents"]}
    if len(documents) != len(data["documents"]):
        raise ValueError("DAILY_DUPLICATE_SOURCE_ID")
    used = set()
    for row in reading:
        kind, ref = (row["kind"], row["ref"]) if isinstance(row, dict) else (row.kind, row.ref)
        if kind == "DOCUMENT":
            used.add(ref)
            continue
        fact = data.get("facts", {}).get(ref) if kind == "FACT" else None
        if not fact or not isinstance(fact.get("source_refs"), list) or not fact["source_refs"]:
            raise ValueError("DAILY_FACT_SOURCE_REQUIRED")
        reject_directory_evidence(fact)
        used.update(fact["source_refs"])
    if not used or not used <= documents.keys():
        raise ValueError("DAILY_SOURCE_UNRESOLVED")
    # 仅在本次审阅内复用同一请求的原始字节，避免多天行情重复读盘。
    load = lru_cache(maxsize=8)(_raw_bytes)
    for ref in sorted(used):
        doc = documents[ref]
        if code == "017437" and ("INTRADAY" in str(doc.get("kind", "")).upper()
                                or doc.get("session") == "REGULAR_INTRADAY"
                                or doc.get("official_intraday_observation") is True):
            raise ValueError("DAILY_US_INTRADAY_AUXILIARY_ONLY")
        host = _public_source(doc, code, cutoff)
        if (not doc.get("kind") or not doc.get("body") or digest(doc["body"]) != doc.get("body_hash")
                or not _SHA.fullmatch(str(doc.get("source_hash")))):
            raise ValueError("DAILY_SOURCE_IDENTITY_INVALID")
        quote = doc["kind"] in {"MARKET_DATA", "FX_REFERENCE_DATA"}
        # 旧的完整冻结公告允许通过原文、来源地址与同版摘要复核。提取片段或动态报价必须核原始字节。
        full = (doc.get("body_scope") == "FULL_TEXT" and not doc.get("body_truncated")
                and doc["source_hash"] == doc["body_hash"])
        if not quote and full and not doc.get("raw_path") and not doc.get("raw_sha256"):
            _check_original(doc["body"].encode("utf-8"))
            continue
        raw = load(*_original_path(doc))
        if quote and not _price_matches(doc, raw, cutoff, host, code):
            raise ValueError("DAILY_MARKET_ORIGINAL_MISMATCH")


def validate_supplement_sources(row, code, cutoff, proof, original):
    """补件必须能读回来源。单一真实响应可直接作凭证，多来源汇总需逐条给出原件。"""
    reject_directory_evidence(row)
    _check_original(original)
    if cutoff is None:
        # 不把收盘后复核、持仓账本等内部凭证混进预测。已知的预测条目不能删除截点后绕过。
        field = row.get("field", "")
        if (field in {"MATERIALS", "NOTICES", "VALUATION_CALENDAR", "prediction_exposure"}
                or (code == "008888" and field == "TARGET:159995")
                or (code == "017437" and field in {"FX", "CLOSE:NDX.US", "CLOSE:QQQ.US",
                                                   "prediction_overseas_alignment"})):
            raise ValueError("COMMANDER_WORKER_SOURCE_CUTOFF")
        return
    sources = row.get("public_sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("COMMANDER_WORKER_SOURCE_CUTOFF")
    for source in sources:
        host = _public_source(source, code, cutoff)
        if row.get("field", "").startswith("CLOSE:"):
            try:
                _quote_time(source, cutoff)
            except (TypeError, ValueError):
                raise ValueError("DAILY_QUOTE_NOT_VISIBLE_AT_CUTOFF") from None
        raw = original
        if len(sources) > 1 or source.get("raw_path") or source.get("raw_source") or source.get("raw_sha256"):
            path, expected = _original_path(source)
            if path != proof or expected != row["evidence_sha256"]:
                raw = _raw_bytes(path, expected)
        doc = source
        if len(sources) == 1 and not source.get("body") and isinstance(row.get("observations"), dict):
            value = row["observations"]
            if row.get("field") == "FX" and {"date", "USD_CNY"} <= value.keys():
                doc = {**source, "kind": "FX_REFERENCE_DATA", "body": json.dumps(value)}
            elif (row.get("field", "").startswith("CLOSE:") and {"trade_date", "close"} <= value.keys()
                  and ("symbol" in value or "ts_code" in value)):
                doc = {**source, "kind": "MARKET_DATA", "body": json.dumps(value)}
        if (doc.get("kind") in {"MARKET_DATA", "FX_REFERENCE_DATA"} and doc.get("body")
                and not _price_matches(doc, raw, cutoff, host, code)):
            raise ValueError("DAILY_MARKET_ORIGINAL_MISMATCH")
