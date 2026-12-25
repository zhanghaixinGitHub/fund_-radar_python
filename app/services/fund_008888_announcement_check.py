"""只读重验本批公告及建议。核查做过、正文齐全、已采用是三件不同的事。"""

from datetime import date, datetime, timedelta
from pathlib import Path

from app.services import fund_008888_auto_disclosures as disclosures
from app.services import fund_008888_auto_receipts as receipts
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_daily_scope import CODE, TARGET
from app.services.fund_daily_advice import company_evidence_hash
from app.services.fund_daily_commander import identity
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_daily_quality_readback import _release_id
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

FIELDS = {*disclosures.REPORTS, *disclosures.COMPANIES, "NOTICES"}
INVALID = (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError, FileNotFoundError)


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _time(value):
    instant = datetime.fromisoformat(value) if isinstance(value, str) else value
    _require(isinstance(instant, datetime) and instant.utcoffset() is not None, "TIME")
    return instant.astimezone(ZONE)


def _bound(directory, state, at):
    scope = scope_of(state)
    cutoff = _time(scope.cutoff)
    actual = read(directory / "run.json")
    _require(scope.fund_code == CODE and state["scope_selection"]["ranked"] == [{"fund_code": CODE}]
             and scope_of(actual).keys() == scope.keys() and identity(actual) == identity(state)
             and actual.get(receipts.MARKER) == state.get(receipts.MARKER)
             and cutoff <= _time(state["created_at"]) <= _time(state["checked_at"]) <= at
             and at.date() == cutoff.date(), "BATCH")
    return cutoff


def _replay(directory, state, cutoff):
    """按原票合同重新验正文及查变回执，含只标待核的公司条目。禁止重签和下载。"""
    catalog = read(directory / "supplement-catalog.json")
    ledger = read(directory / "supplement-funds" / f"{CODE}.json")
    _require(all(row[k] == identity(state)[k] for row in (catalog, ledger) for k in ("job_id", "window"))
             and ledger["fund_code"] == CODE and ledger["day"] == str(cutoff.date()), "LEDGER")
    marker = state[receipts.MARKER]
    binding = receipts._binding(state, catalog["tasks"])
    group = marker["groups"]["disclosures"]
    signed = _time(group["at"])
    checked = _time(disclosures._discovery(directory, state, cutoff)["observed_at"])
    _require(marker["version"] == receipts.VERSION and marker["binding"] == binding
             and _time(state["created_at"]) <= checked <= signed <= _time(state["checked_at"]), "RECEIPT")
    tasks = [t for t in catalog["tasks"] if t["field"] in FIELDS]
    selected = [r for r in ledger["items"] if r["field"] in FIELDS]
    rows = {r["field"]: r for r in selected}
    _require(len(tasks) == len(selected) == len(rows) == len(FIELDS) and rows.keys() == FIELDS
             and all(digest(r) == group["hashes"][k] and r["attempted_at"] == group["at"]
                     and (r["status"] in VERIFIED_SOURCE_RESULTS) == (k in group["verified"])
                     for k, r in rows.items()), "ROWS")
    found = disclosures.collect(directory, state, tasks, guard=lambda: None)
    replay = receipts._rows(directory, "disclosures", binding, tasks, found, cutoff, signed, write=False)
    _require(len(replay) == len(rows) and all(rows[key[1]] == row for key, row in replay.items()), "ORIGINALS")
    _require(all(rows[k]["status"] in VERIFIED_SOURCE_RESULTS for k in disclosures.REPORTS), "HOLDINGS")
    facts = rows["discovery_companies"]["observations"]
    _require(facts == rows["prediction_company_news"]["observations"] and facts["evidence_eligible"] is False
             and _time(facts["cutoff"]) == cutoff, "COMPANY_RECEIPTS")
    return facts, rows["NOTICES"], {k: digest(v) for k, v in rows.items()}


def _review(facts, notices, cutoff, created):
    book = facts["directory_review"]
    funds = facts["fund_notices"]
    companies = book["companies"]
    catalogs = facts["catalog_checks"]
    queries = book["queries"]
    _require(len(catalogs) == 2 and {r["fund_code"] for r in catalogs} == {CODE, TARGET}
             and all(created <= _time(r["checked_at"]) for r in catalogs)
             and queries and all(created <= _time(q["observed_at"]) for q in queries.values())
             and ("notices" in queries or all("notices_" + k in queries for k in companies))
             and len(companies) == 10 and companies.keys() == book["by_symbol"].keys(), "CATALOGS")
    _require(book["sample_only"] is True and all(book[k] is False for k in (
        "evidence_eligible", "confirmed_company_events", "adopted_in_predictions", "current_positions_confirmed"
    )), "SAMPLE")
    start = cutoff.date() - timedelta(days=30)
    _require(funds["start"] == str(start) and all(
        start <= date.fromisoformat(r["date"]) < cutoff.date() and _time(r["received"]) <= cutoff
        for r in funds["originals"].values()), "FUND_TIME")
    total, linked, recent, pending = 0, 0, 0, 0
    for symbol, item in companies.items():
        remaining = set(book["by_symbol"][symbol])
        for proof in item["originals"].values():
            _require(date.fromisoformat(proof["listed"]) < cutoff.date() and _time(proof["received"]) <= cutoff,
                     "LATE_ORIGINAL")
            total += 1
            article = proof.get("directory_id")
            if article:
                _require(article in remaining and _time(proof["directory_public_time_hint"]) <= cutoff, "PUBLIC_TIME")
                remaining.remove(article)
                linked += 1
                recent += int(date.fromisoformat(proof["listed"]) >= start)
        _require(sorted(remaining) == item["pending_ids"], "UNMATCHED")
        pending += len(remaining)
    _require((total, linked, pending) == (book["originals"], book["matched"], book["pending"])
             and linked > 0 and funds["checked"] == len(funds["originals"])
             and (funds["checked"] or recent), "BODY_REQUIRED")
    counts = dict(fund_originals=funds["checked"], companies=len(companies),
                  companies_with_originals=book["checked_companies"], company_originals=total,
                  matched_company_originals=linked, recent_matched_company_originals=recent,
                  earlier_matched_company_originals=linked - recent, unmatched_leads=pending)
    gaps = dict(fund_originals=len(funds["missing"]), shared_scope=funds["shared_scope_pending"],
                fund_notice_review=notices["status"] not in VERIFIED_SOURCE_RESULTS,
                no_recent_company_original=not recent, unmatched_leads=pending, conflicts=len(book["conflicts"]),
                unavailable=len(book["unavailable"]), unverified_originals=len(book["unverified_originals"]),
                missing_channels=len(book["missing_channels"]), other_checks=book["gaps"],
                publication_time_excluded=sum(q["excluded_or_undated"] for q in queries.values()))
    return counts, gaps


def _impact(directory, state, advice, cutoff):
    from app.services.fund_008888_sandbox_release_advice import _companies

    business = read(directory / "fund-business" / CODE / "business-status.json")
    saved, = business["advice"]["items"]
    row, = advice
    release = _release_id(business["periods"], CODE)
    _require(business["identity"] == identity(state) and business["fund_code"] == CODE
             and not business.get("inputs_changed") and saved["fund_code"] == row["fund_code"] == CODE
             and saved["report_id"] and row["report_id"] == saved["report_id"]
             and row["read_back"] is True and row["inputs_current"] is True
             and row["announcement_evidence_current"] is True and row["advice_body_current"] is True
             and row["company_release_id"] == release and _time(row["company_source_cutoff"]) == cutoff, "ADVICE")
    expected = _companies(directory, cutoff)
    _require(row["company_symbols"] == [c["stockCode"] for c in expected["companies"]]
             and row["company_evidence_hash"] == company_evidence_hash(expected), "IMPACT")
    return digest([release, saved["report_id"], row["company_evidence_hash"]])


def verify(directory, state, advice, *, at):
    """缺件逐类列出，缺原件不能当作已核事实。只读正式或隔离批次各自的查变来源。"""
    checks = dict(news_checked_today=False, advice_has_current_company_evidence=False)
    result = dict(passed=False, checks=checks, issues=[], gaps={}, counts={}, evidence_hash=None)
    directory = Path(directory).resolve()
    try:
        at = _time(at)
        cutoff = _bound(directory, state, at)
        result.update(checked_at=at.isoformat(), information_cutoff=cutoff.isoformat())
        facts, notices, proofs = _replay(directory, state, cutoff)
        counts, gaps = _review(facts, notices, cutoff, _time(state["created_at"]))
        result.update(counts=counts, gaps=gaps, original_review_hash=digest(proofs))
        checks["news_checked_today"] = True
    except INVALID:
        result["issues"].append("ANNOUNCEMENT_SOURCE_NOT_VERIFIED")
    try:
        impact = _impact(directory, state, advice, _time(scope_of(state).cutoff))
        checks["advice_has_current_company_evidence"] = True
    except INVALID:
        result["issues"].append("ANNOUNCEMENT_IMPACT_NOT_VERIFIED")
    if all(checks.values()):
        result.update(passed=True, evidence_hash=digest([scope_of(state).keys(), proofs, impact]))
    return result
