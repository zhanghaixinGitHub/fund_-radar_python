"""任意基金的综合资料适配；只消费已留原文的本机资料包，不套用其他基金资料。"""

import re
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.core.config import get_settings
from app.db.session import get_engine
from app.repositories import direction_1d as repo
from app.services.comprehensive_prediction_policy import policy
from app.services.direction_1d_protocol import ZONE, digest, input_days, window
from app.services.fund_exposure_common import read
from app.services.fund_information_contracts import time_context
from app.services.material_content import content_digest, source_bytes, source_exists


def verified_undated_reference(document: dict) -> bool:
    """静态单位/接口说明可无出版日期；必须有真实响应、摘要和实际取得时刻。"""
    if (
        document.get("kind") not in {"PROVIDER_UNIT_EXCERPT", "PROVIDER_API_REFERENCE"}
        or document.get("published_date") is not None
        or document.get("publication_date_status") != "NOT_STATED"
        or document.get("http_status", document.get("receipt_http")) != 200
        or urlparse(document.get("url", "")).scheme != "https"
    ):
        return False
    try:
        raw = source_bytes(Path(document["raw_path"]))
        return len(raw) <= 8_000_000 and content_digest(raw) == document["raw_sha256"]
    except (KeyError, OSError, TypeError, ValueError):
        return False


def checked_documents(now: datetime, code: str, material: dict) -> list[dict]:
    """独立核验原文身份、摘要和可用时间，不判断日历、净值或预测是否就绪。

    资料交接与完整冻结共用同一来源检查，避免境外行情尚未闭市时，已经取得的
    公告仍被误报缺失。返回副本，不向原件补写字段；通过本检查不代表可以预测。
    """
    now = now.astimezone(ZONE)
    if material.get("fund_code") != code:
        raise ValueError("COMPREHENSIVE_FUND_MISMATCH")
    documents = deepcopy(material["documents"])
    by_id = {d["id"]: d for d in documents}
    if len(by_id) != len(documents):
        raise ValueError("COMPREHENSIVE_DUPLICATE_SOURCE")
    price_responses = {}
    for document in documents:
        from app.services.fund_notice_observed_proof import validate as observed_public_notice

        uri = urlparse(document["url"])
        available = datetime.fromisoformat(document["available_at"])
        published_at = datetime.fromisoformat(document["published_at"]) if document.get("published_at") else None
        published = document.get("published_date")
        undated = published is None and verified_undated_reference(document)
        intraday = document.get("official_intraday_observation") is True
        if (
            uri.scheme not in {"https", "http"}
            or not uri.hostname
            or uri.username
            or uri.password
            or available.tzinfo is None
            or available > now
            or (published is None and not undated)
            or (
                published is not None
                and (not isinstance(published, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", published))
            )
            or (isinstance(published, str) and published > str(now.date()))
            or (isinstance(published, str) and available.astimezone(ZONE).date().isoformat() < published)
            or (intraday and not verified_official_intraday_observation(document, code, now))
            or (
                published_at is not None
                and (published_at.tzinfo is None or published_at > available or published_at > now)
            )
            or (
                published_at is None
                and published == str(now.date())
                and not intraday
                and not observed_public_notice(document, code, now)
                and not verified_post_close_observation(document, code, now, price_responses)
                and not verified_gold_close_observation(document, code, now)
                and not verified_gold_overnight_observation(document, code, now)
            )
            or digest(document["body"]) != document["body_hash"]
        ):
            raise ValueError("COMPREHENSIVE_SOURCE_INVALID")
        # 同日资料只有日期且没有真实首次公开响应时仍拒绝；取得回执只证明
        # 截止前可见，不被写成准确发布时间，也不默认按零点处理。
        document.setdefault("date", published)
        document.setdefault("source_hash", document["body_hash"])
        document.setdefault("body_truncated", document.get("body_scope") != "FULL_TEXT")
    return documents


def verified_post_close_observation(document, code, as_of, price_responses):
    """缺精确发布时间的日线，用收盘后真实响应核对当日行情及可用时间。"""
    import json
    from datetime import time

    proof = document.get("post_close_observation") or {}
    if (document.get("kind") != "MARKET_DATA" or document.get("codes") != [code]
            or document.get("url") != "https://api.tushare.pro"
            or proof.get("api") not in {"daily", "fund_daily", "index_daily"}
            or proof.get("received_at") != document.get("available_at")):
        return False
    try:
        from app.services.fund_prediction_market_recovery import FIELDS, quote_row

        day = date.fromisoformat(document["published_date"])
        close = datetime.combine(day, time(15), ZONE)
        received = datetime.fromisoformat(proof["received_at"])
        if received.tzinfo is None or not close <= received <= as_of:
            return False
        key = (document["raw_path"], document["raw_sha256"])
        if key not in price_responses:
            raw = source_bytes(Path(document["raw_path"]))
            if len(raw) > 8_000_000 or content_digest(raw) != document["raw_sha256"]:
                return False
            price_responses[key] = json.loads(raw)
        response = price_responses[key]
        data = response["data"]
        if data["fields"] != FIELDS:
            return False
        symbol, trade_day = proof["symbol"], day.strftime("%Y%m%d")
        matches = [row for row in data["items"] if row[:2] == [symbol, trade_day]]
        selected = {"code": response["code"], "data": {"fields": FIELDS, "items": matches}}
        row = quote_row(selected, symbol, str(day), proof["api"])
        return row == json.loads(document["body"])
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
        return False


def verified_gold_close_observation(document, code, as_of):
    """上金所同日每日行情只接受有正式收盘行的原始响应。"""
    from datetime import time

    proof = document.get("gold_observation") or {}
    uri = urlparse(document.get("url", ""))
    day = document.get("published_date")
    if (document.get("kind") != "MARKET_DATA" or document.get("codes") != [code]
            or uri.scheme != "https" or uri.hostname not in {"www.sge.com.cn", "sge.com.cn"}
            or uri.path != "/sjzx/quotation_daily_new" or proof.get("contract") != "Au99.99"
            or proof.get("valuation_date") != day):
        return False
    try:
        from app.services.fund_prediction_gold_recovery import gold_rows

        received = datetime.fromisoformat(document["available_at"])
        session_close = datetime.combine(date.fromisoformat(day), time(15, 30), ZONE)
        if received.tzinfo is None or not session_close <= received <= as_of:
            return False
        raw = source_bytes(Path(document["raw_path"]))
        if len(raw) > 3_000_000 or content_digest(raw) != document["raw_sha256"]:
            return False
        row, body = gold_rows(raw, day)
        return row == proof.get("source_row") and body == document.get("body")
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
        return False


def verified_gold_overnight_observation(document, code, as_of):
    """夜盘结束后的官方可见报价只作延时观察，保留取得时间及原始页面。"""
    from app.services.fund_prediction_gold_recovery import overnight_observation

    uri = urlparse(document.get("url", ""))
    proof = document.get("gold_overnight_observation")
    if (document.get("kind") != "MARKET_DATA" or document.get("codes") != [code]
            or uri.scheme != "https" or uri.hostname not in {"www.sge.com.cn", "sge.com.cn"}
            or uri.path != "/sjzx/yshqbg" or uri.query or not isinstance(proof, dict)):
        return False
    try:
        day = date.fromisoformat(document["published_date"])
        received = datetime.fromisoformat(document["available_at"])
        reported = datetime.fromisoformat(proof["server_response_at"])
        if received.tzinfo is None or reported.tzinfo is None:
            return False
        start, end = (datetime.combine(day, stamp, ZONE) for stamp in (time(2, 30), time(9)))
        if not start <= reported <= received < end or received > as_of:
            return False
        raw = source_bytes(Path(document["raw_path"]))
        if len(raw) > 3_000_000 or content_digest(raw) != document["raw_sha256"]:
            return False
        return overnight_observation(raw, day.isoformat()) == document["body"]
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
        return False


def official_intraday_quote(raw, url):
    """从国证指数或深交所的实时原始响应取行情，保留盘中状态和市场时刻。"""
    import json

    uri = urlparse(url)
    if uri.scheme != "https":
        raise ValueError("INTRADAY_SOURCE_UNSUPPORTED")
    response = json.loads(raw)
    payload = response["data"]
    params = parse_qs(uri.query)
    if (uri.hostname, uri.path) == ("hq.cnindex.com.cn", "/market/market/getIndexLatestRealTimeData"):
        symbol = params["indexCode"][0]
        if payload["indexCode"] != symbol:
            raise ValueError("INTRADAY_SYMBOL_MISMATCH")
        row = payload["data"][0]
        stamp = datetime.fromtimestamp(row[0] / 1000, ZONE)
        quote = {"points": round(row[1], 2), "high": round(row[2], 2), "low": round(row[4], 2),
                 "pct": round(row[7] * 100, 2), "turnover_yuan_to_observation": row[8]}
    elif (uri.hostname, uri.path) == ("www.szse.cn", "/api/market/ssjjhq/getTimeData"):
        symbol = params["code"][0]
        if response["code"] != "0" or payload["code"] != symbol:
            raise ValueError("INTRADAY_SYMBOL_MISMATCH")
        stamp = datetime.fromisoformat(payload["marketTime"]).replace(tzinfo=ZONE)
        quote = {"price": payload["now"], "pct": payload["deltaPercent"],
                 "high": payload["high"], "low": payload["low"]}
    else:
        raise ValueError("INTRADAY_SOURCE_UNSUPPORTED")
    return {"code": symbol, "date": stamp.date().isoformat(), "at": stamp.isoformat(), "final_close": False, **quote}


def verified_official_intraday_observation(document, code, as_of):
    """同日盘中报价以原件和取得回执核验，不把行情时刻冒充精确发布时间。"""
    import json

    if (document.get("kind") != "MARKET_DATA" or document.get("codes") != [code]
            or document.get("official_intraday_observation") is not True):
        return False
    try:
        raw = source_bytes(Path(document["raw_path"]))
        if len(raw) > 2_000_000 or content_digest(raw) != document["raw_sha256"]:
            return False
        quote = official_intraday_quote(raw, document["url"])
        stamp = datetime.fromisoformat(quote["at"])
        received = datetime.fromisoformat(document["available_at"])
        return (quote["date"] == document["published_date"]
                and time(9, 25) <= stamp.time() < time(15)
                # 行情服务器时钟可比本机快几秒，两种时刻原样保留，均须早于分析。
                and stamp <= received + timedelta(seconds=3)
                and max(stamp, received) <= as_of
                and received.astimezone(ZONE).date() == stamp.date()
                and quote == json.loads(document["body"]))
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError, IndexError):
        return False


def prepare(now, code: str, materials_path=None, *, planning=None, valuations=None, existing_only=False) -> dict:
    """冻结该基金的公开资料与真实数据库时钟；缺少投向/行情/公告时不生成方向。

    资料包使用既有 hash/payload 格式。正文、发布时间、关联投向及行情由本机采集
    和聊天审阅整理，导入不接受浏览器上传；本函数复核身份、字节及日期边界。
    """
    now = now.astimezone(ZONE)
    path = Path(materials_path or Path(get_settings().fund_material_directory) / "comprehensive" / f"{code}.json")
    if not source_exists(path):
        raise ValueError("COMPREHENSIVE_MATERIALS_REQUIRED")
    # 交接包沿用原有文件/历史兼容读取，不因打开业务输入强制全文入库。
    material = read(path)
    if material.get("fund_code") != code:
        raise ValueError("COMPREHENSIVE_FUND_MISMATCH")
    from app.services.prediction_window_v2 import is_midnight

    w = planning or window(now)
    early = is_midnight(w)
    base = date.fromisoformat(w["base_nav_date"])
    report = material["report"]
    if (
        date.fromisoformat(report["endDate"]) > base
        or report["publishedDate"] > str(now.date())
        or not 0 <= (base - date.fromisoformat(report["endDate"])).days <= 210
    ):
        raise ValueError("COMPREHENSIVE_EXPOSURE_STALE")
    documents = checked_documents(now, code, material)
    by_id = {d["id"]: d for d in documents}
    facts = deepcopy(material["facts"])
    for fact in facts.values():
        categories = {
            "MARKET": "市场行情",
            "DISCLOSURES": "公告",
            "FINANCIALS": "财务",
            "NEWS": "新闻",
            "POLICY": "政策",
        }
        fact["category"] = categories.get(fact.get("category"), fact.get("category"))
        refs, quotes = fact.get("source_refs", []), fact.get("quotes", [])
        if not refs or not set(refs) <= set(by_id) or not quotes:
            raise ValueError("COMPREHENSIVE_FACT_SOURCE_REQUIRED")
        if any(not any(quote in by_id[ref]["body"] for ref in refs) for quote in quotes):
            raise ValueError("COMPREHENSIVE_FACT_QUOTE_INVALID")
        # 事实正文只能由已经匹配的原文组成，不能在导入包里另写未经来源支持的数字或摘要。
        fact["text"] = "\n".join(quotes)
        sources = [
            {"title": by_id[ref]["title"], "url": by_id[ref]["url"], "publishedDate": by_id[ref]["published_date"]}
            for ref in refs
        ]
        fact.update(source=sources[0], sources=sources)
    with get_engine().begin() as connection:
        if existing_only:
            from sqlalchemy import text as sql_text

            connection.execute(sql_text("SET TRANSACTION READ ONLY"))
        source = repo.source(connection)
        profiles = repo.profiles(connection, [code])
        if not profiles or profiles[0]["status"] != "ACTIVE":
            raise ValueError("SOURCE_UNAVAILABLE")
        profile = profiles[0]
        from app.services.comprehensive_calendar import verified_domestic_window
        from app.services.qdii_valuation_contract import verified_qdii_window
        from app.services.vietnam_valuation_contract import POLICY as vn_policy
        from app.services.vietnam_valuation_contract import assess_vietnam_valuation

        valuation_status = None
        if (material.get("calendar_evidence") or {}).get("policy") == vn_policy:
            valuation_status = assess_vietnam_valuation(profile, material, by_id, w, as_of=now)
            if not valuation_status["supported"]:
                raise ValueError("COMPREHENSIVE_VN_CONTRACT_CALENDAR_REQUIRED")
        elif not verified_domestic_window(
            profile, material, by_id, w, calendar_only=early
        ) and not verified_qdii_window(
            profile, material, by_id, w, as_of=now, calendar_only=early
        ):
            raise ValueError("COMPREHENSIVE_CALENDAR_POLICY_REQUIRED")
        if "联接" in profile["fund_name"] and len(material.get("exposure_chain", [])) < 2:
            raise ValueError("COMPREHENSIVE_ETF_LOOKTHROUGH_REQUIRED")
        history_start = base - timedelta(days=120) if early else input_days(base)[0]
        rows = repo.navs(connection, code, source["source_id"], history_start, base)
        # 来源可能提前返回估值日数据，但公告日期仍在未来；这类记录尚不可用。
        # 保留库内原记录与首次响应，只在本次冻结输入中排除，不能倒填公告时间。
        rows = [
            row
            for row in rows
            if row["updated_at"] <= now and (row.get("ann_date") is None or row["ann_date"] <= now.date())
        ]
        options = {"existing_only": True} if existing_only else {}
        missing_versions = []
        if existing_only and early and code == "008888":
            options["missing_versions"] = missing_versions
        observed = repo.observe(connection, code, source, rows, now, **options) if rows else []
    from app.services.fund_material_nav import supplement_nav

    try:
        observed, nav_proof = supplement_nav(profile, material, by_id, observed, w)
    except ValueError as error:
        if not early or str(error) != "COMPREHENSIVE_NAV_BASE_REQUIRED":
            raise
        # 原件可能只覆盖较早的日期。本轮仍用其他证据审阅方向，不以那条净值补缺。
        nav_proof = None
    data = {
        "fund_code": code,
        "fund_name": profile["fund_name"],
        "product_family_id": str(profile["fund_master_id"]),
        "source_id": str(source["source_id"]),
        "retention_days": source["retention_days"],
        "as_of": now.isoformat(),
        "window": w,
        "report": deepcopy(report),
        "companies": deepcopy(material["companies"]),
        "market": deepcopy(material["market"]),
        "documents": documents,
        "facts": facts,
        "nav": observed,
        "latest_nav_date": max((row["nav_date"] for row in observed), default=None),
        "source_manifest": deepcopy(material["source_manifest"]),
        "inventory": deepcopy(material["inventory"]),
        "comprehensive_coverage": deepcopy(material["comprehensive_coverage"]),
        "analysis_policy_version": policy()["version"],
        "materials_path": str(path.resolve()),
        "materials_hash": digest(material),
        "exposure_chain": material.get("exposure_chain", [code]),
        "stock_market_applicable": material.get("stock_market_applicable", True),
        "calendar_evidence": deepcopy(material.get("calendar_evidence")),
    }
    if missing_versions:
        data["source_manifest"]["unregistered_nav_dates"] = missing_versions
    if nav_proof is not None:
        data["nav_provenance"] = {
            "mode": "PER_ROW_PROVENANCE",
            "historical_provider_source_id": str(source["source_id"]),
            "supplement": nav_proof,
        }
        data["source_manifest"]["nav_provenance"] = deepcopy(data["nav_provenance"])
    if material.get("market_quote_exceptions") is not None:
        data["market_quote_exceptions"] = deepcopy(material["market_quote_exceptions"])
    if valuation_status is not None:
        # 允许编译真实缺项以便续办，不把支持合同/日历误写成可以预测。
        data["valuation_status"] = valuation_status
    if len(data["inventory"]) != 16:
        raise ValueError("COMPREHENSIVE_INVENTORY_INVALID")
    data["time_context"] = time_context(data, [str(day) for day in valuations.sessions] if valuations else None)
    # 旧资料整理器把“非基准日行情”一律标缺。仅在正式时间核验已逐证券证明
    # 日本休市参考、且基准日净值等资料全部齐备时，派生本次用途覆盖；不改原包。
    # 来源引用仍须由后续原契约检查，任何缺价、开市停牌或旧净值均不能走此路径。
    market_coverage = data["comprehensive_coverage"].get("MARKET", {})
    references = [
        row.get("valuation_reference", {})
        for group in (data["time_context"]["stocks"], data["time_context"]["markets"])
        for row in group.values()
    ]
    if (
        market_coverage.get("status") == "MISSING"
        and data["time_context"]["baseline_complete"]
        and any(r.get("reason") == "JP_EXCHANGE_HOLIDAY_LAST_SESSION_REFERENCE" for r in references)
        and market_coverage.get("source_refs")
        and set(market_coverage["source_refs"]) <= set(facts) | set(by_id)
    ):
        data["comprehensive_coverage"]["MARKET"] = {
            **market_coverage,
            "status": "AVAILABLE",
            "verified_holiday_references": [r for r in references if r],
        }
    return data
