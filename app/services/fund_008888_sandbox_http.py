"""仅隔离交付使用。Java 只读当期月评和独立发布，个人信息不经过该端口。"""

import hmac
import json
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

from app.core.config import get_settings
from app.services import prediction_review_v2_publication as publication
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_daily_quality import rating_breakdown

RATING = f"/internal/v1/funds/{CODE}/rating"
FORECAST = f"/internal/v1/multi-predictions/funds/{CODE}/review-v2/current-window?include_advice=true"


def monthly():
    """只读运行中的正式月评。服务密钥不传给临时 JVM，且不允许转发到其他地址。"""
    headers = {"X-Service-Token": get_settings().ai_service_token.get_secret_value()}
    try:
        with httpx.stream("GET", "http://127.0.0.1:8000" + RATING, trust_env=False, headers=headers,
                          timeout=10, follow_redirects=False) as response:
            require(response.status_code == 200, "MONTHLY_STATUS")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                require(len(body) <= 512 * 1024, "MONTHLY_SIZE")
            return json.loads(body)
    except httpx.HTTPError:
        raise ValueError("FRESH_MONTHLY_UNAVAILABLE") from None


def check_monthly(original, rating, cutoff):
    """核对重算与发布值，包括五维逐项数据、原始出处和估算来源。允许旧版摘要省略权重句。"""
    def entries(data):
        return {k: v for k, v in data.items() if v is not None}

    keys = ("fundCode", "asOfDate", "status", "partialScore", "scoreRange", "scoreCoverage", "grade", "gradeLabel")
    require(re.fullmatch("[a-f0-9]{64}", rating["ratingRef"]) and rating["fundCode"] == CODE
            and all(original.get(k) == rating.get(k) for k in keys)
            and Decimal(original["score"]) == Decimal(rating["score"])
            and entries(original["dataDates"]) == entries(rating["dataDates"])
            and len(original["dimensions"]) == len(rating["dimensions"]) == 5
            and [entries(x) for x in original["dimensions"]] == [entries(x) for x in rating["dimensions"]]
            and rating_breakdown(CODE, rating, day=cutoff.date())
            == rating_breakdown(CODE, original, day=cutoff.date()),
            "MONTHLY_CONFLICT")


def projected(store, clock, *, include_advice=True):
    def active(code, deadline):
        row = store.load("forecast")
        at = datetime.fromisoformat(row["adopted_at"])
        require(code == CODE and set(row["views"]) == {CODE} and at <= clock()
                and datetime.fromisoformat(store.state["window"]["deadline_at"]) == datetime.fromisoformat(deadline)
                and at < datetime.fromisoformat(deadline), "CURRENT_WINDOW")
        return dict(row, adopted_at=at)

    return publication.forecast_from_store(CODE, clock=clock(), include_advice=include_advice, active=active,
                                           evidence_root=store.batch)


def current(store, clock):
    result = projected(store, clock)
    require(result == store.load("presentation") and result.get("adviceEvidence"), "CURRENT_PUBLICATION")
    return result


def publish_evidence(store, periods, clock, guard):
    from app.services.fund_008888_daily_business import store_advice_evidence

    bound(store.batch, store.state)
    view = store.load("presentation")
    key = store.load("forecast")["release_id"]

    def reader(code, *, include_advice=False):
        require(code == CODE, "FORECAST_CODE")
        return projected(store, clock, include_advice=include_advice)

    def target(identifier):
        path = publication.advice_evidence_path(identifier, root=store.batch)
        require(identifier == key and path.is_relative_to(store.batch), "EVIDENCE_BINDING")
        return path

    release = dict(status="ADOPTED", releaseId=key, adoptedAt=view["review"]["adoptedAt"])
    signals = {field: view["adviceEvidence"][field] for field in ("market", "operations")}
    store_advice_evidence(store.batch, store.state, periods, release, signals, guard, reader=reader, destination=target)
    current(store, clock)


@contextmanager
def transport(store, clock):
    bound(store.batch, store.state)
    current(store, clock)
    token = secrets.token_hex(32)
    records = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if (not hmac.compare_digest(self.headers.get("X-Service-Token", ""), token)
                    or self.path not in (RATING, FORECAST) or self.path in records):
                self.send_error(403)
                return
            try:
                if self.path == RATING:
                    data = monthly()
                    require(data == store.load("rating")["rating"], "MONTHLY_CHANGED")
                else:
                    data = current(store, clock)
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            except Exception as exc:
                records["error"] = str(exc) if str(exc).startswith("FRESH_") else type(exc).__name__
                self.send_error(409)
                return
            records[self.path] = digest(data)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield dict(url=f"http://127.0.0.1:{server.server_port}", token=token), records
        finally:
            server.shutdown()
            worker.join(timeout=3)
            if records.get("error"):
                raise ValueError("FRESH_HTTP_" + records["error"])
    verify(store, records, clock)


def verify(store, records, clock):
    require(records == {RATING: digest(store.load("rating")["rating"]), FORECAST: digest(current(store, clock))},
            "JAVA_HTTP_READBACK")
