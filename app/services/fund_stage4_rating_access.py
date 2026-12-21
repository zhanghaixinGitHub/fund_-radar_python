"""只读评分用的原始观察。权限逐用途核对，利率原件按网址和版本共用。"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256

from sqlalchemy import select

from app.models.fund import SourceRegistry
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_account_chip import OFFICIAL, official_values
from app.services.fund_stage4_rating import CUTOVER, basis
from app.services.original_downloads import lookup_original

LIMIT = 2 * 1024 * 1024
RESOURCES = {
    "official_benchmark": ("CHINAAMC", "yjzoust_all", "fund:008888", "OFFICIAL_COMPOSITE"),
    "cash_rate": ("PBC", "deposit-rates", "CNY", "CNY_DEMAND_AFTER_TAX"),
    "term_deposit_after_tax": ("PBC", "deposit-rates", "CNY", "CNY_TERM_1Y_AFTER_TAX"),
}


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("RATING_DUPLICATE_FIELD")
    return dict(pairs)


def _access(row, scope, field, days, cutoff, current):
    provider, resource, entity, kind = RESOURCES[field]
    try:
        grant = json.loads(row["license_scope"], object_pairs_hook=_unique)
        rule = dict(fund_code=scope.fund_code, purpose="RATING", resource=resource,
                    entity=entity, market="CN", field=field, basis=kind)
        start = stamp(grant["valid_from"])
        if (row["source_code"] == provider and row["enabled"] is True
                and isinstance(row["authorized_api_names"], list) and resource in row["authorized_api_names"]
                and row["retention_days"] > 0 and row["rate_limit_per_minute"] > 0
                and grant["use"] == "AUTHORIZED_RESEARCH_REPLAY" and grant["store_original"] is True
                and grant["recheck"] is True and grant["owner_hash"] == scope.owner_hash
                and isinstance(grant["permissions"], list) and rule in grant["permissions"]
                and stamp(row["authorization_verified_at"]) <= start <= stamp(cutoff) <= stamp(current)
                and stamp(current) < stamp(grant["expires_at"])):
            periods = [d for d in days if grant["period_from"] <= d <= grant["period_through"]]
            if periods:
                return start, periods
    except (ValueError, TypeError, KeyError):
        return None
    return None


def _read(url, suffix, start, cutoff, current, retention):
    found = lookup_original(url, suffix, LIMIT)
    if not found:
        raise Unavailable("EMPTY")
    raw, meta = found
    received = datetime.fromisoformat(stamp(meta["received_at"]))
    if not start <= stamp(received) <= stamp(cutoff):
        raise Unavailable("LATE")
    if received + timedelta(days=retention) <= current:
        raise Unavailable("EXPIRED")
    if not 0 < len(raw) == meta["byte_count"] <= LIMIT or sha256(raw).hexdigest() != meta["sha256"]:
        raise Unavailable("VERSION_CHANGED")
    return raw, meta["sha256"]


def _existing(session, scope, field, days, cutoff, available):
    from app.services.fund_stage3_terms import PBC, rates

    provider = RESOURCES[field][0]
    row = session.execute(select(SourceRegistry.__table__).where(
        SourceRegistry.source_code == provider)).mappings().first()
    current = now()
    access = _access(row, scope, field, days, cutoff, current)
    if not access:
        return dict(status="NO_PERMISSION")
    start, periods = access
    args = start, cutoff, current, row["retention_days"]
    if field == "official_benchmark":
        raw, version = _read(OFFICIAL, "json", *args)
        series = official_values(json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique))
        old = available.get("_observations", {}).get(field)
        if old and (not set(old["dates"]) <= set(series) or
                    digest([[d, str(series[d].normalize())] for d in old["dates"]]) != old["levels"]):
            return dict(status="CONFLICT")
        available[field] = [d for d in periods if d in series]
        if old:
            old["dates"] = sorted(set(old["dates"]) - set(available[field]))
            if not old["dates"]:
                del available["_observations"][field]
        return dict(status="CHECKED", dates=len(available[field]), original=version)
    # 同一对公开原件可以共用。原文中的挂牌年利率从不直接充当管理人税后日计提序列。
    table, version = _read(PBC + "2968995/index.html", "html", *args)
    directory, listing = _read(PBC + "index.html", "html", *args)
    from bs4 import BeautifulSoup

    rates(*(BeautifulSoup(raw.decode("utf-8"), "html.parser").get_text("\n", strip=True)
            for raw in (table, directory)))
    return dict(status="TAX_AND_CONTRACT_REQUIRED", original=version, listing=listing,
                authorized_dates=len(periods))


def _levels(session, scope, dates, cutoff, available):
    from app.services.fund_ready_sources import ReadySources

    sources = ReadySources(session.connection(), budget=lambda: None)
    checked, held, versions, reasons = [], [], [], set()
    for day in dates:
        try:
            found = sources.cached("000171.SH", day, cutoff=cutoff)
            if not found:
                continue
            item = found[1]
            result = sources.precision(item, cutoff, owner_hash=scope.owner_hash)
            if result["status"] == "MATCH":
                checked.append(day)
            else:
                held.append(day)
                versions.append(digest(item))
                reasons.add(result["status"])
        except Unavailable as exc:
            if str(exc) in {"DENIED", "NO_PERMISSION"}:
                break
    if checked:
        available["equity_index"] = checked
    if held:
        available.setdefault("_observations", {})["equity_index"] = dict(
            dates=held, originals=versions, reason=",".join(sorted(reasons)))


def existing(session, scope, cutoff, dates, available):
    code = scope.fund_code
    first_month = str(int(dates[-1][:4]) - 3) + dates[-1][4:7]
    baseline = max((d for d in dates if d.startswith(first_month)), default=dates[0])
    days = [d for d in dates if d >= baseline]
    if code == "002112":
        levels = basis(code, days)[0]["equity_index"]
        if levels:
            _levels(session, scope, levels, cutoff, available)
        fields = {"term_deposit_after_tax": [d for d in days if d < CUTOVER]}
    else:
        fields = {"cash_rate": days}
        if code == "008888":
            fields["official_benchmark"] = days
    for field, target in fields.items():
        if target:
            try:
                outcome = _existing(session, scope, field, target, cutoff, available)
            except Unavailable as exc:
                outcome = dict(status=str(exc))
            except (ValueError, TypeError, KeyError, ArithmeticError):
                outcome = dict(status="VERSION_REVIEW")
            available.setdefault("_rating_checks", {})[field] = outcome
    if code == "008888":
        # 只复核留存的当次授权及原件。旧查询和官网组合基准仍各自验权。
        from app.services import fund_008888_benchmark, fund_008888_exposure, fund_008888_history

        for component in (fund_008888_benchmark, fund_008888_history, fund_008888_exposure):
            component.apply_existing(session, scope, cutoff, dates, available)
        from app.services import fund_008888_rating_documents, fund_008888_rating_indexes, fund_008888_rating_series
        from app.services.fund_008888_rating_review import SINCE

        # 旧轮按冻结的版本核验。只读月评使用自己收取的回执，不能借用模拟账户结算证明。
        if SINCE <= cutoff <= now() and stamp(scope.cutoff) == stamp(cutoff):
            available["_chip_review"] = "RATING_REVIEW_V1"
            for component in (fund_008888_rating_documents, fund_008888_rating_indexes, fund_008888_rating_series):
                component.apply_existing(session, scope, cutoff, dates, available)
            from app.services import fund_rating_adjusted_return as returns
            from app.services import fund_rating_price_metrics as prices

            if returns.SINCE <= cutoff < fund_008888_history.NEXT_MONTH:
                returns.apply_existing(session, scope, cutoff, dates, available)
                if (dates[-1] == fund_008888_history.AS_OF
                        and scope.owner_hash == digest(fund_008888_history.owner_id())
                        and available.get("theme_group") is True):
                    try:
                        available["_rating_checks"]["price_metrics"] = prices.brief(prices.review(cutoff))
                    except (Unavailable, ValueError, TypeError, KeyError, ArithmeticError, FileNotFoundError):
                        available["_rating_checks"]["price_metrics"] = dict(status="REVIEW_REQUIRED")
            from app.services.fund_008888_daily_scope import FIRST

            if FIRST <= cutoff < fund_008888_history.NEXT_MONTH and dates[-1] == fund_008888_history.AS_OF:
                from app.services import fund_008888_formal_benchmarks, fund_008888_formal_documents

                for component in (fund_008888_formal_documents, fund_008888_formal_benchmarks):
                    component.apply_existing(session, scope, cutoff, dates, available)
