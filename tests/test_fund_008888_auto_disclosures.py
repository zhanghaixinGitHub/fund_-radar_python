"""只造隔离的目录及正文，演练不得依赖实盘的当日回执。"""

from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_auto_disclosures as auto
from app.services import fund_008888_auto_receipts as receipts
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_notices as ready
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_refresh import validate_reuse
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_research import _calendar_check

CODE, ETF = auto.CODE, auto.ETF
AT = datetime.fromisoformat("2026-12-21T00:30:00+08:00")
CHECK = "2026-12-21T00:33:00+08:00"
REPORT = ("测试基金下属分级基金的交易代码 008887 008888\n报告期末基金份额总额 18.00 份\n"
          "期末基金资产净值 6.00 14.00\n报告期期末基金份额总额 5.00 13.00\n")
TERMS = ("华夏国证半导体芯片联接基金 工作日：指上海证券交易所、深圳证券交易所的正常交易日。"
         "本基金的估值日为本基金相关的证券、期货交易场所的交易日以及国家法律法规规定需要"
         "对外披露基金净值的非交易日。")


def _save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical(dict(hash=digest(payload), payload=payload)), encoding="utf-8")


def _blob(folder, obj):
    raw = canonical(obj).encode()
    version = sha256(raw).hexdigest()
    path = folder / "sources" / (version + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return dict(file=f"sources/{version}.json", sha256=version)


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "PYTHON_ROOT", tmp_path)
    monkeypatch.setattr(auto, "PROJECT", tmp_path)
    monkeypatch.setattr(ready, "PROJECT", tmp_path)
    monkeypatch.setattr(receipts, "PROJECT", tmp_path)
    monkeypatch.setattr(ready, "now", lambda: datetime.fromisoformat(CHECK))
    material = tmp_path / "data/fund-materials"
    workflow = tmp_path / "data/fund-insights"
    monkeypatch.setattr(auto, "get_settings", lambda: SimpleNamespace(fund_material_directory=material))
    monkeypatch.setattr(auto, "workflow_root", lambda: workflow)
    monkeypatch.setattr(ready, "workflow_root", lambda: workflow)
    root = tmp_path / ".local-runs"
    folder = root / "run"
    state = dict(window=auto.scope.planned_window(AT), checked_at=CHECK, owner_user_id=7, scope_hash=digest([CODE]),
                 scope_selection=dict(policy="SINGLE_HOLDING", fund_code=CODE),
                 scope=[CODE], supplement_run_id="batch-21")
    book = dict(as_of="2026-09-30", reports={}, basis="DISCLOSED_ONLY", watch=[], top10=[],
                covered_pct="64.55", uncovered_pct="35.45", target_fund_pct="92.30")
    samples = {}
    news = dict(fund_code=CODE, errors=[], status="SUCCEEDED", catalog_complete=True, items={},
                started_at="2026-12-19T00:34:59+08:00", finished_at="2026-12-19T00:36:00+08:00",
                coverage=dict(start="2026-11-19", end="2026-12-19"))
    for code in (CODE, ETF):
        entries = [("3", "三季度报告", "2026-10-27", REPORT)]
        if code == CODE:
            entries = [("1", "招募说明书", "2026-12-18", TERMS), ("1", "基金合同", "2026-12-15", TERMS)] + entries
        rows = []
        for n, (kind, title, day, body) in enumerate(entries):
            key = "AN" + code + f"{n:012}"
            rows.append(dict(ID=key, TITLE=title, NEWCATEGORY=kind, FUNDCODE=code, PUBLISHDATEDesc=day))
            original = dict(success=1, data=dict(art_code=key, notice_title=title, notice_date=day,
                            notice_content=body, security=[dict(stock=code, short_name="测试联接C")]))
            received = day + "T15:00:00+08:00"
            if kind == "3":
                ref = _blob(material / auto.exposure.QUARTER[code][1], original)
                book["reports"][code] = dict(version=ref["sha256"], published_on=day, received_at=received)
            else:
                ref = _blob(workflow / "news", original)
                source = dict(ref, received_at=received, url=auto.BODY_URL, params=auto.announcement_params(key))
                _save(workflow / "news/body-receipts" / CODE / (key + ".json"), source)
                news["items"][key] = dict(source=source, entry=dict(id=key, title=title, published=day),
                                         body=body, received_at=received)
        catalog = dict(ErrCode=0, PageIndex=1, Data=rows, TotalCount=len(rows))
        original = _blob(workflow / "news", catalog)
        if code == CODE:
            news["catalog_pages"] = [dict(original, received_at="2026-12-19T00:35:00+08:00",
                                          params=dict(fundcode=CODE, pageIndex=1, pageSize=100, type=0),
                                          url=auto.CATALOG_URL)]
            for item in news["items"].values():
                item["entry"]["catalog_source"] = news["catalog_pages"][0]
        url = auto.CATALOG_URL + f"?fundcode={code}&pageIndex=1&pageSize=100&type=0"
        saved = dict(status="SAMPLE", url=url, observed_at=CHECK, response_sha256=original["sha256"],
                     rows=auto.fund_announcements(canonical(catalog).encode(), code))
        token = digest([url, [AT.isoformat(), ""], "pilot-v3"])[:32]
        _save(root / "daily-directory-samples/2026-12-21/0030" / (token + ".json"), saved)
        samples["notice_catalog_" + code] = dict(saved, rows=[dict(r, timing="CANDIDATE") for r in saved["rows"]],
                                                group="companies", excluded_late=0, excluded_ids=[])
    _save(workflow / "news/funds/008888.json", news)
    profile = dict(market_portfolio=book, market_cutoff=AT.isoformat(), valuation_policy="现有沪深官方日历规则")
    _save(folder / "fund-profiles.json", {CODE: profile})
    details = dict(portfolio=book, samples=samples, sample_only=True, evidence_eligible=False,
                   summary=dict(nav_check=dict(status="MATCHED_SAMPLE"), missing_company_channels={}))
    doc = dict(identity=auto.identity(state), fund_code=CODE, cutoff=AT.isoformat(), observed_at=CHECK,
               evidence_eligible=False, details=details)
    discovery = folder / "worker-evidence/008888/observations/discovery.json"
    _save(discovery, doc)
    # 原件与当期冻结名单的逐股比对由原模块及其独立测试负责。
    monkeypatch.setattr(auto.company, "_portfolio", lambda *a: (book, {}, dict(profile_hash=digest(book))))
    tasks = [dict(fund_code=CODE, field=field, information_cutoff=AT.isoformat(), required_date="2026-12-21",
                  next_source="查原文") for field in sorted(auto.FIELDS)]
    return SimpleNamespace(folder=folder, state=state, tasks=tasks, samples=samples, book=book, workflow=workflow,
                           doc=doc, discovery=discovery, news=news, material=material)


def _collect(batch):
    result = auto.collect(batch.folder, batch.state, batch.tasks, guard=lambda: None)
    return {key[1]: row for key, row in result.items()}


def test_originals_calendar_company_limits_and_repeat(batch):
    rows = _collect(batch)
    assert _collect(batch) == rows
    assert {k for k, v in rows.items() if v["status"] == "REUSED_VERIFIED"} == {
        "MATERIALS", "TARGET:159995", "NOTICES", "prediction_exposure", "VALUATION_CALENDAR"}
    assert rows["discovery_basics"]["observations"]["net_assets_cny"] == "14.00"
    assert rows["discovery_basics"]["observations"]["all_classes_net_assets_cny"] == "20.00"
    assert rows["discovery_companies"]["status"] == rows["prediction_company_news"]["status"] == "REVIEW_REQUIRED"
    assert len(rows["NOTICES"]["public_sources"]) == 2
    assert rows["prediction_exposure"]["observations"]["required_market_session"] == "2026-12-18"
    assert rows["VALUATION_CALENDAR"]["observations"]["target_nav_date"] == "2026-12-22"
    assert _calendar_check(scope_of(batch.state), batch.state["window"], rows["VALUATION_CALENDAR"])["target"] \
        == "2026-12-22"
    for key, row in rows.items():
        if row["status"] == "REUSED_VERIFIED":
            evidence.validate_supplement_sources(dict(row, field=key), CODE, AT, batch.folder / "proof",
                                                 canonical(row).encode())


@pytest.mark.parametrize("reason", ["other_owner", "other_day", "changed_query", "changed_catalog", "late"])
def test_no_transfer_from_directory_or_wrong_run(batch, reason):
    sample = batch.samples["notice_catalog_" + CODE]
    if reason == "other_owner":
        batch.doc["identity"]["owner_hash"] = digest("another")
    elif reason == "other_day":
        batch.doc["cutoff"] = "2026-12-20T00:30:00+08:00"
    elif reason == "changed_query":
        sample["url"] += "&page=2"
    elif reason == "changed_catalog":
        sample["rows"][0]["title_hint"] = "修订"
    else:
        sample["rows"][0]["timing"] = "TIME_PENDING"
    _save(batch.discovery, batch.doc)
    rows = _collect(batch)
    assert all(rows[k]["status"] == "REVIEW_REQUIRED" for k in ("MATERIALS", "NOTICES", "VALUATION_CALENDAR"))


def test_revision_or_changed_original_blocks_acceptance(batch):
    records, _ = auto._catalog(batch.doc, ETF, AT)
    change = dict(records[0], article_id="AN" + "1" * 18, category="6", title_hint="更正三季度报告")
    with pytest.raises(ValueError, match="NEW_REPORT"):
        auto._report(ETF, batch.book, [change, *records], AT)
    ref = batch.book["reports"][ETF]["version"]
    path = batch.material / auto.exposure.QUARTER[ETF][1] / "sources" / (ref + ".json")
    path.write_bytes(b"{}")
    rows = _collect(batch)
    assert rows["TARGET:159995"]["status"] == rows["prediction_exposure"]["status"] == "REVIEW_REQUIRED"


def test_prior_catalog_without_current_match_and_missing_notices(batch):
    batch.news["catalog_pages"][0]["sha256"] = "f" * 64
    _save(batch.workflow / "news/funds/008888.json", batch.news)
    assert _collect(batch)["NOTICES"]["status"] == "REVIEW_REQUIRED"
    batch.news["catalog_pages"][0]["sha256"] = batch.samples["notice_catalog_" + CODE]["response_sha256"]
    batch.news["items"].pop(next(iter(batch.news["items"])))
    _save(batch.workflow / "news/funds/008888.json", batch.news)
    rows = _collect(batch)
    assert rows["NOTICES"]["status"] == rows["VALUATION_CALENDAR"]["status"] == "REVIEW_REQUIRED"
    assert rows["MATERIALS"]["status"] == "REUSED_VERIFIED"


def test_proof_of_reuse_is_separate_and_readback_does_not_repair(batch):
    task = next(r for r in batch.tasks if r["field"] == "prediction_exposure")
    batch.tasks = [task]
    versions = sorted(v["version"] for v in batch.book["reports"].values())
    prior = dict(source_hashes=versions, evidence_sha256="a" * 64)
    task["refresh_plan"] = dict(action="CHECK_CHANGES", candidate=prior)
    row = _collect(batch)["prediction_exposure"]
    original = deepcopy(row)
    target = batch.folder / "isolated"
    issued = auto.attach_refresh(target, row, write=True)
    assert row == original and issued == auto.attach_refresh(target, row, write=False)
    assert "refresh_proof" not in issued
    validate_reuse(target, task, dict(issued, attempted_at=CHECK, evidence_sha256="b" * 64), AT)
    saved = target / issued["observations"]["refresh_check"]["check_ref"]
    saved.write_bytes(b"changed")
    for write in (False, True):
        with pytest.raises(ValueError, match="CHECK_READBACK"):
            auto.attach_refresh(target, row, write=write)
        assert saved.read_bytes() == b"changed"


def test_calendar_rejects_wrong_date_unreadable_terms_or_new_suspension(batch):
    rows, _ = auto._catalog(batch.doc, CODE, AT)
    doc = {r["article_id"]: (dict(published_date=r["published_date"]), TERMS, "SECURITY_LIST") for r in rows}
    profile = dict(valuation_policy="现有沪深官方日历规则")
    window = batch.state["window"]
    with pytest.raises(ValueError, match="CALENDAR_VERSION"):
        auto._calendar(profile, dict(window, target_nav_date="2026-12-23"), doc, rows, AT)
    with pytest.raises(ValueError, match="CONTRACT_VERSION"):
        auto._calendar(profile, window, doc, rows[1:], AT)
    suspension = dict(rows[0], title_hint="关于暂停基金估值的公告", category="6")
    with pytest.raises(ValueError, match="TEMPORARY_RULE"):
        auto._calendar(profile, window, doc, [suspension, *rows], AT)
    doc[rows[1]["article_id"]] = (dict(published_date="2026-12-15"), "仅有标题", "SECURITY_LIST")
    with pytest.raises(ValueError, match="CONTRACT_TERMS"):
        auto._calendar(profile, window, doc, rows, AT)


def test_guard_failure_is_not_treated_as_missing_material(batch):
    checks = []

    def guard():
        checks.append(1)
        if len(checks) == 3:
            raise ValueError("STOP")

    with pytest.raises(ValueError, match="STOP"):
        auto.collect(batch.folder, batch.state, batch.tasks, guard=guard)
    assert len(checks) == 3


@pytest.fixture
def merged(batch):
    folder, state = batch.folder, batch.state
    task = next(t for t in batch.tasks if t["field"] == "NOTICES")
    binding = receipts._binding(state, batch.tasks)
    found = auto.collect(folder, state, [task], guard=lambda: None)
    issued = receipts._rows(folder, "disclosures", binding, [task], found, AT,
                            datetime.fromisoformat(CHECK), write=True)
    row, = issued.values()
    group = dict(at=CHECK, hashes={"NOTICES": digest(row)}, verified=["NOTICES"])
    state[receipts.MARKER] = dict(version=receipts.VERSION, binding=binding, groups=dict(disclosures=group))
    _save(folder / "run.json", state)
    bound = dict(job_id=state["supplement_run_id"], window=state["window"])
    _save(folder / "supplement-catalog.json", dict(bound, tasks=batch.tasks))
    _save(folder / "supplement-funds/008888.json", dict(bound, items=[row], day="2026-12-21", fund_code=CODE))
    batch.row, batch.scope = row, scope_of(state)
    return batch


def test_ready_reopens_current_catalog_and_archive_separately(merged):
    info = ready.coverage(merged.scope, merged.row, directory=merged.folder)
    assert info["coverage"] == dict(start="2026-11-21", end="2026-12-21")
    assert info["archive_coverage"]["end"] == "2026-12-19"
    assert info["checked_at"] == ready.stamp(CHECK)
    assert info["archive_finished_at"] == ready.stamp(merged.news["finished_at"])
    assert info["original_count"] == 2 and info["terms_verified"] is False
    assert ready.coverage(merged.scope, merged.row) is None


@pytest.mark.parametrize("problem", ["marker", "late", "receipt", "page", "binding", "delayed", "early", "body"])
def test_ready_requires_real_current_query_and_all_originals(merged, problem):
    key, item = next(iter(merged.news["items"].items()))
    if problem == "marker":
        merged.state.pop(receipts.MARKER)
        _save(merged.folder / "run.json", merged.state)
    elif problem == "binding":
        merged.doc["identity"]["job_id"] = "different"
        _save(merged.discovery, merged.doc)
    elif problem == "early":
        merged.samples["notice_catalog_" + CODE]["observed_at"] = "2026-12-21T00:29:55+08:00"
        _save(merged.discovery, merged.doc)
    elif problem == "receipt":
        _save(merged.workflow / "news/body-receipts" / CODE / (key + ".json"), {"wrong": "version"})
    elif problem == "page":
        merged.news["catalog_pages"][0]["sha256"] = "a" * 64
    elif problem == "body":
        item["body"] += "变化"
    elif problem == "delayed":
        item["publication_time_required"] = True
    elif problem == "late":
        item["published_at"] = "2026-12-21T00:30:01+08:00"
    _save(merged.workflow / "news/funds/008888.json", merged.news)
    assert ready.coverage(merged.scope, merged.row, directory=merged.folder) is None
