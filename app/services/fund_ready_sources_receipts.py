"""两只境内基金的对照指数。只保存小回执，报价原件和请求凭据沿用共享库。"""

import json
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from pathlib import Path

from sqlalchemy import inspect, select

from app.models.fund import SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.repositories.fund_sync import TUSHARE_SOURCE_LICENSE_SCOPE as LICENSE
from app.services import fund_exposure_quotes as quotes
from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_daily_profiles import profiles
from app.services.fund_evidence_index import day, hashed, stamp
from app.services.fund_evidence_quotes import FIELDS, QuoteConsumer, parse_index_response, provider_symbol
from app.services.fund_exposure_common import PROJECT, read, save
from app.services.fund_f03_sources import Unavailable
from app.services.material_content import location_exists
from app.services.material_file_access import original_bytes

DOMAIN = "LOCAL_FUND_RADAR_TS_INDEX_V1"
URL = "https://api.tushare.pro"
API = "index_daily"
DEFAULT_DIRECTORY = PROJECT / ".local-runs" / "fund-ready-sources"
# F02 已核档案及该次运行的最终状态。只能证明这是研究对照指数，不能推断持仓或合同基准。
REFERENCE = {
    "002112": ("966fcc5eeca6f3e962983edafecfab7525ccd8c8c8d4da3f77cb2fafb8c3c450",
               "99350c1c5ed6bd91aacde400215670f27f449ce28d1ab9fd49648e1dcb8927d8"),
    "008888": ("e9e7cc3bbb8e7d7ca65c8d7c51214a00f1158c2bd425ac44fd1424455008f2b9",
               "2fe564aadbc17eeddd53e754f82dd3c6ab220f984a69f68a180942ad1e2be009"),
}


def check(ok, reason="UNVERIFIED"):
    if not ok:
        raise Unavailable(reason)


class DomesticQuote(QuoteConsumer):
    @staticmethod
    def supports(code, field):
        return (QuoteConsumer.supports(code, field) or (code == "008888" and field == "CLOSE:980017.SZ")
                or (code == "002112" and field == "CLOSE:000171.SH"))


def reference(code, symbol):
    check(DomesticQuote.supports(code, "CLOSE:" + symbol), "WRONG_SHARE")
    root = PROJECT / ".local-runs" / ("daily-prediction-20261216-fund-" + code)
    profile, state = REFERENCE[code]
    rows = []
    for name, expected in (("fund-profiles", profile), ("run", state)):
        path = root / (name + ".json")
        check(path.resolve() == path and 0 < path.stat().st_size <= 512 * 1024)
        raw = path.read_bytes()
        check(sha256(raw).hexdigest() == expected, "VERSION_CHANGED")
        wrapped = json.loads(raw)
        check(wrapped["hash"] == digest(wrapped["payload"]))
        rows.append(wrapped["payload"])
    check(rows[1]["scope"] == [code], "WRONG_SHARE")
    for profile in (rows[0][code], profiles()[code]):
        if symbol == "980017.SZ":
            check("国证半导体芯片（980017）" in profile["supplement_focus"]["benchmark_source"], "WRONG_BASIS")
        elif symbol == "000171.SH":
            check(profile["market_references"].get(symbol) ==
                  "https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=000171", "WRONG_BASIS")
        else:
            check(profile["market_references"].get(symbol) == URL, "WRONG_BASIS")
    disclosed = stamp(rows[1]["checked_at"])
    start = datetime.fromisoformat(disclosed).astimezone(ZONE).date().isoformat()
    return dict(domain=DOMAIN, subject="fund:" + code, related="index:" + symbol, kind="INDEX",
                valid_from=start, disclosed=disclosed, version=digest([code, symbol, profile, state]))


def registry(conn):
    if conn.dialect.name == "sqlite" and not inspect(conn).has_table(SourceRegistry.__tablename__):
        raise Unavailable("NO_PERMISSION")
    row = conn.execute(select(SourceRegistry.__table__).where(SourceRegistry.source_code == TS)).mappings().first()
    check(row is not None, "NO_PERMISSION")
    return dict(row)


def permission(conn, instant):
    row = registry(conn)
    check(row["source_code"] == TS and row["enabled"] is True and row["license_scope"] == LICENSE
          and isinstance(row["authorized_api_names"], list) and API in row["authorized_api_names"]
          and row["authorization_verified_at"] and row["retention_days"] > 0
          and row["rate_limit_per_minute"] > 0, "NO_PERMISSION")
    start = stamp(row["authorization_verified_at"])
    check(start <= stamp(instant), "DENIED")
    version = digest([TS, row["source_id"], LICENSE, start, row["authorized_api_names"],
                      row["rate_limit_per_minute"], row["retention_days"]])
    return dict(valid_from=start, version=version, retention=row["retention_days"],
                rate=row["rate_limit_per_minute"])


def required_session(instant):
    sessions, _ = calendar()
    at = datetime.fromisoformat(stamp(instant)).astimezone(ZONE)
    # 最后一个已核交易日的窗口会跨过年末。到次日 17 点前，所需收盘日仍完全落在
    # 已核日历内。这里不推定次日开市，更不允许为未知日期取件。
    if sessions and at.date() == sessions[-1] + timedelta(days=1) and at.time() < time(17):
        return sessions[-1].isoformat()
    check(sessions and sessions[0] <= at.date() <= sessions[-1], "UNVERIFIED")
    return quotes.published_quote_end(sessions, at).isoformat()


def request(symbol, period):
    return dict(api=API, params=dict(ts_code=provider_symbol(symbol), trade_date=day(period).replace("-", "")),
                fields=list(FIELDS))


def receipt_id(receipt):
    return digest(receipt)


def receipt(locator):
    root = quotes.ROOT / "quote-receipt-versions"
    path = root / (hashed(locator) + ".json")
    check(path.resolve() == path and location_exists(path))
    result = read(path)
    check(receipt_id(result) == locator, "VERSION_CHANGED")
    return result


def path_for(checksum):
    path = quotes.ROOT / "raw" / (hashed(checksum) + ".json")
    check(path.resolve() == path)
    return path


def validate(item, query, grant, instant):
    check(all(item[k] == v for k, v in query.items()) and item["api"] == API
          and item["fields"] == list(FIELDS), "WRONG_BASIS")
    checksum = hashed(item["sha256"])
    check(item["file"] == f"raw/{checksum}.json" and receipt(receipt_id(item)) == item)
    at = datetime.fromisoformat(stamp(item["received_at"]))
    end = min(stamp(item["expires_at"]), stamp(at + timedelta(days=grant["retention"])))
    check(grant["valid_from"] <= stamp(at) <= stamp(instant) < end, "EXPIRED")
    period = datetime.strptime(query["params"]["trade_date"], "%Y%m%d").date()
    check(at >= datetime.combine(period, time(15), ZONE), "LATE")
    return end


def original(item, *, allow_empty=False):
    raw = original_bytes(path_for(item["sha256"]))
    check(sha256(raw).hexdigest() == item["sha256"], "VERSION_CHANGED")
    if allow_empty:
        body = json.loads(raw)
        data = body.get("data")
        if (type(body.get("code")) is int and body["code"] == 0 and isinstance(data, dict)
                and data.get("has_more") is False and data.get("fields") == list(FIELDS) and data.get("items") == []):
            return None
    symbol = item["params"]["ts_code"]
    period = datetime.strptime(item["params"]["trade_date"], "%Y%m%d").date().isoformat()
    key = digest(["index:" + symbol, "CN", "CLOSE:" + symbol, "PRICE", period])
    check(key in parse_index_response(raw), "WRONG_BASIS")
    return raw


# 允许当天的只读缓存复核。首个采用新规则的 00:30 正式批次为 12 月 20 日。
PRECISION_FROM = datetime(2026, 12, 19, 9, 40, tzinfo=ZONE)
# 仅允许已核实的首收和复核位数组合。收盘最多四位，成交额最多五位。
_CHIP_PRECISION_PAIRS = {"close": {(2, 3), (2, 4), (3, 4)}, "amount": {(3, 4), (3, 5)}}


def _chip_return_precision(old, new, changes):
    """仅收盘精度增加引起的末位进位。两版各自按同一昨收复算，拒绝半格边界。"""
    unit = Decimal("0.0001")
    if "close" not in changes or old["pre_close"] != new["pre_close"]:
        return False
    previous = Decimal(old["pre_close"])
    before, after = (Decimal(row["pct_chg"]) for row in (old, new))
    if abs(after - before) != unit or before * after <= 0:
        return False
    for row, rate in ((old, before), (new, after)):
        # 交叉相乘判定是否严格落在四位小数的舍入区间内，不用原解析器的宽容差。
        delta = (Decimal(row["close"]) - previous) * 100
        if rate.as_tuple().exponent != -4 or abs(delta - rate * previous) * 2 >= unit * previous:
            return False
    return True


def _chip_precision(first, current, binding, parsed, bodies):
    # 仅比较首收已显示的位数。不能把后来增加的精度写进首收，也不放宽其他指数的复核。
    diff = "VERSION_CHANGED"
    check(binding and binding["fund_code"] == "008888" and stamp(binding["cutoff"]) >= stamp(PRECISION_FROM)
          and stamp(first["received_at"]) < stamp(current["received_at"])
          and first["api"] == API and first["fields"] == list(FIELDS)
          and first["params"]["ts_code"] == "980017.SZ" and parsed[0].keys() == parsed[1].keys(), diff)
    old, new = [next(iter(row.values())) for row in parsed]
    check(first["params"] == {"ts_code": "980017.SZ", "trade_date": old["trade_date"]}
          and old["ts_code"] == "980017.SZ", diff)
    changes = {}
    for i, key in enumerate(FIELDS):
        if old[key] == new[key]:
            continue
        if key == "pct_chg":
            check(_chip_return_precision(old, new, changes), diff)
            changes[key] = dict(original=old[key], observed=new[key])
            bodies[1]["data"]["items"][0][i] = bodies[0]["data"]["items"][0][i]
            continue
        check(key in _CHIP_PRECISION_PAIRS, diff)
        before, after = Decimal(old[key]), Decimal(new[key])
        places = -before.as_tuple().exponent
        check((places, -after.as_tuple().exponent) in _CHIP_PRECISION_PAIRS[key], diff)
        quantum = Decimal(1).scaleb(-places)
        check(before > 0 and abs(after - before) < quantum / 2
              and after.quantize(quantum, rounding=ROUND_HALF_UP) == before, diff)
        changes[key] = dict(original=old[key], observed=new[key])
        bodies[1]["data"]["items"][0][i] = bodies[0]["data"]["items"][0][i]
    check(changes, diff)
    method = "CHIP_FIRST_PRECISION_V2" if "pct_chg" in changes else "CHIP_FIRST_PRECISION_V1"
    return dict(method=method, fields=changes, selected=first["sha256"])


def same_response(first, current, *, binding=None):
    # 两份原文各自验哈希。除请求号外，任何差异必须有明确的可重放依据。
    check(all(first[k] == current[k] for k in ("api", "params", "fields")), "WRONG_BASIS")
    raw = [original(row) for row in (first, current)]
    parsed = [parse_index_response(body) for body in raw]
    bodies = [json.loads(body) for body in raw]
    for body in bodies:
        if "request_id" in body:
            check(isinstance(body.pop("request_id"), str))
    comparison = None if parsed[0] == parsed[1] else _chip_precision(first, current, binding, parsed, bodies)
    check(digest(bodies[0]) == digest(bodies[1]), "VERSION_CHANGED")
    return comparison


class Proofs:
    def __init__(self, directory):
        self.directory = Path(directory).absolute()
        check(self.directory.resolve() == self.directory
              and (not PROJECT.drive or self.directory.drive.lower() == PROJECT.drive.lower()))

    def path(self, section, key):
        path = self.directory / section / (hashed(key) + ".json")
        check(path.resolve() == path)
        return path

    def put(self, section, value, *, key=None):
        identity = key or digest(value)
        path = self.path(section, identity)
        if not location_exists(path):
            try:
                save(path, value, share_materials=False)
            except FileExistsError:
                pass
        check(read(path) == value, "VERSION_CHANGED")
        return identity

    def check_bytes(self, locator):
        value = read(self.path("checks", locator))
        check(digest(value) == locator and value["checked_at"] >= value["binding"]["cutoff"])
        observation = receipt(value["observation"])
        first = receipt(value["original_receipt"])
        check(first["sha256"] == value["raw_sha256"] and observation["sha256"] == value["observed_sha256"]
              and stamp(observation["received_at"]) == value["observed_at"]
              and value["binding"]["cutoff"] <= value["observed_at"] <= value["checked_at"])
        comparison = same_response(first, observation, binding=value["binding"])
        check(value.get("comparison") == comparison, "VERSION_CHANGED")
        return canonical(value).encode()
