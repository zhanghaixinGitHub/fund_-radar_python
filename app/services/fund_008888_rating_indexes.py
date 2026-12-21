"""008888 的 2026-11 月评。五条同类指数只作价格组件，不能抵作合同基准。"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from time import monotonic

import httpx

from app.core.config import get_settings
from app.integrations.source_request_budget import wait_for_tushare_slot
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as docs
from app.services import fund_exposure_quotes as quotes
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_quotes import _owner
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import blob, now, read
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_f03_sources import _reason
from app.services.fund_ready_account import _session
from app.services.fund_ready_index_window import ERRORS, attempt, query_lock
from app.services.fund_ready_sources_receipts import (
    DEFAULT_DIRECTORY,
    TS,
    URL,
    Proofs,
    check,
    path_for,
    permission,
    receipt,
    registry,
)
from app.services.fund_stage4_rating_access import _unique
from app.services.material_content import location_exists
from app.services.material_file_access import original_bytes
from app.services.simulation_recovery import check_storage

SECTION = "peer-index"
CODE = history.CODE
BASIC, DAILY = "index_basic", "index_daily"
# 仅为目录查询候选。逐一核对 12 份联接 C 类目录中的基准全称和供应商目录后才取价。
# 国证 980017 沿用本基金独立验权的 726 日原件，不走本入口。
EXPECTED = {
    "000685.SH": ("SSE", "上证科创板芯片指数", ("017470", "017560")),
    "931743.CSI": ("CSI", "中证半导体材料设备主题指数", ("019633",)),
    "990001.CSI": ("CSI", "中华交易服务半导体芯片行业指数", ("008282",)),
    "H30007.CSI": ("CSI", "中证芯片产业指数", ("012553", "013446", "014777", "018412")),
    "H30184.CSI": ("CSI", "中证全指半导体产品与设备指数", ("007301",)),
}
LIMIT = 128 * 1024


def _query(symbol, api):
    check(symbol in EXPECTED and api in (BASIC, DAILY), "WRONG_BASIS")
    if api == BASIC:
        return dict(api=api, params=dict(ts_code=symbol, market=EXPECTED[symbol][0]),
                    fields=["ts_code", "name", "fullname", "market"])
    return dict(api=api, params=dict(ts_code=symbol, start_date="20231130", end_date="20261130"),
                fields=["ts_code", "trade_date", "close"])


def _parse(symbol, api, raw, days):
    check(0 < len(raw) <= LIMIT, "TRUNCATED")
    doc = json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal)
    check(type(doc["code"]) is int and doc["code"] == 0, "PROVIDER_REJECTED")
    data = doc["data"]
    rows = data["items"]
    check(data["has_more"] is False and data["fields"] == _query(symbol, api)["fields"]
          and isinstance(rows, list), "TRUNCATED")
    check(rows, "EMPTY")
    if api == BASIC:
        market, name, _ = EXPECTED[symbol]
        check(len(rows) == 1 and isinstance(rows[0], list) and len(rows[0]) == 4, "AMBIGUOUS")
        code, short, full, source = rows[0]
        check(code == symbol and isinstance(short, str) and short.strip()
              and full == name and source == market, "WRONG_BASIS")
        return
    check(len(rows) == len(days), "TRUNCATED")
    dates = set()
    for row in rows:
        check(isinstance(row, list) and len(row) == 3 and row[0] == symbol, "WRONG_BASIS")
        day, close = row[1:]
        check(isinstance(day, str) and day not in dates and type(close) in (int, Decimal)
              and Decimal(close).is_finite() and close > 0, "CONFLICT")
        dates.add(day)
    check(sorted(dates) == [d.replace("-", "") for d in days], "WRONG_BASIS")


def _grant(session, at):
    conn = session.connection()
    grant = permission(conn, at)
    check({BASIC, DAILY} <= set(registry(conn)["authorized_api_names"]), "NO_PERMISSION")
    return grant


def _context(session, owner, at):
    check(history.OBSERVATION <= at < history.NEXT_MONTH and at <= now(), "LATE")
    grant = _grant(session, at)
    docs._cohort(at)
    fund_grant = history._grant_info(session)
    classes, _, proof = docs._replay(fund_grant, docs._binding(fund_grant, owner), at)
    check(sorted([s.split(".")[0] for s in EXPECTED] + ["980017"]) == list(docs.INDEXES)
          and sorted([c for _, _, group in EXPECTED.values() for c in group] + list(docs.exposure.PAIRS))
          == list(docs.GROUP) and set(classes) == set(docs.GROUP)
          and all(docs._identity(c, classes[c]) for c in docs.GROUP)
          and all(docs._THEMES[c] + "指数" == name for _, name, group in EXPECTED.values() for c in group),
          "WRONG_BASIS")
    return dict(owner_hash=owner, fund_code=CODE, share="C", purpose="RATING", field="peer_benchmarks",
                as_of=history.AS_OF, frozen=docs.exposure.MONTHLY, catalog=digest(proof), source=TS,
                grant=grant, url=URL, method="POST", basis="PRICE_COMPONENT_ONLY")


def _binding(context, symbol, api, identity):
    market, name, peers = EXPECTED[symbol]
    return dict(**context, query=_query(symbol, api), market=market, name=name, peers=list(peers),
                identity=identity)


def _packet(proofs, binding, cutoff):
    path = proofs.path(SECTION, digest(binding))
    check(location_exists(path), "NOT_COLLECTED")
    evidence = read(path)
    check(evidence["binding"] == binding, "VERSION_CHANGED")
    item = evidence["item"]
    query = binding["query"]
    grant = binding["grant"]
    check(all(item[k] == v for k, v in query.items()) and item["file"] == f"raw/{item['sha256']}.json",
          "WRONG_BASIS")
    seen = datetime.fromisoformat(item["received_at"])
    check(grant["valid_from"] <= stamp(evidence["started_at"]) <= stamp(seen)
          <= stamp(evidence["checked_at"]) <= stamp(cutoff) <= stamp(now()), "LATE")
    check(stamp(now()) < min(stamp(item["expires_at"]), stamp(seen + timedelta(days=grant["retention"]))),
          "EXPIRED")
    if query["api"] == DAILY:
        check(receipt(digest(item)) == item, "VERSION_CHANGED")
    raw = original_bytes(path_for(item["sha256"]), expected_hash=item["sha256"])
    check(sha256(raw).hexdigest() == item["sha256"], "VERSION_CHANGED")
    return raw, dict(proof=digest(evidence), reference=digest(binding), original=item["sha256"],
                     received_at=item["received_at"], bytes=len(raw))


def _read(proofs, binding, cutoff, days):
    query = binding["query"]
    raw, info = _packet(proofs, binding, cutoff)
    _parse(query["params"]["ts_code"], query["api"], raw, days)
    return info


def _summary(proofs, context, cutoff, days):
    rows = {}
    for symbol, (_, name, _) in EXPECTED.items():
        row = rows[symbol] = dict(name=name)
        try:
            basic = _binding(context, symbol, BASIC, None)
            row["identity"] = _read(proofs, basic, cutoff, days)
            binding = _binding(context, symbol, DAILY, row["identity"]["proof"])
            row["prices"] = _read(proofs, binding, cutoff, days)
            check(stamp(row["identity"]["received_at"]) <= stamp(row["prices"]["received_at"]), "LATE")
            row.update(status="PRICE_VERIFIED", sessions=len(days))
        except ERRORS as exc:
            row["status"] = _reason(exc)
    return dict(basis=context["basis"], as_of=history.AS_OF, calendar=digest(days), catalog=context["catalog"],
                grant=context["grant"]["version"], rows=rows, composite_verified=False,
                price_series=sum(r["status"] == "PRICE_VERIFIED" for r in rows.values()))


def apply_existing(session, scope, cutoff, dates, available):
    """只追加已收价格组件复核结果。现金项、组合日序列和排名仍由后续独立验收。"""
    checks = available.get("_rating_checks", {})
    parent = checks.get("peer_benchmarks", {})
    parent.pop("index_components", None)
    if (scope.fund_code != CODE or parent.get("source") != "CHIP_DISCLOSURE"
            or parent.get("status") != "REVIEW_REQUIRED" or parent.get("references") != docs.exposure.MONTHLY
            or checks.get("theme_group", {}).get("status") != "CHECKED"
            or not dates or dates[-1] != history.AS_OF):
        return
    try:
        days = history._calendar()
        check([d for d in dates if d >= history.START] == days and scope.owner_hash == _owner()
              and stamp(scope.cutoff) == stamp(cutoff), "DENIED")
        context = _context(session, scope.owner_hash, cutoff)
        check(checks["theme_group"].get("receipt") == context["catalog"], "VERSION_CHANGED")
        summary = _summary(Proofs(DEFAULT_DIRECTORY), context, cutoff, days)
        if any("identity" in r for r in summary["rows"].values()):
            parent["index_components"] = summary
    except (SourceIssue, *ERRORS):
        return


def _basic(client, query, config, grant):
    token = config.tushare_token.get_secret_value()
    payload = dict(api_name=BASIC, token=token, params=query["params"], fields=",".join(query["fields"]))
    with client.stream("POST", URL, json=payload) as response:
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes():
            raw.extend(chunk)
            check(len(raw) <= LIMIT, "TRUNCATED")
    seen = now()
    check(token.encode() not in raw, "DENIED")
    doc = json.loads(raw, object_pairs_hook=_unique)
    check(type(doc["code"]) is int and doc["code"] == 0, "PROVIDER_REJECTED")
    key, filename = blob(bytes(raw), "json")
    return dict(**query, sha256=key, file=filename, received_at=seen.isoformat(),
                expires_at=(seen + timedelta(days=grant["retention"])).isoformat())


def _verify(context):
    with _session() as session:
        check(_grant(session, now()) == context["grant"] and _owner() == context["owner_hash"], "DENIED")


def _lookup(context, market):
    # 目录只支持以简称查名。精确查原指数号后再按完整中文名排除重名及异市同号。
    check(market in ("CSI", "SSE", "SZSE"), "WRONG_BASIS")
    key = "990001.CSI"
    binding = _binding(context, key, BASIC, None)
    binding["query"]["params"] = dict(symbol="990001", market=market)
    return dict(binding, market=market, discovery_only=True)


def _matches(raw, binding):
    body = json.loads(raw, object_pairs_hook=_unique)
    check(type(body["code"]) is int and body["code"] == 0, "PROVIDER_REJECTED")
    data = body["data"]
    check(data["fields"] == binding["query"]["fields"] and data["has_more"] is False
          and isinstance(data["items"], list) and len(data["items"]) <= 8, "TRUNCATED")
    matches = []
    for row in data["items"]:
        check(isinstance(row, list) and len(row) == 4 and row[0].split(".")[0] == "990001"
              and row[3] == binding["market"], "WRONG_BASIS")
        if row[2] == binding["name"] and isinstance(row[1], str) and row[1].strip():
            matches.append(row[0])
    return matches


def discover_990001():
    """只在精确供应商代码查无结果时显式核对三个市场，不新增候选、不据此直接发起日线请求。"""
    check_storage()
    with _session() as session:
        context = _context(session, _owner(), now())
    proofs = Proofs(DEFAULT_DIRECTORY)
    original = _binding(context, "990001.CSI", BASIC, None)
    raw, _ = _packet(proofs, original, now())
    check(not _matches(raw, original) and json.loads(raw)["data"]["items"] == [], "WRONG_BASIS")
    config = get_settings()
    check(config.tushare_api_url == URL and config.tushare_token.get_secret_value().strip(), "NO_PERMISSION")
    grant = context["grant"]
    deadline = monotonic() + 30
    results, requests = {}, 0

    def fetch(binding):
        nonlocal requests
        wait_for_tushare_slot(min(45, grant["rate"]))
        _verify(context)
        started = now()
        check(monotonic() < deadline and started < history.NEXT_MONTH, "LATE")
        requests += 1
        item = _basic(client, binding["query"], config, grant)
        _verify(context)
        proofs.put(SECTION, dict(binding=binding, item=item, started_at=started.isoformat(),
                                 checked_at=now().isoformat()), key=digest(binding))
        return item

    with httpx.Client(timeout=httpx.Timeout(6, connect=3), follow_redirects=False) as client:
        for market in ("CSI", "SSE", "SZSE"):
            binding = _lookup(context, market)
            with query_lock(proofs, binding["query"]):
                if not location_exists(proofs.path(SECTION, digest(binding))):
                    attempt(proofs, binding["query"], grant, history.NEXT_MONTH, now,
                            lambda binding=binding: fetch(binding))
                raw, record = _packet(proofs, binding, now())
                matches = _matches(raw, binding)
                results[market] = dict(**record, matches=matches, rows=len(json.loads(raw)["data"]["items"]))
    check_storage()
    return dict(network_requests=requests, results=results)


def acquire():
    """显式取件。最多五次目录、五次历史请求，不发布、不回填。"""
    check_storage()
    start = now()
    deadline = monotonic() + 45
    with _session() as session:
        context = _context(session, _owner(), start)
    days = history._calendar()
    config = get_settings()
    check(config.tushare_api_url == URL and config.tushare_token.get_secret_value().strip(), "NO_PERMISSION")
    proofs = Proofs(DEFAULT_DIRECTORY)
    grant = context["grant"]
    provider = quotes.Provider()
    check(provider.source["retention_days"] == grant["retention"]
          and provider.source["rate_limit_per_minute"] == grant["rate"], "DENIED")
    provider.limit = min(provider.limit, len(EXPECTED))
    catalogs = 0
    issues = {}

    def collect(binding):
        nonlocal catalogs
        q = binding["query"]
        if q["api"] == DAILY:
            check(not location_exists(quotes.ROOT / "quote-receipts" / (digest(q) + ".json")), "REVISION_PENDING")
        wait_for_tushare_slot(min(45, grant["rate"]))
        _verify(context)
        started = now()
        check(monotonic() < deadline and started < history.NEXT_MONTH, "LATE")
        if q["api"] == BASIC:
            catalogs += 1
            item = _basic(client, q, config, grant)
        else:
            before = provider.count
            _, item = provider.query(**q)
            check(provider.count == before + 1, "REVISION_PENDING")
        _verify(context)
        check(stamp(started) <= stamp(item["received_at"]) <= stamp(now()), "LATE")
        proofs.put(SECTION, dict(binding=binding, item=item, started_at=started.isoformat(),
                                 checked_at=now().isoformat()), key=digest(binding))
        return item

    with httpx.Client(timeout=httpx.Timeout(6, connect=3), follow_redirects=False) as client:
        for symbol in EXPECTED:
            identity = None
            try:
                for api in (BASIC, DAILY):
                    check(monotonic() < deadline, "LATE")
                    binding = _binding(context, symbol, api, identity)
                    with query_lock(proofs, binding["query"]):
                        if not location_exists(proofs.path(SECTION, digest(binding))):
                            attempt(proofs, binding["query"], grant, history.NEXT_MONTH, now,
                                    lambda binding=binding: collect(binding))
                        identity = _read(proofs, binding, now(), days)["proof"]
            except ERRORS as exc:
                issues[symbol] = _reason(exc)
                if issues[symbol] not in {"EMPTY", "WRONG_BASIS", "AMBIGUOUS", "TRUNCATED", "REVISION_PENDING"}:
                    break
    _verify(context)
    check_storage()
    return dict(network_requests=catalogs + provider.count, catalog_requests=catalogs, daily_requests=provider.count,
                issues=issues, production_writes=0, published=False, components=_summary(proofs, context, now(), days))
