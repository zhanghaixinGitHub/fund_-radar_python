"""008888 C 的 2026-11 月评基准。默认只读，单次核版只为以后截点留证。"""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import httpx

from app.commands.fund_daily_source_audit import _review
from app.core.config import get_settings
from app.integrations.source_request_budget import wait_for_tushare_slot
from app.services import fund_exposure_quotes as quotes
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_sources import _reason
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_source import RawArchive
from app.services.fund_ready_account import _session
from app.services.fund_ready_account_chip import CODE, OFFICIAL, _official
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_index_window import query_lock, source_request
from app.services.fund_ready_sources_receipts import (
    DEFAULT_DIRECTORY,
    TS,
    URL,
    Proofs,
    check,
    path_for,
    permission,
    receipt,
)
from app.services.fund_stage4_rating_access import _existing, _unique
from app.services.material_content import location_exists
from app.services.material_file_access import original_bytes
from app.services.prediction_trial_v2 import storage_check

FIRST, END = "2023-11-30", "2026-11-30"
INDEX = "90900d0ee20346bb63c16df2b969d20ea3e749e13ed12ed046b49220265cfa41"
ISSUER = "3e6441158032c224470f21cab63921c94b4ced74162105b30b55abbc66c6eed3"
PREVIOUS = "788e4b5b226e91520a399d9b0e5e4e26d46910fa1ef75b1928cdeef4361b81f7"
QUERY = dict(api="index_daily", params=dict(ts_code="980017.SZ", start_date="20231130", end_date="20261130"),
             fields=["ts_code", "trade_date", "close"])
SECTION = "rating-980017"
INVALID = (ValueError, LookupError, TypeError, ArithmeticError, AttributeError, FileNotFoundError)


def _days():
    days = [str(day) for day in calendar()[0] if FIRST <= str(day) <= END]
    check(len(days) == 726 and days[0] == FIRST and days[-1] == END and days == sorted(set(days)), "WRONG_BASIS")
    return days


def _series(raw, days):
    check(0 < len(raw) <= 128 * 1024, "TRUNCATED")
    doc = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)
    check(type(doc["code"]) is int and doc["code"] == 0, "PROVIDER_REJECTED")
    data = doc["data"]
    check(data["fields"] == QUERY["fields"] and data["has_more"] is False and isinstance(data["items"], list)
          and len(data["items"]) == len(days), "TRUNCATED")
    levels = {}
    for item in data["items"]:
        check(isinstance(item, list) and len(item) == 3 and item[0] == QUERY["params"]["ts_code"], "WRONG_BASIS")
        day = date.fromisoformat(item[1]).isoformat()
        close = Decimal(str(item[2]))
        check(day not in levels and close.is_finite() and close > 0, "CONFLICT")
        levels[day] = close
    check(sorted(levels) == days, "WRONG_BASIS")
    return levels


def _history(days):
    inputs = _review(CODE)
    perf = inputs["performance"]
    check((perf["fund_code"], perf["share_class"], perf["as_of_date"]) == (CODE, "C", END)
          and perf["index_ref"] == INDEX and perf["official_benchmark_ref"] == ISSUER, "WRONG_SHARE")
    refs = {k: inputs["sources"][k] for k in (INDEX, ISSUER, PREVIOUS)}
    check(all(perf["sources"][k] == refs[k] for k in (INDEX, ISSUER)), "VERSION_CHANGED")
    old = RawArchive(dict(perf, sources=refs), archive_root())
    ts, issuer = old.original(INDEX), old.original(ISSUER)
    check(ts["params"] == ts["params_without_credentials"] == QUERY["params"] and ts["api_name"] == QUERY["api"]
          and ts["url"] == URL and ts["source_code"] == TS and ts["method"] == "POST"
          and issuer["method"] == "GET" and issuer["params"] == issuer["params_without_credentials"] == {},
          "WRONG_BASIS")
    for k in (INDEX, ISSUER):
        check(refs[k]["http_status"] == 200 and refs[k]["bytes"] == len(old.raw[k])
              and sha256(old.raw[k]).hexdigest() == k and stamp(refs[k]["acquired_at"]) <= stamp(now()),
              "VERSION_CHANGED")
    series, previous = _official(old, ISSUER), _official(old, PREVIOUS)
    check(all(series.get(d) == v for d, v in previous.items()), "CONFLICT")
    return refs, series, previous, _series(old.raw[INDEX], days)


def _identity(owner, grant):
    return dict(fund=CODE, share="C", purpose="RATING", owner_hash=owner, query=QUERY, source=TS,
                grant=grant, prior=INDEX, as_of=END)


def _proof(owner, grant, cutoff, days, levels):
    proofs = Proofs(DEFAULT_DIRECTORY)
    binding = _identity(owner, grant)
    path = proofs.path(SECTION, digest(binding))
    if not location_exists(path):
        return dict(status="CURRENT_PROOF_MISSING")
    proof = read(path)
    check(proof["binding"] == binding, "DENIED")
    item = receipt(proof["receipt"])
    check(all(item[k] == v for k, v in QUERY.items()) and item["file"] == f"raw/{item['sha256']}.json",
          "WRONG_BASIS")
    received = datetime.fromisoformat(item["received_at"])
    expires = min(stamp(item["expires_at"]), stamp(received + timedelta(days=grant["retention"])))
    check(grant["valid_from"] <= stamp(proof["started_at"]) <= stamp(received)
          <= stamp(proof["checked_at"]) <= stamp(cutoff), "LATE")
    check(max(stamp(cutoff), stamp(now())) < expires, "EXPIRED")
    raw = original_bytes(path_for(item["sha256"]), expected_hash=item["sha256"])
    check(sha256(raw).hexdigest() == item["sha256"] == proof["sha256"], "VERSION_CHANGED")
    values = _series(raw, days)
    conflict = [day for day in days if values[day] != levels[day]]
    return dict(status="CONFLICT" if conflict else "CHECKED", original=item["sha256"], receipt=proof["receipt"],
                original_bytes=len(raw), started_at=proof["started_at"],
                proof=digest(proof), received_at=item["received_at"], checked_at=proof["checked_at"],
                expires_at=expires, conflicting_dates=conflict[:8], conflicts=len(conflict))


def _current():
    with _session() as session:
        return permission(session.connection(), now())


def _fetch(proofs, owner, grant, provider):
    # 与正式入口共用供应商预算。旧缓存没有当次验权记录时，不给它追加签名。
    wait_for_tushare_slot(min(grant["rate"], 45))
    check(_current() == grant and digest(owner_id()) == owner, "DENIED")
    started = now()
    _, item = provider.query(**QUERY)
    check(provider.count == 1 and stamp(started) <= stamp(item["received_at"]), "LATE")
    check(_current() == grant and digest(owner_id()) == owner, "DENIED")
    check(receipt(digest(item)) == item and all(item[k] == v for k, v in QUERY.items()), "VERSION_CHANGED")
    binding = _identity(owner, grant)
    proofs.put(SECTION, dict(binding=binding, receipt=digest(item), sha256=item["sha256"],
                             started_at=started.isoformat(), checked_at=now().isoformat()), key=digest(binding))


def apply_existing(session, scope, cutoff, dates, available):
    """月评只能用本月的独立新证据。旧查询只用于按原交易日逐一核对收盘。"""
    held = available.get("_observations", {}).get("index_980017")
    if scope.fund_code != CODE or not held or held.get("originals") != [INDEX] or dates[-1:] != [END]:
        return
    try:
        days = _days()
        check([d for d in dates if d >= FIRST] == held["dates"] == days, "WRONG_BASIS")
        check(scope.owner_hash == digest(owner_id()) and stamp(scope.cutoff) == stamp(cutoff), "DENIED")
        grant = permission(session.connection(), cutoff)
        binding = _identity(scope.owner_hash, grant)
        if not location_exists(Proofs(DEFAULT_DIRECTORY).path(SECTION, digest(binding))):
            return
        result = _proof(scope.owner_hash, grant, cutoff, days, _history(days)[3])
        if result["status"] == "CHECKED":
            available["index_980017"] = days
            del available["_observations"]["index_980017"]
    except INVALID as exc:
        result = dict(status=_reason(exc))
    available.setdefault("_rating_checks", {})["index_980017"] = result


def run():
    """只读复核。可用日数独立于历史上曾经见过的观察日数。"""
    days = _days()
    refs, series, previous, levels = _history(days)
    owner = digest(owner_id())
    instant = now()
    scope = SimpleNamespace(fund_code=CODE, owner_hash=owner)
    seen = [d for d in days if d in series]
    observed = dict(dates=seen, levels=digest([[d, str(series[d].normalize())] for d in seen]))
    available = {"_observations": {"official_benchmark": observed}}
    with _session() as session:
        try:
            issuer = _existing(session, scope, "official_benchmark", days, instant, available)
        except INVALID as exc:
            issuer = dict(status=_reason(exc))
        grant = None
        try:
            grant = permission(session.connection(), instant)
            index = _proof(owner, grant, instant, days, levels)
        except INVALID as exc:
            index = dict(status=_reason(exc))
    useful = available.get("official_benchmark", [])
    observed_days = set(seen) | set(useful)
    issuer_ok, index_ok = issuer["status"] == "CHECKED", index["status"] == "CHECKED"
    official = dict(source=OFFICIAL, version=ISSUER, received_at=refs[ISSUER]["acquired_at"],
                    previous_version=PREVIOUS, previous_overlap=len(set(previous) & set(days)),
                    latest_observed=max(observed_days), observed=len(observed_days),
                    missing_dates=[d for d in days if d not in observed_days], usable=len(useful),
                    rights="VERIFIED_PERIODS" if issuer_ok else "UNPROVEN", reason=issuer["status"],
                    next="核华夏 yjzoust_all 的本机留存及回放许可，按原日期复核 C 类组合基准原件及所有重叠值。")
    history = dict(source="980017.SZ", version=INDEX, received_at=refs[INDEX]["acquired_at"],
                   current_version=index.get("original"), current_received_at=index.get("received_at"),
                   historical_rights="UNPROVEN", observed=len(levels), missing_dates=[],
                   rights="CURRENT_ONLY" if grant else "UNPROVEN", grant=grant and grant["version"],
                   valid_from=grant and grant["valid_from"], usable=len(days) if index_ok else 0,
                   reason=index["status"], next="沿用现行独立回执，截点和许可每轮重核。" if index_ok
                   else "核现行同参数原件及实收时点，旧权限需另找当时的同版证明。")
    return dict(fund_code=CODE, as_of=END, sessions=len(days), official=official, index=history,
                checks=dict(index=index, official=issuer, calendar=digest(days)), ready=index_ok and useful == days,
                network_requests=0, production_writes=0)


def acquire():
    """显式一次。锁内再做查重，既无同版回执也无历史请求缓存时才请求。"""
    initial = run()
    if initial["index"]["reason"] != "CURRENT_PROOF_MISSING":
        return initial
    storage_check((now() - timedelta(minutes=15)).isoformat())
    proofs = Proofs(DEFAULT_DIRECTORY)
    provider = None
    try:
        with query_lock(proofs, QUERY):
            owner, grant = digest(owner_id()), _current()
            check(grant["version"] == initial["index"]["grant"], "DENIED")
            binding = _identity(owner, grant)
            if location_exists(proofs.path(SECTION, digest(binding))):
                return run()
            check(not location_exists(quotes.ROOT / "quote-receipts" / (digest(QUERY) + ".json")), "REVISION_PENDING")
            cfg = get_settings()
            check(cfg.tushare_api_url == URL and cfg.tushare_token.get_secret_value().strip(), "NO_PERMISSION")
            check(location_exists(quotes.ROOT / "plan.json"), "UNVERIFIED")
            provider = quotes.Provider()
            check(provider.limit > 0 and provider.source["rate_limit_per_minute"] == grant["rate"]
                  and provider.source["retention_days"] == grant["retention"], "DENIED")
            provider.limit = 1
            source_request(proofs, grant, now, lambda: _fetch(proofs, owner, grant, provider))
    except (ValueError, httpx.HTTPError, RuntimeError, TimeoutError) as exc:
        initial["acquisition"] = _reason(exc)
        initial["network_requests"] = provider.count if provider else 0
        return initial
    result = run()
    result.update(network_requests=provider.count, acquisition=result["index"]["reason"])
    return result
