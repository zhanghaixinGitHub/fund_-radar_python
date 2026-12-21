"""复核 2026-12-17 三基金预检的来源、有效期和缺日。只读本地，标准输出不含账号或授权正文。"""

import json
from datetime import date, datetime
from hashlib import sha256

from sqlalchemy import select

from app.db.session import get_nav_sample_storage_engine
from app.models.fund import SourceRegistry
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_rating import plan_rating
from app.services.fund_f03_sources import Unavailable
from app.services.fund_pilot_analysis import exposure
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_source import RawArchive
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_overseas import DOMAIN, overseas_tasks
from app.services.fund_ready_overseas_access import registry_coverage
from app.services.fund_ready_overseas_sources import identity
from app.services.fund_ready_sources import ReadySources
from app.services.fund_ready_sources_receipts import permission, required_session

LOCAL = PROJECT / ".local-runs"
BASELINE = LOCAL / "daily-recovery/reports/2026-12-17/ready-preflight.json"
EXPECTED = "28beefb6874d1e126eac1886f7ef43eeefafa853e51f36f4cd38709203be427d"
EFFECTIVE = "2026-11-30"
TREASURY = "https://home.treasury.gov/"

# 只记录查阅的说明和线索。以下信息不进入来源登记、月评输入和预测。
NOTES = {
    "002112": {
        "announcement": "https://www.howbuy.com/fund/info/dtl/0219125661938.htm",
        "announcement_item": 4,
        "effective_from": EFFECTIVE,
        "review": "核分段合同。旧段核一年期人民币定存基准利率及税后口径。"
                  "新段核中国战略新兴产业成份指数85%、中债综合全价总值15%及前值衔接。"
                  "另核中债内部编号及许可，独立研究对照需求另计。",
    },
    "cash_rate": {
        "008888": "https://www.chinaamc.com/upload/resources/file/2026/03/31/b5d5357b3b144c738421990a60f78eb1.pdf#page=4",
        "017437": "https://www.fsfund.com/fund/017437/fundDetail.shtml",
        "review": "两份披露均用人民币活期税后利率，所占权重分别为5%和10%。"
                  "逐期核发布方、税率、日计提规则和授权后才能复用。不可用美国实际利率代替。",
    },
    "US_REAL_YIELD": {
        "catalog": "https://catalog.data.gov/dataset/daily-treasury-real-yield-curve-rates",
        "catalog_license": "CC0-1.0",
        "feed": TREASURY + "treasury-daily-interest-rate-xml-feed",
        "schedule": TREASURY + "policy-issues/treasury-borrowing/interest-rate-statistics/"
                               "treasury-yield-curve-methodology",
        "review": "美国财政部提供按月查询实际利率的XML接口。核目录与接口同源、使用和留存范围后再登记。"
                  "通常美东18时前可见，冬令时正好是次日北京时间07时，可能延迟。"
                  "须另核当版更新时间、截点前原件实收及截点后查变。",
    },
}


def _pinned(path, expected, limit=32768):
    if path.resolve() != path or not 0 < path.stat().st_size <= limit:
        raise ValueError("SOURCE_AUDIT_PATH")
    raw = path.read_bytes()
    if expected and sha256(raw).hexdigest() != expected:
        raise ValueError("SOURCE_AUDIT_BASELINE_CHANGED")
    return json.loads(raw)


def _history(sessions):
    """按合同切换日分开列示，不把所有旧日期认定为必取的新股债指数。"""
    before = [day for day in sessions if day < EFFECTIVE]
    after = [day for day in sessions if day >= EFFECTIVE]
    return dict(old_basis_days=len(before), new_basis_days=len(after),
                first_new_day=after[0] if after else None,
                previous_session_to_check=before[-1] if before and after else None,
                historical_terms_verified=False)


def _cash(first, second):
    a, b = set(first), set(second)
    return dict(shared_dates=len(a & b), distinct_dates=len(a | b), only_008888=sorted(a - b),
                only_017437=sorted(b - a), reuse_approved=False)


def _mapping(gaps):
    days = set(gaps.get("ndx", [])) | set(gaps.get("cny_fixing", []))
    return dict(weekend_dates=sorted(d for d in days if date.fromisoformat(d).weekday() >= 5),
                review="先核估值日、适用市场与汇率日映射。周末净值记录不能直接当作同日收盘或中间价请求。")


def _review(code):
    review = read(archive_root() / f"pipeline/monthly-input-reviews/2026-11/{code}.json")
    if (review["fund_code"], review["share_class"], review["as_of_date"]) != (code, "C", EFFECTIVE):
        raise ValueError("SOURCE_AUDIT_WRONG_REVIEW")
    return review["r5_inputs"]


def _originals(grant):
    inputs = _review("002112")
    key = inputs["execution_originals"]["contract_ref"]
    ref = inputs["sources"][key]
    old = RawArchive(dict(inputs, sources={key: ref}), archive_root())
    text = "".join(old.body(key).split())
    contract = dict(sha256=key, published_on=ref.get("published_on"),
                    term_found="本基金业绩比较基准：一年期银行定期存款利率（税后）" in text)
    perf = _review("008888")["performance"]
    keys = {key: perf[key] for key in ("index_ref", "official_benchmark_ref")}
    verified = RawArchive(dict(perf, sources={v: perf["sources"][v] for v in keys.values()}), archive_root())
    chip = {}
    for name, key in keys.items():
        ref = verified.sources[key]
        chip[name] = dict(sha256=key, acquired_at=ref["acquired_at"], bytes=len(verified.raw[key]))
    chip["index_acquired_before_current_verification"] = (
        index.stamp(chip["index_ref"]["acquired_at"]) < grant["valid_from"] if grant else None)
    chip["use"] = "须核原收取时许可及现行用途。旧原件覆盖日不等于正式可用日。"
    return {"002112_old_contract": contract, "008888": chip}


def _grant(access, scope, field, period, at):
    provider, resource, url, entity, market, basis, kind = identity(field)
    source = dict(provider=provider, resource=resource, url=url, domain=DOMAIN, domain_key=index.domain_key(DOMAIN))
    fact = dict(field=field, period=period, entity=entity, market=market, basis=basis, kind=kind)
    grant = access.authorize(scope, source, fact, "PREDICTION")
    if not grant:
        return "NO_MATCH"
    try:
        index._check_access(scope, source, fact, grant, "PREDICTION", index.stamp(at))
    except ValueError:
        return "SCOPE_OR_TIME_MISMATCH"
    return "GRANT_ONLY"


def _overseas(sources, scope, at):
    portfolio = exposure(scope.fund_code, datetime.fromisoformat(scope.cutoff))
    tasks = overseas_tasks(scope, portfolio)
    findings = {}
    for task in tasks:
        field, day = task["field"], task["required_date"]
        result = _grant(sources.overseas, scope, field, day, at)
        findings.setdefault(result, {}).setdefault(day, []).append(field)
    return dict(tasks=len(tasks), disclosed=len(portfolio["watch"]), by_grant=findings,
                api_screen=registry_coverage(sources.conn), actual_close_and_publication_verified=False,
                note="净值另核，接口初筛不证明具体日期授权。上述日期均为查证目标。")


def _domestic(sources, funds):
    result = {}
    for code in ("002112", "008888"):
        cutoff = datetime.fromisoformat(funds[code]["cutoff"])
        day = required_session(cutoff)
        for symbol in funds[code]["sources"]["fields"]:
            if symbol in result:
                if result[symbol]["cutoff"] != cutoff.isoformat():
                    raise ValueError("SOURCE_AUDIT_CUTOFF_CHANGED")
                result[symbol]["funds"].append(code)
                continue
            row = result[symbol] = dict(funds=[code], period=day, cutoff=cutoff.isoformat())
            try:
                hit = sources.cached(symbol, day, cutoff=cutoff)
                row["status"] = "PRE_CUTOFF_COPY_ONLY" if hit else "NO_CAPTURE"
                if hit:
                    row.update(received_at=hit[1]["received_at"], sha256=hit[1]["sha256"])
            except Unavailable as exc:
                row["status"] = str(exc)
            except (ValueError, FileNotFoundError, KeyError):
                row["status"] = "UNVERIFIED"
    return result


def _no_fetch():
    raise RuntimeError("SOURCE_AUDIT_NO_FETCH")


def _registrations(conn):
    table = SourceRegistry
    rows = conn.execute(select(table.source_code, table.enabled, table.authorization_verified_at,
                               table.authorized_api_names, table.retention_days)
                        .where(table.source_code.in_([TUSHARE_SOURCE_CODE, "DBFUND_OFFICIAL_NAV"])))
    fields = {"fund_nav", "fund_div", "index_daily", "us_daily", "index_global", "fx_daily"}
    return {name: dict(enabled=enabled, verified_at=index.stamp(verified) if verified else None,
                       relevant_apis=sorted(fields.intersection(apis)) if isinstance(apis, list) else [],
                       retention_days=retention) for name, enabled, verified, apis, retention in rows}


def _old_dividend_observation(code, cutoff, through):
    """仅重算首轮调查的水位观测，不能用它授权预测或证明今天已核分红。"""
    from app.models.fund import SimulationMarketRefresh
    from app.services.direction_1d_protocol import ZONE
    from app.services.fund_f03_nav import _grant
    from app.services.fund_ready_account import _session

    with _session() as session:
        state = session.get(SimulationMarketRefresh, code)
        grant = _grant(session.scalar(select(SourceRegistry).where(SourceRegistry.source_code == TUSHARE_SOURCE_CODE)))
        seen = state.dividends_verified_at if state and state.status == "SUCCEEDED" else None
        return bool(grant and "fund_div" in grant.apis and seen and seen < grant.verified <= cutoff
                    and seen.astimezone(ZONE).date() > through)


def audit():
    funds = _pinned(BASELINE, EXPECTED)["funds"]
    owner = digest(_pinned(LOCAL / "automation-owner/account.json", None, 4096)["owner_user_id"])
    at = now()
    readers = AccountReaders(LOCAL, clock=lambda: at)
    ratings, gaps = {}, {}
    for code, fund in funds.items():
        scope = index.Scope(owner, code, "source-audit-20261217", fund["cutoff"])
        if not fund["account"]["positive"] or not readers.positions(scope)["positive"]:
            raise ValueError("SOURCE_AUDIT_POSITION_CHANGED")
        options = readers.rating_options(scope)
        options.pop("dossier_ref", None)
        plan = plan_rating(code, datetime.fromisoformat(scope.cutoff).date(), **options)
        gaps[code] = dict(plan["missing_dates"])
        if code == "002112" and "term_deposit_after_tax" in plan["dependencies"].get("rating_return", []):
            # 这份命令固定复核 12 月 17 日首次预检。沿用当时独立研究对照的全窗口口径，
            # 当前合同取件另走 plan_rating，不把旧调查的 726 日转成新合同的请求。
            sessions = [d for d in options["sessions"] if plan["month_ends"][0] <= d <= plan["as_of"]]
            gaps[code].pop("term_deposit_after_tax", None)
            for name in ("equity_index", "bond_index"):
                original = set(options["available"].get(name, ()))
                gaps[code][name] = [d for d in sessions if d not in original]
        # 初查只记录水位是否存在。新维护另验当次授权，不改写已保存的初查。
        if ("dividend" in gaps[code] and "dividend" not in fund["account"]["missing_dates"]
                and _old_dividend_observation(code, datetime.fromisoformat(scope.cutoff), date(2026, 11, 30))):
            gaps[code].pop("dividend")
        counts = {field: len(days) for field, days in gaps[code].items()}
        ratings[code] = dict(cutoff=scope.cutoff, missing_days=counts, dates_hash=digest(gaps[code]),
                             matches_preflight_counts=counts == fund["account"]["missing_dates"])
        if code == "002112":
            ratings[code]["contract_review"] = _history([d for d in options["sessions"] if d >= plan["month_ends"][0]])
        if code == "008888":
            ratings[code]["benchmark_dates_to_check"] = gaps[code].get("official_benchmark", [])
            available = options["available"]
            # 原件观测日计入原始覆盖，继续与当前实际许可分开。
            seen = {k: set(v["dates"]) for k, v in available.get("_observations", {}).items()}
            for k, v in available.items():
                if k in ("index_980017", "official_benchmark") or k.startswith("nav:"):
                    seen.setdefault(k, set()).update(v)
            ratings[code]["original_days"] = {k: len(v) for k, v in seen.items()
                                              if k in ("index_980017", "official_benchmark") or k.startswith("nav:")}
        if code == "017437":
            ratings[code]["calendar_review"] = _mapping(gaps[code])
    with get_nav_sample_storage_engine().begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        sources = ReadySources(conn, budget=_no_fetch, clock=lambda: at)
        registrations = _registrations(conn)
        try:
            grant = permission(conn, funds["002112"]["cutoff"])
        except Unavailable:
            grant = None
        domestic = _domestic(sources, funds)
        us = index.Scope(owner, "017437", "source-audit-20261217", funds["017437"]["cutoff"])
        overseas = _overseas(sources, us, at)
    return dict(mode="READ_ONLY_SOURCE_REVIEW", checked_at=at.isoformat(), preflight_sha256=EXPECTED,
                market_requests=0, production_writes=0, production_accepted=0, ratings=ratings,
                registration_screen=registrations, originals=_originals(grant), index_daily=grant,
                domestic=domestic, overseas=overseas,
                cash_rate_review=_cash(*(gaps[c].get("cash_rate", []) for c in ("008888", "017437"))),
                reference_notes_as_of_20261217=NOTES)


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
