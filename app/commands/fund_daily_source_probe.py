"""F01 手动小样本。登记状态、实测结果和可否用于历史结论分开，不写业务库。"""

import argparse
import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import get_nav_preview_engine
from app.integrations import tushare_access
from app.integrations.fund_pilot_authorized import API
from app.integrations.tushare import TushareIntegrationError, _parse_response
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE
from app.services.direction_1d_protocol import canonical
from app.services.fund_daily_budget import GATE_ROOT
from app.services.fund_exposure_common import now
from app.services.prediction_trial_v2 import storage_check

LIMIT_BYTES = 256 * 1024
MAX_SECONDS = 95
SAMPLE_DAY = "20261215"
CODES = ("002112.OF", "008888.OF", "017437.OF")
QUOTES = "ts_code,trade_date,close,pre_close,pct_chg"


@dataclass(frozen=True)
class Case:
    api: str
    code: str
    fields: str
    start: str = ""
    end: str = ""
    max_rows: int = 1

    def params(self):
        if self.api == "index_classify":
            return {"level": "L1", "src": "SW2021"}
        if self.api == "fund_company":
            return {}
        key = "index_code" if self.api == "index_weight" else "ts_code"
        result = {key: self.code}
        if self.start:
            result.update(start_date=self.start, end_date=self.end)
        return result


# 明确限定个人研究所需的最小字段、对象和日期。来源登记只做交集，不接受命令行传任意接口。
CASES = (
    Case("daily", "000988.SZ", QUOTES, SAMPLE_DAY, SAMPLE_DAY),
    Case("daily_basic", "000988.SZ", "ts_code,trade_date,close,turnover_rate", SAMPLE_DAY, SAMPLE_DAY),
    Case("fund_daily", "159995.SZ", QUOTES, SAMPLE_DAY, SAMPLE_DAY),
    Case("fund_share", "159995.SZ", "ts_code,trade_date,fd_share", SAMPLE_DAY, SAMPLE_DAY),
    *(Case("index_daily", code, QUOTES, SAMPLE_DAY, SAMPLE_DAY)
      for code in ("000300.SH", "000905.SH", "000171.SH", "980017.SZ")),
    *(Case("fund_nav", code, "ts_code,nav_date,ann_date,unit_nav,accum_nav", "20261211", SAMPLE_DAY, 5)
      for code in CODES),
    *(Case("fund_basic", code, "ts_code,name,market", max_rows=1) for code in CODES),
    Case("fund_manager", "002112.OF", "ts_code,begin_date,end_date", max_rows=60),
    Case("fund_div", "002112.OF", "ts_code,ann_date,ex_date,div_cash", max_rows=150),
    Case("index_basic", "000001.SH", "ts_code,name,market"),
    Case("index_classify", "", "index_code,level,src", max_rows=60),
    Case("index_weight", "000300.SH", "index_code,con_code,trade_date,weight", "20261130", "20261130", 350),
    Case("fund_company", "", "name", max_rows=400),
)

# 单独复核已有分红样例、除息日及周日。不得为重查一项再次遍历所有接口。
BOUNDARIES = (
    next(c for c in CASES if c.api == "fund_div"),
    Case("fund_nav", "002112.OF", "ts_code,nav_date,ann_date,unit_nav,accum_nav", "20190717", "20190717"),
    Case("daily", "000988.SZ", QUOTES, "20261213", "20261213"),
)
DIVIDEND_DETAIL = Case("fund_div", "002112.OF",
                       "ts_code,ann_date,imp_anndate,base_date,div_proc,record_date,ex_date,pay_date,div_cash",
                       max_rows=30)


def registered():
    with get_nav_preview_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = 1000"))
        if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
            raise ValueError("READ_ONLY_REQUIRED")
        row = conn.execute(text("""
            SELECT enabled, authorized_api_names, rate_limit_per_minute, retention_days, authorization_verified_at
            FROM source_registry WHERE source_code=:code
        """), {"code": TUSHARE_SOURCE_CODE}).mappings().one()
        conn.rollback()
    return {"enabled": row["enabled"], "apis": sorted(set(row["authorized_api_names"] or ())),
            "rate": row["rate_limit_per_minute"], "retention": row["retention_days"],
            "verified": row["authorization_verified_at"].isoformat() if row["authorization_verified_at"] else None}


def _provider_status(body):
    msg = str(body.get("msg") or "")
    if re.search(r"每分钟|频次|频率|访问次数|限流|每小时|每天最多", msg):
        return "RATE_LIMITED"
    if re.search("token|令牌", msg, re.I):
        return "AUTH_FAILED"
    if re.search("权限|积分|无权|未开通", msg):
        return "ACCESS_REQUIRED"
    return "PROVIDER_REJECTED"


def _number(value, *, positive=False):
    if value is None or isinstance(value, bool):
        return False
    x = Decimal(str(value))
    return x.is_finite() and (not positive or x > 0)


def _date(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9]{8}", value):
        raise ValueError("DATE_FORMAT")
    return date.fromisoformat(value).isoformat()


def assess(case, body):
    if not isinstance(body, dict) or type(body.get("code")) is not int:
        return {"status": "FORMAT_CHANGED"}
    if body["code"] != 0:
        return {"status": _provider_status(body)}
    data = body.get("data")
    if not isinstance(data, dict):
        return {"status": "FORMAT_CHANGED"}
    if data.get("has_more") not in (False, None):
        return {"status": "TRUNCATED"}
    try:
        rows = _parse_response(case.api, body)
        if not rows:
            return {"status": "EMPTY", "rows": 0}
        if len(rows) > case.max_rows:
            return {"status": "OUTSIDE_SAMPLE", "rows": len(rows)}
        fields = case.fields.split(",")
        if not set(fields) <= set(data["fields"]) or len(set(data["fields"])) != len(data["fields"]):
            raise ValueError("FIELDS")
        dates, announced, ids = set(), set(), set()
        dividends, events = {}, {}
        for row in rows:
            if case.code and row.get("ts_code", row.get("index_code")) != case.code:
                return {"status": "WRONG_CODE"}
            if case.api == "index_classify" and (row["src"] != "SW2021" or row["level"] != "L1"):
                return {"status": "WRONG_SCOPE"}
            if case.start:
                stamp = row.get("trade_date") or row.get("nav_date")
                day = _date(stamp)
                if not case.start <= stamp <= case.end:
                    return {"status": "WRONG_DATE"}
                key = (day, row.get("con_code"))
                if key in ids:
                    return {"status": "DUPLICATE"}
                ids.add(key)
                dates.add(day)
            for field in ("name", "market", "index_code", "con_code"):
                if field in fields and not str(row.get(field) or "").strip():
                    return {"status": "FIELD_MISSING"}
            for field in ("unit_nav", "accum_nav", "close", "pre_close", "pct_chg", "turnover_rate",
                          "fd_share", "weight", "div_cash"):
                if field in fields and not _number(row.get(field), positive=field not in ("pct_chg", "turnover_rate")):
                    return {"status": "FIELD_MISSING"}
            if "turnover_rate" in fields and Decimal(str(row["turnover_rate"])) < 0:
                return {"status": "FIELD_MISSING"}
            if case.api == "fund_manager":
                if row.get("end_date") and _date(row["end_date"]) < _date(row["begin_date"]):
                    return {"status": "WRONG_DATE"}
                _date(row["begin_date"])
            if case.api == "fund_div":
                ex = _date(row["ex_date"])
                if case == DIVIDEND_DETAIL:
                    for name in ("ann_date", "record_date", "pay_date"):
                        _date(row[name])
                    if row["div_proc"] != "实施":
                        return {"status": "PROCESS_REVIEW", "rows": len(rows)}
                    if ex in events:
                        if events[ex] != row:
                            return {"status": "EVENT_CONFLICT", "rows": len(rows)}
                        continue
                    events[ex] = row
                if ex in dividends:
                    return {"status": "DUPLICATE"}
                dividends[ex] = Decimal(str(row["div_cash"]))
                dates.add(ex)
            if row.get("ann_date"):
                announced.add(_date(row["ann_date"]))
        # 成功只表示一次取回。没有时分秒的公告日不能确定是否赶上信息截点。
        checks = {}
        if case.api == "fund_div" and case.code == "002112.OF":
            if case == DIVIDEND_DETAIL:
                checks.update(implemented_events=len(events), repeated_rows=len(rows) - len(events))
            # 对照 12/16 已有的每十份派息记录。只存是否相符，不另存历史分红明细。
            checks["cash_per_ten_match"] = {
                stamp: dividends[stamp] * 10 == amount if stamp in dividends else None
                for stamp, amount in (("2019-07-17", Decimal("0.4000")), ("2019-05-31", Decimal("0.1000")))
            }
        return {"status": "SAMPLE", "rows": len(rows), "dates": sorted(dates), **checks,
                "announcement_dates": sorted(announced), "has_exact_publication_time": False}
    except (TushareIntegrationError, KeyError, ValueError, ArithmeticError, TypeError):
        return {"status": "FORMAT_CHANGED"}


def _query(http, token, case, rate, deadline):
    if time.monotonic() >= deadline:
        return {"status": "BUDGET_REACHED"}
    tushare_access.reserve_free(case.api, case.params(), min(45, rate))
    if time.monotonic() >= deadline:
        return {"status": "BUDGET_REACHED"}
    payload = {"api_name": case.api, "params": case.params(), "fields": case.fields, "token": token}
    with http.stream("POST", API, json=payload) as response:
        if response.status_code == 429:
            return {"status": "RATE_LIMITED"}
        if response.status_code in {401, 403}:
            return {"status": "HTTP_DENIED", "http": response.status_code}
        if response.status_code != 200:
            return {"status": "HTTP_ERROR", "http": response.status_code}
        raw = bytearray()
        for block in response.iter_bytes(chunk_size=16384):
            if time.monotonic() >= deadline:
                return {"status": "BUDGET_REACHED"}
            if len(raw) + len(block) > LIMIT_BYTES:
                return {"status": "RESPONSE_LIMIT"}
            raw.extend(block)
        try:
            body = json.loads(raw)
        except (UnicodeError, ValueError):
            return {"status": "FORMAT_CHANGED"}
        return {**assess(case, body), "response_sha256": sha256(raw).hexdigest(), "response_bytes": len(raw)}


def run(registry, settings, *, live=False, transport=None, boundary=False, dividend=False):
    start = time.monotonic()
    results, halted, failures = [], None, 0
    approved = set(registry["apis"])
    endpoint = settings.tushare_api_url.rstrip("/") == API == "https://api.tushare.pro"
    token = settings.tushare_token.get_secret_value() if endpoint and live else ""
    with httpx.Client(transport=transport, follow_redirects=False, timeout=httpx.Timeout(5.0, connect=3.0)) as http:
        samples = (DIVIDEND_DETAIL,) if dividend else BOUNDARIES if boundary else CASES
        for case in samples:
            item = {"api": case.api, "subject": case.code, "fields": case.fields, "params": case.params()}
            results.append(item)
            if (case.api not in approved or not registry["enabled"] or not registry["verified"]
                    or not registry.get("rate") or registry["rate"] < 1):
                item.update(status="NOT_REGISTERED")
            elif not live:
                item.update(status="NOT_TESTED")
            elif not tushare_access.is_free(case.api):
                item.update(status="PAID_API_DISABLED")
            elif not endpoint or not token:
                item.update(status="CONFIG_UNAVAILABLE")
            elif halted or time.monotonic() - start >= MAX_SECONDS:
                item.update(status=halted or "BUDGET_REACHED")
            else:
                item["started_at"] = now().isoformat()
                try:
                    item.update(_query(http, token, case, registry["rate"], start + MAX_SECONDS))
                except httpx.HTTPError:
                    item.update(status="NETWORK_ERROR")
                except tushare_access.TushareAccessDenied as error:
                    item.pop("started_at", None)
                    item.update(status=str(error))
                except RuntimeError:
                    item.update(status="REQUEST_BUDGET_BUSY")
                item["finished_at"] = now().isoformat()
                if item["status"] in {"AUTH_FAILED", "RATE_LIMITED", "HTTP_DENIED", "REQUEST_BUDGET_BUSY"}:
                    halted = "STOPPED_AFTER_REJECTION"
                failures = failures + 1 if item["status"] in {"NETWORK_ERROR", "HTTP_ERROR"} else 0
                if failures >= 2:
                    halted = "STOPPED_AFTER_FAILURES"
    return {"sample_day": None if boundary or dividend else SAMPLE_DAY, "boundary": boundary, "dividend": dividend,
            "observed_at": now().isoformat(), "live": live, "registry": registry,
            "apis_tested": len({r["api"] for r in results if r.get("started_at")
                                and r["status"] not in {"BUDGET_REACHED", "REQUEST_BUDGET_BUSY"}}),
            "apis_with_sample": sorted({r["api"] for r in results if r["status"] == "SAMPLE"}),
            "counts": dict(Counter(row["status"] for row in results)), "checks": results,
            "scope": "仅为本机单次能力检查，不登记新权限，不写业务数据。不证明全量、历史连续性和截点前可用。"}


def save_report(value, path: Path):
    if path.resolve() != path.absolute():
        raise ValueError("REPORT_PATH")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical(value).encode("utf-8")
    with path.open("xb") as stream:
        stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("REPORT_READBACK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="仅测试已登记且允许的固定样本，不重试")
    mode.add_argument("--probe-boundary", action="store_true", help="仅测两项分红相关样例和一个休市日")
    mode.add_argument("--probe-dividend", action="store_true", help="只核 002112 分红实施状态与重复事件")
    args = parser.parse_args()
    at = now()
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    result = run(registered(), get_settings(), live=args.probe or args.probe_boundary or args.probe_dividend,
                 boundary=args.probe_boundary, dividend=args.probe_dividend)
    storage_check(at.replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    tag = "source-dividend" if args.probe_dividend else "source-boundary" if args.probe_boundary else "source-probe"
    path = GATE_ROOT / "reports" / str(at.date()) / f"{tag}-{at:%H%M%S}.json"
    save_report(result, path)
    print(json.dumps({"path": str(path), "counts": result["counts"], "apis": result["apis_tested"]}))


if __name__ == "__main__":
    main()
