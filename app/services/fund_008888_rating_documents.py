"""008888 月评补件。只对已冻结的主题名单查证，取件与每轮只读验收分开。"""

import re
from datetime import date, datetime
from time import monotonic
from unicodedata import normalize

import httpx

from app.db.session import get_engine
from app.integrations.tushare import TushareIntegrationError, _to_fund_basic
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_history as history
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_quotes import _owner
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_nav import _current_grant
from app.services.fund_f03_nav_source import FIELDS, Pages, SourceIssue, _ts_rows
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_ready_account import _session
from app.services.material_file_access import file_write_lock
from app.services.simulation_recovery import check_storage
from app.services.tushare_fund_sync import TushareFundSyncService

CODE = history.CODE
ROOT = history.ROOT
API = "fund_basic"
GROUP = ("007301", "008282", CODE, "012553", "012630", "012970", "013446", "014777",
         "017470", "017560", "018412", "019633")
INDEXES = ("000685", "931743", "980017", "990001", "H30007", "H30184")


def _check(condition, message):
    if not condition:
        raise SourceIssue(message)


def _cohort(cutoff):
    # 锁定评分时实际使用的主题名单，不能按能否取得资料事后筛选。
    doc = exposure._raw(archive_root() / f"sources/pipeline/{exposure.MONTHLY}.json",
                        exposure.MONTHLY, 256 * 1024)
    holdings = doc["observations"]["holdings"]
    risk = doc["observations"]["risk"]
    _check(doc["code"] == CODE and doc["revision"] == "chip-link-composite-v1"
           and doc["as_of"] == holdings["as_of"] == risk["as_of"] == history.AS_OF
           and holdings["values"]["report_date"] == exposure.Q3
           and tuple(sorted(r["code"] for r in holdings["values"]["peers"])) == GROUP
           and tuple(sorted(r["index"] for r in risk["values"]["benchmarks"])) == INDEXES, "COHORT_CHANGED")
    return history._inputs(cutoff)["r5_inputs"]


def _binding(grant, owner):
    _check(grant and {API, "fund_nav"} <= grant.apis and grant.source == TS, "NO_PERMISSION")
    return dict(owner_hash=owner, fund_code=CODE, purpose="RATING", as_of=history.AS_OF,
                grant=grant.fingerprint, frozen=exposure.MONTHLY, inputs=history.MONTHLY,
                identities=digest([GROUP, INDEXES, FIELDS[API], FIELDS["fund_nav"]]))


def _paths(binding):
    key = digest(binding)
    return ROOT / ("catalog-" + key + ".json"), ROOT / ("coverage-" + key + ".json")


def _table(pages, code):
    rows = _ts_rows(pages, API, dict(ts_code=code + ".OF"), limit=2)
    _check(len(rows) == 1, "MISSING_OR_DUPLICATE_SHARE")
    try:
        value = _to_fund_basic(rows[0])
    except TushareIntegrationError as exc:
        raise SourceIssue("INVALID_CATALOG_ROW") from exc
    _check(value.ts_code == code + ".OF", "WRONG_SHARE")
    return value


def _collect(grant, start, guard, fetch):
    pages = Pages(ROOT, start, {TS: grant}, fetch, guard)
    classes, navs = {}, {}
    for code in GROUP:
        classes[code] = _table(pages, code)
    for code in GROUP:
        if code not in exposure.PAIRS:
            # 和原来的三只沿用相同历史范围，正式核验时只计月末及以前的日期。
            navs[code] = history._nav(pages, code + ".OF")
    proofs = {}
    for row in pages.receipts:
        _check(stamp(row["received_at"]) >= stamp(start), "BEFORE_AUTHORIZED_COLLECTION")
        key = row["api"] + "/" + row["params"]["ts_code"]
        _check(key not in proofs, "UNEXPECTED_PAGINATION")
        proofs[key] = {k: row[k] for k in ("request_sha256", "receipt_sha256", "sha256", "received_at")}
    return classes, navs, proofs


def _replay(grant, binding, cutoff):
    _check(binding == _binding(grant, binding["owner_hash"]), "SCOPE_OR_GRANT_CHANGED")
    first, seal = _paths(binding)
    _check(first.is_file() and seal.is_file(), "NOT_COLLECTED")
    anchor, result = read(first), read(seal)
    _check(anchor["binding"] == binding and result["anchor"] == digest(anchor), "SCOPE_OR_GRANT_CHANGED")
    start = datetime.fromisoformat(anchor["started_at"])
    checked = datetime.fromisoformat(result["checked_at"])
    _check(grant.verified <= start <= checked <= cutoff <= now(), "AFTER_CUTOFF")
    try:
        classes, navs, proofs = _collect(grant, start, lambda: None, history._no_fetch)
    except RuntimeError as exc:
        if str(exc) not in {"NAV_RAW_CHANGED", "NAV_RECEIPT_MISMATCH", "NAV_RECEIPT_TIME_INVALID"}:
            raise
        raise SourceIssue("RECEIPT_CHANGED") from exc
    _check(proofs == result["proofs"] and all(stamp(v["received_at"]) <= stamp(checked)
                                               for v in proofs.values()), "RECEIPT_CHANGED")
    return classes, navs, result


def acquire():
    """只显式收取已冻结份额的目录和历史净值，不同步全市场、不更新业务库。"""
    check_storage()
    at = now()
    _check(history.OBSERVATION <= at < history.NEXT_MONTH, "WRONG_MONTH")
    _cohort(at)
    with _session() as session:
        grant = history._grant_info(session)
    owner = _owner()
    binding = _binding(grant, owner)
    first, seal = _paths(binding)
    engine, until = get_engine(), monotonic() + 45
    requests = 0

    def guard():
        _check(monotonic() < until and now() < history.NEXT_MONTH, "BUDGET")

    def verify(g, api):
        return g == grant and _current_grant(engine, g, api) and _owner() == owner

    with file_write_lock(ROOT / "008888-catalog.lock", timeout_error="RATING_CATALOG_BUSY"):
        _check(not seal.is_file() or first.is_file(), "ANCHOR_MISSING")
        if not first.is_file():
            save(first, dict(binding=binding, started_at=now().isoformat()), share_materials=False)
        anchor = read(first)
        start = datetime.fromisoformat(anchor["started_at"])
        _check(anchor["binding"] == binding and grant.verified <= start <= now(), "GRANT_CHANGED")
        if not seal.is_file():
            client = TushareFundSyncService()

            def fetch(g, api, params):
                # 限额按真正发出的请求计，包括原客户端内部的重试，不按逻辑分页数计。
                def before_request():
                    nonlocal requests
                    guard()
                    _check(requests < 21, "REQUEST_LIMIT")
                    _check(verify(g, api), "GRANT_CHANGED")
                    requests += 1

                try:
                    response = client.read_market_page(api, params, rate=min(g.rate, 200),
                                                       before_request=before_request)
                except (httpx.HTTPError, TushareIntegrationError) as exc:
                    raise SourceIssue("TRANSPORT_FAILED") from exc
                _check(verify(g, api), "GRANT_CHANGED")
                return response

            try:
                _, _, proofs = _collect(grant, start, guard, fetch)
            finally:
                client.close()
            guard()
            _check(verify(grant, API) and verify(grant, "fund_nav"), "GRANT_CHANGED")
            save(seal, dict(anchor=digest(anchor), proofs=proofs, checked_at=now().isoformat()), share_materials=False)
        classes, navs, result = _replay(grant, binding, now())
        _check(verify(grant, API) and verify(grant, "fund_nav"), "GRANT_CHANGED")
    check_storage()
    return dict(requests=requests, checked_at=result["checked_at"], evidence=digest(result), shares=len(classes),
                new_nav_series=len(navs), production_writes=0, published=False)


# 只核对该期冻结产品和披露的基准名称，不从相近名称推定任意指数代码、合成日线或历史业绩。
_THEMES = {
    "007301": "中证全指半导体产品与设备", "008282": "中华交易服务半导体芯片行业",
    "008888": "国证半导体芯片", "012630": "国证半导体芯片", "012970": "国证半导体芯片",
    "012553": "中证芯片产业", "013446": "中证芯片产业", "014777": "中证芯片产业", "018412": "中证芯片产业",
    "017470": "上证科创板芯片", "017560": "上证科创板芯片", "019633": "中证半导体材料设备主题",
}
_CASH = r"(?:银行活期存款利率\(税后\)|商业银行税后活期存款利率|人民币活期存款税后利率|活期存款利率\(税后\))"
SOURCE = "008888_AUTHORIZED_CATALOG"


def _identity(code, entry):
    """验 C 份额和跟踪范围。目录中管理、托管费不能相加冒充全年综合运作费。"""
    name = normalize("NFKC", entry.name)
    baseline = normalize("NFKC", entry.benchmark or "").replace(" ", "")
    return (entry.ts_code == code + ".OF" and entry.status == "L" and entry.market == "O"
            and entry.fund_type == "股票型" and entry.invest_type == "被动指数型"
            and bool(entry.management) and entry.due_date is None and entry.delist_date is None
            and bool(entry.found_date and entry.found_date <= date.fromisoformat(history.START))
            and name.endswith("ETF联接-C") and ("芯片" in name or "半导体" in name)
            and not re.search("港股|海外|全球|纳斯达克|QDII", name, flags=re.I)
            and bool(re.fullmatch(_THEMES[code] + r"指数收益率[×*]95%\+" + _CASH + r"[×*]5%", baseline)))


def _admission(classes, navs, days, cutoff, available, grant):
    # 收益比较组和主题比较组分别检查。三只已核过的净值只复用本期有授权且没有冲突的覆盖日期。
    _check(set(classes) == set(GROUP) and set(navs) == set(GROUP) - set(exposure.PAIRS), "WRONG_COHORT")
    observed = available["_rating_checks"]["fund_history"]
    _check(observed.get("grant") == grant.fingerprint, "GRANT_CHANGED")
    incomplete, mismatched = [], []
    for code in GROUP:
        entry = classes[code]
        if not _identity(code, entry):
            mismatched.append(code)
        if code in exposure.PAIRS:
            key = "nav" if code == CODE else "nav:" + code
            good = (observed["checked_dates"].get(key) == len(days)
                    and set(days).issubset(available.get(key, ()))
                    and not set(available.get("_observations", {}).get(key, {}).get("dates", ())).intersection(days))
        else:
            table = navs[code]
            good = all(day in table and history._visible(table[day], cutoff) for day in days)
        if not good:
            incomplete.append(code)
    # 三只同指数联接须为独立产品，不能把同一产品不同份额计入收益组。
    peers = sorted(exposure.PAIRS)
    unique = len({classes[c].management for c in peers}) == len(peers)
    bad = set(mismatched + incomplete)
    return dict(theme_group=not bad, peer_eligibility=unique and not bad.intersection(peers),
                identity_review=mismatched, nav_review=incomplete, distinct_peer_managers=unique)


def _documents(available, inputs):
    checks = available["_rating_checks"]
    summary = checks.get("fund_history", {})
    verified = summary.get("fees") == "MONTHLY_TERMS_CHECKED" and summary.get("summary") == history.SUMMARY
    # 同版费率核验已检查合同基准、费用条款、目录变更和三季报。复用摘要，不再打开 PDF。
    refs = {}
    if verified:
        prospectus, = [k for k, r in inputs["sources"].items() if r.get("published_on") == history.PUBLISHED
                       and "联接基金招募说明书" in r.get("title", "")]
        refs = dict(product=history.SUMMARY, catalog=inputs["current_catalog_refs"][0],
                    prospectus=prospectus, quarterly=inputs["performance"]["funds"][CODE]["contract_report_ref"])
    for key in history.FEES:
        if checks.get(key, {}).get("status") == "CHECKED":
            continue
        allowed = verified and available.get(key) is True and key in summary.get("permitted_fields", ())
        state = ("CHECKED" if allowed else "NO_PERMISSION") if verified else "VERSION_REVIEW"
        reason = "已核 C 类费用条款及用途。" if allowed else (
            "同版条款已核，缺管理人产品概要和公告正文、目录的本期评分用途许可。" if verified
            else "产品概要、招募说明书、季报或变更目录版本未通过。")
        checks[key] = dict(source=SOURCE, status=state, reason=reason, references=refs)
    checks.setdefault("contract", dict(source=SOURCE, status="REVIEW_REQUIRED", references=refs,
                                      reason="缺本期有效的合同全文和对应评分用途证明。概要及季报只作条款核对。"))
    for key, detail in (
        ("report", "本基金三季报"),
        ("holdings", "本基金和目标基金三季报"),
        ("target_159995", "159995 三季报"),
    ):
        row = checks.get(key, {})
        if row.get("source") == "CHIP_DISCLOSURE" and row.get("status") == "NO_PERMISSION":
            row.update(references=exposure.REPORT_REFS, detail=detail + "已按披露核对，欠该版正文评分用途授权。")
    for key, detail, extra in (
        ("peer_benchmarks", "六组基准仍缺完整三年逐日合同基准及复核依据。", dict(benchmark_ids=list(INDEXES))),
        ("peer_holdings", "仍缺另 11 只主题样本同一季度的完整穿透持仓证明。", dict(
            quarter=exposure.Q3, peers=[k for k in GROUP if k != CODE], targets=["159801", "159813"])),
    ):
        row = checks.get(key, {})
        if row.get("source") == "CHIP_DISCLOSURE" and row.get("status") == "REVIEW_REQUIRED":
            row.update(detail=detail, references=exposure.MONTHLY, **extra)


def _outcomes(session, scope, cutoff, days, available):
    grant = history._grant_info(session)
    binding = _binding(grant, scope.owner_hash)
    classes, navs, result = _replay(grant, binding, cutoff)
    review = _admission(classes, navs, days, cutoff, available, grant)
    proof = dict(as_of=history.AS_OF, source=SOURCE, grant=grant.fingerprint, observed_at=result["checked_at"],
                 receipt=digest(result), receipt_file=_paths(binding)[1].name, frozen=exposure.MONTHLY,
                 nav_history=available["_rating_checks"]["fund_history"]["history"], days=len(days))
    outcomes = {}
    for field, codes, label in (
        ("peer_eligibility", sorted(exposure.PAIRS), "同指数联接 C 组"),
        ("theme_group", list(GROUP), "半导体及芯片主题 C 组"),
    ):
        pending = sorted(set(codes).intersection(review["identity_review"] + review["nav_review"]))
        reason = (label + "的产品身份、基准范围、存续及净值窗口相符。分红、基准日线和持仓另核。"
                  if review[field] else label + "仍有产品身份、独立性或净值日期待核。")
        outcomes[field] = dict(**proof, status="CHECKED" if review[field] else "REVIEW_REQUIRED",
                               reason=reason, members=codes, review=pending)
    return outcomes


def apply_existing(session, scope, cutoff, dates, available):
    """仅复核本期已保存原件。缺证、越过截点或授权变化一律不得把目录当成新的评分。"""
    fields = ("theme_group", "peer_eligibility")
    checks = available.get("_rating_checks", {})
    for field in fields:
        if checks.get(field, {}).get("source") == SOURCE:
            available.pop(field, None)
            checks.pop(field)
    if (scope.fund_code != CODE or not dates or dates[-1] != history.AS_OF
            or not exposure.REVIEW_FROM <= cutoff < history.NEXT_MONTH or cutoff > now()
            or scope.owner_hash != digest(history.owner_id()) or stamp(scope.cutoff) != stamp(cutoff)):
        return
    days = history._calendar()
    if [d for d in dates if d >= history.START] != days or not checks:
        return
    try:
        inputs = _cohort(cutoff)
        _documents(available, inputs)
        outcomes = _outcomes(session, scope, cutoff, days, available)
    except (SourceIssue, *exposure.INVALID) as exc:
        cause = str(exc) if isinstance(exc, SourceIssue) else "EVIDENCE_CHANGED"
        outcomes = {field: dict(source=SOURCE, status="REVIEW_REQUIRED", issue=cause,
                                reason="当期基金目录、净值证据、许可或实际接收时刻待复核。") for field in fields}
    for field, decision in outcomes.items():
        existing = checks.get(field, {})
        if existing.get("status") in {"CHECKED", "VERSION_REVIEW"}:
            continue
        checks[field] = decision
        if decision["status"] == "CHECKED":
            available[field] = True
