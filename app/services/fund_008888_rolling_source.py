"""008888 最近六个交易日的证据。只追加本次真实收件，不补签每日首收。"""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.integrations import tushare_access
from app.services import fund_008888_quotes as chip
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_exposure import _disclosed
from app.services.fund_evidence_index import stamp
from app.services.fund_evidence_quotes import _unique
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_exposure_quotes import Provider
from app.services.fund_prediction_market_recovery import FIELDS, quote_row
from app.services.fund_ready_index_window import Deferred, attempt, query_lock
from app.services.fund_ready_sources_receipts import (
    Proofs,
    check,
    path_for,
    receipt,
    registry,
    required_session,
)
from app.services.material_file_access import original_bytes

HOME = PROJECT / ".local-runs/fund-close-recovery/008888/rolling-v1"
ETFS = ("159995.SZ", "159801.SZ", "159813.SZ")
BASIC = ["ts_code", "name", "benchmark", "status", "market", "list_date", "delist_date",
         "invest_type", "type", "management", "found_date"]
SHARE = ["ts_code", "trade_date", "fd_share"]
NAV = ["ts_code", "nav_date", "ann_date", "unit_nav", "accum_nav", "adj_nav"]
LIMIT = 64 * 1024


class SeriesProvider(Provider):
    supported = frozenset(("daily", "fund_daily", "fund_share", "fund_basic"))


class NavProvider(Provider):
    supported = frozenset(("fund_nav",))


def grant_at(at, provider=SeriesProvider):
    with chip._session() as session:
        conn = session.connection()
        grant = chip._grant(conn, "daily", at)
        row = registry(conn)
        check(grant["version"] == digest([chip.TS, row["source_id"], chip.LICENSE,
                                          stamp(row["authorization_verified_at"]), row["authorized_api_names"],
                                          row["rate_limit_per_minute"], row["retention_days"]]), "VERSION_CHANGED")
        return dict(grant, apis=sorted(provider.supported.intersection(row["authorized_api_names"])))


def context(at):
    check(at.tzinfo is not None)
    at = at.astimezone(ZONE)
    sessions, version = calendar()
    latest = required_session(at)
    days = [d.isoformat() for d in sessions if d.isoformat() <= latest][-6:]
    check(len(days) == len(set(days)) == 6 and days == sorted(days) and days[-1] == latest, "WRONG_BASIS")
    book = chip.documents.active_book(at)
    if book is None:
        book, _ = _disclosed(at)
        roster = chip._roster(at)
    else:
        roster = chip._book_roster(book, at)
    weights = {row["code"]: row["combined_pct"] for row in book["top10"]}
    check(roster["symbols"] == [chip.TARGET, *weights] and book["reports"] == roster["reports"]
          and len(weights) == 10 and all(date.fromisoformat(s["published_on"]) < date.fromisoformat(days[0])
                                        for s in roster["reports"].values()), "WRONG_SHARE")
    return dict(fund_code=chip.CODE, purpose="ROLLING_RESEARCH_ONLY", days=days, calendar=version,
                owner_hash=chip._owner(), grant=grant_at(at), roster=roster, weights=weights)


def stocks_for(days):
    return chip.symbols_at(datetime.combine(date.fromisoformat(days[-1]), time(17), ZONE))[1:]


def query(api, symbol, days, *, stocks=None):
    if api == "daily" and stocks is None:
        stocks = stocks_for(days)
    check(api in SeriesProvider.supported | NavProvider.supported and ((api == "daily" and symbol in stocks)
          or (api != "daily" and symbol in ETFS)), "WRONG_SHARE")
    params = {"ts_code": symbol}
    if api != "fund_basic":
        params.update(start_date=days[0].replace("-", ""), end_date=days[-1].replace("-", ""))
    fields = {"fund_basic": BASIC, "fund_share": SHARE, "fund_nav": NAV}
    return dict(api=api, params=params, fields=fields.get(api, FIELDS))


def parse(doc, request, days):
    api, symbol, fields = request["api"], request["params"]["ts_code"], request["fields"]
    check(type(doc["code"]) is int and doc["code"] == 0 and doc["data"]["has_more"] is False
          and isinstance(doc["data"]["items"], list) and doc["data"]["fields"] == fields, "TRUNCATED")
    items = doc["data"]["items"]
    check(items, "EMPTY")
    check(len(items) <= (1 if api == "fund_basic" else len(days)), "TRUNCATED")
    values = {}
    for raw in items:
        check(isinstance(raw, list) and len(raw) == len(fields) and raw[0] == symbol, "WRONG_SHARE")
        row = dict(zip(fields, raw, strict=True))
        if api == "fund_basic":
            check(row["market"] == "E" and isinstance(row["name"], str) and row["name"], "WRONG_SHARE")
            return row
        d = row["nav_date" if api == "fund_nav" else "trade_date"]
        day = date.fromisoformat(d).isoformat()
        check(day in days and day not in values and d == day.replace("-", ""), "WRONG_BASIS")
        if api == "fund_nav":
            check(all(type(row[k]) in (int, float) and Decimal(str(row[k])).is_finite() and row[k] > 0
                      for k in ("unit_nav", "accum_nav", "adj_nav")), "UNVERIFIED")
            check(date.fromisoformat(row["ann_date"]) >= date.fromisoformat(day), "LATE")
            values[day] = row
        elif api == "fund_share":
            units = row["fd_share"]
            check(type(units) in (float, int) and Decimal(str(units)).is_finite() and units > 0, "UNVERIFIED")
            values[day] = units
        else:
            single = dict(code=0, data={"fields": fields, "items": [raw]})
            quote = quote_row(single, symbol, day, api)
            check(quote["amount"] is not None, "UNVERIFIED")
            values[day] = quote
    return values


def original(item, request, context, as_of):
    grant = context["grant"]
    received = datetime.fromisoformat(item["received_at"])
    check(all(item[k] == v for k, v in request.items()) and request["api"] in grant["apis"]
          and item["file"] == f"raw/{item['sha256']}.json" and stamp(grant["valid_from"]) <= stamp(received)
          and received <= as_of and max(now(), as_of) < min(datetime.fromisoformat(item["expires_at"]),
                                                             received + timedelta(days=grant["retention"])),
          "EXPIRED")
    path = path_for(item["sha256"])
    check(0 < path.stat().st_size <= LIMIT, "TRUNCATED")
    data = original_bytes(path, expected_hash=item["sha256"])
    values = parse(json.loads(data, object_pairs_hook=_unique), request, context["days"])
    if request["api"] == "fund_nav":
        check(all(date.fromisoformat(r["ann_date"]) <= received.astimezone(ZONE).date()
                  for r in values.values()), "NOT_PUBLISHED")
    return values


def _identity(ctx, request):
    if request["api"] == "daily":
        # 即使调用方传入了自行构造的区间请求，也只接受本轮已核名单上的十只股票。
        weights = ctx["weights"]
        check(len(weights) == 10 and ctx["roster"]["symbols"] == [chip.TARGET, *weights]
              and request == query("daily", request["params"]["ts_code"], ctx["days"], stocks=weights),
              "WRONG_SHARE")
    return {"scope": digest(ctx), "request": request}


def disabled(api, days):
    """新交易日不让同键的旧付费缓存冒充免费首收。更早的历史窗口仍保留原有核验规则。"""
    from app.services.fund_close_recovery import PUBLIC_FROM

    return date.fromisoformat(days[-1]) >= PUBLIC_FROM and not tushare_access.is_free(api)


def load(ctx, request, at, *, home=HOME):
    if disabled(request["api"], ctx["days"]):
        return None
    proofs = Proofs(home)
    identity = _identity(ctx, request)
    path = proofs.path("captured", digest(identity))
    if not path.is_file():
        return None
    capture = read(path)
    check(capture["identity"] == identity, "VERSION_CHANGED")
    item = receipt(capture["receipt"])
    check(stamp(capture["started"]) <= stamp(item["received_at"]) <= stamp(capture["checked"]) <= stamp(at)
          and required_session(datetime.fromisoformat(capture["started"])) == ctx["days"][-1], "LATE")
    values = original(item, request, ctx, at)
    return values, dict(receipt=capture["receipt"], sha256=item["sha256"], received_at=item["received_at"],
                        checked_at=capture["checked"])


def acquire(ctx, request, provider, deadline, *, home=HOME, start_before=None):
    proofs = Proofs(home)
    identity = _identity(ctx, request)
    grant = ctx["grant"]
    check(request["api"] in grant["apis"], "DENIED")
    with query_lock(proofs, identity):
        saved = load(ctx, request, now(), home=home)
        if saved:
            return saved

        def reserve():
            cfg = chip.get_settings()
            check(cfg.tushare_api_url == chip.URL and cfg.tushare_token.get_secret_value().strip()
                  and provider.source["rate_limit_per_minute"] == grant["rate"]
                  and provider.source["retention_days"] == grant["retention"], "NO_PERMISSION")
            check(chip._owner() == ctx["owner_hash"] and grant_at(now(), type(provider)) == grant, "DENIED")
            at = now()
            if at >= min(start_before or deadline, deadline - timedelta(seconds=30)):
                raise Deferred(dict(reason="LATE", attempts=0, retry_at=(at + timedelta(minutes=5)).isoformat()))
            check(required_session(at) == ctx["days"][-1], "LATE")

        def fetch():
            start = now()
            check(start < deadline and required_session(start) == ctx["days"][-1], "LATE")
            count = getattr(provider, "count", None)
            _, item = provider.query(**request, recheck_since=start)
            if count is not None:
                check(provider.count == count + 1, "UNVERIFIED")
            check(stamp(start) <= stamp(item["received_at"]), "LATE")
            check(chip._owner() == ctx["owner_hash"] and grant_at(now(), type(provider)) == grant, "DENIED")
            result = original(item, request, ctx, now())
            if request["api"] != "fund_basic":
                check(set(result) == set(ctx["days"]), "NOT_PUBLISHED")
            check(receipt(digest(item)) == item, "VERSION_CHANGED")
            checked = now()
            check(checked < deadline and required_session(checked) == ctx["days"][-1], "LATE")
            proofs.put("captured", dict(identity=identity, receipt=digest(item), started=start.isoformat(),
                                       checked=checked.isoformat()), key=digest(identity))
            return item

        # 同一供应商的冷却期也约束首收，失败次数则按各自请求分开。
        shared = Proofs(chip.DEFAULT_DIRECTORY) if home == HOME else proofs
        attempt(proofs, identity, grant, deadline, now, fetch, throttle_proofs=shared, before_attempt=reserve,
                provider=provider)
        return load(ctx, request, now(), home=home)


def pending(ctx, request, at, *, home=HOME):
    key = digest([_identity(ctx, request), ctx["grant"]["version"]])
    path = Proofs(home).path("attempts", key)
    if path.is_file():
        record = read(path)
        check(record["key"] == key and record["reason"] != "OBSERVED"
              and type(record["attempts"]) is int and 1 <= record["attempts"] <= 2
              and stamp(record["attempted_at"]) <= stamp(at), "VERSION_CHANGED")
        if (record["attempts"] >= 2 or not record["retry_at"]
                or stamp(at) < stamp(record["retry_at"])):
            raise Deferred(record)
