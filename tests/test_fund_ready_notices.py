"""公告覆盖只读核验。用临时的真实格式目录页、正文和本批回执。"""

from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.integrations.public_fund_reports import BODY_URL, CATALOG_URL
from app.services import fund_daily_evidence as evidence
from app.services import fund_ready_notices as notices
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import read, save
from app.services.fund_f03_preparation import scope_of
from app.services.prediction_window_v2 import window

CODE = "002112"
ARTICLE = "AN202612161234567890"
CUT = "2026-12-17T00:30:00+08:00"
AT = "2026-12-17T00:42:00+08:00"
TITLE = "德邦鑫星价值基金业务公告"
BODY = "仅用于校验原件和覆盖范围。" * 7


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(notices, "PROJECT", tmp_path)
    monkeypatch.setattr(notices, "workflow_root", lambda: tmp_path)
    monkeypatch.setattr(notices, "now", lambda: datetime.fromisoformat(AT))
    folder = tmp_path / ".local-runs" / "daily-prediction-20261217-fund-002112"
    run = dict(scope=[CODE], checked_at=AT, owner_user_id="test", scope_hash=digest([CODE]), supplement_run_id="batch",
               scope_selection=dict(policy="SINGLE_HOLDING", fund_code=CODE),
               window=window(datetime.fromisoformat(CUT)))
    target = scope_of(run)
    save(folder / "run.json", run)
    ledger = folder / "supplement-funds" / (CODE + ".json")
    root = tmp_path / "news"
    path = root / "funds" / (CODE + ".json")
    receipt = root / "body-receipts" / CODE / (ARTICLE + ".json")
    (root / "raw").mkdir(parents=True)
    date = "2026-12-16"
    catalog = dict(ErrCode=0, PageIndex=1, TotalCount=1,
                   Data=[dict(FUNDCODE=CODE, ID=ARTICLE, PUBLISHDATEDesc=date, TITLE=TITLE)])
    body = dict(success=1, data=dict(art_code=ARTICLE, notice_date=date, notice_title=TITLE,
                                    notice_content=BODY, security=[{"stock": CODE}]))
    state = SimpleNamespace(scope=target, body=body, catalog=catalog, date=date, root=root, receipt=receipt,
                            status="SUCCEEDED", received=date + "T12:00:00+08:00", article=ARTICLE)

    def source(payload, url, params, instant):
        raw = canonical(payload).encode()
        checksum = sha256(raw).hexdigest()
        file = "raw/" + checksum + ".json"
        (root / file).write_bytes(raw)
        return dict(file=file, sha256=checksum, url=url, params=params, received_at=instant)

    def build(*, alter=None, originals=False):
        page = source(catalog, CATALOG_URL, dict(fundcode=CODE, pageIndex=1, pageSize=100, type=0),
                      "2026-12-17T00:36:00+08:00")
        archived = source(body, BODY_URL, dict(art_code=ARTICLE, show_all=1), state.received)
        entry = dict(id=ARTICLE, title=TITLE, published=state.date, catalog_source=page)
        item = dict(entry=entry, body=BODY, received_at=state.received, source=archived)
        dates = dict(start="2026-11-17", end="2026-12-17")
        news = dict(status=state.status, fund_code=CODE, errors=[], catalog_complete=True, coverage=dates,
                    started_at="2026-12-17T00:35:00+08:00", finished_at="2026-12-17T00:37:00+08:00",
                    items={ARTICLE: item})
        ref = "daily-notice:" + ARTICLE + ":" + archived["sha256"]
        if originals:
            doc = dict(id=ref, raw_sha256=archived["sha256"], raw_path=str(root / archived["file"]),
                       url=f"https://fund.eastmoney.com/gonggao/{CODE},{ARTICLE}.html", published_date=state.date,
                       available_at=state.received)
            obs = dict(coverage=dates, originals=[doc])
        else:
            obs = dict(ledger=str(path), coverage=dates, added_sources=[ref], publication_time_required=[])
        row = dict(status="REUSED_VERIFIED", field="NOTICES", attempted_at=AT, observations=obs, fund_code=CODE,
                   evidence_ref=str(ledger), required_date=run["window"]["base_nav_date"])
        if alter:
            alter(news, row)
        save(path, news, replace=True)
        save(receipt, archived, replace=True)
        save(ledger, dict(fund_code=CODE, job_id="batch", day="2026-12-17", window=run["window"], items=[row]),
             replace=True)
        return row

    state.build = build
    return state


@pytest.mark.parametrize("originals", [False, True])
def test_catalog_and_body_without_copying_text(sample, originals):
    row = sample.build(originals=originals)
    info = notices.coverage(sample.scope, row)
    assert info and info["catalog_pages"] == info["original_count"] == 1 and not info["terms_verified"]
    assert info["version"] == notices.coverage(sample.scope, row)["version"]
    assert BODY not in canonical(info) and TITLE not in canonical(info)


@pytest.mark.parametrize("item", ["unverified", "partial", "not_collected", "wrong_share", "old", "later",
                                  "no_source", "missing_article", "no_ledger", "wrong_basis", "wrong_sign",
                                  "fake_list", "changed_date", "future_item"])
def test_no_self_certification(sample, item):
    def alter(news, row):
        if item == "unverified":
            row["status"] = "REVIEW_REQUIRED"
        elif item == "partial":
            news["status"] = "PARTIAL_SUCCESS"
        elif item == "not_collected":
            news["catalog_complete"] = False
        elif item == "wrong_share":
            news["fund_code"] = "008888"
        elif item == "old":
            news["started_at"] = "2026-12-16T22:00:00+08:00"
        elif item == "later":
            news["finished_at"] = "2026-12-17T00:50:00+08:00"
        elif item == "no_source":
            del news["items"][ARTICLE]["source"]
        elif item == "missing_article":
            news["items"].clear()
        elif item == "no_ledger":
            row["observations"]["ledger"] = "other"
        elif item == "wrong_basis":
            news["items"][ARTICLE]["entry"]["catalog_source"]["params"]["type"] = 3
        elif item == "wrong_sign":
            news["items"][ARTICLE]["entry"]["catalog_source"]["sha256"] = "0" * 64
        elif item == "fake_list":
            row["observations"]["added_sources"] = []
        elif item == "changed_date":
            news["items"][ARTICLE]["entry"]["published"] = "2026-12-15"
        elif item == "future_item":
            row["attempted_at"] = "2026-12-17T00:44:00+08:00"

    assert notices.coverage(sample.scope, sample.build(alter=alter)) is None


@pytest.mark.parametrize("item", ["truncated", "bad_title", "wrong_code", "other_content", "missing_receipt",
                                  "other_batch", "late", "wrong_attachment"])
def test_original_cross_checks(sample, item):
    if item == "truncated":
        sample.catalog["TotalCount"] = 101
    elif item == "bad_title":
        sample.body["data"]["notice_title"] = "other"
    elif item == "wrong_code":
        sample.body["data"]["security"] = [{"stock": "008888"}]
    elif item == "other_content":
        sample.body["data"]["notice_content"] = BODY + "test"
    elif item == "late":
        sample.date = sample.catalog["Data"][0]["PUBLISHDATEDesc"] = sample.body["data"]["notice_date"] = "2026-12-17"
        sample.received = "2026-12-17T00:34:00+08:00"
    row = sample.build()
    if item == "missing_receipt":
        sample.receipt.unlink()
    elif item == "other_batch":
        state = deepcopy(sample.scope.keys())
        state["batch_id"] = "different"
        sample.scope = type(sample.scope)(**state)
    elif item == "wrong_attachment":
        row["evidence_ref"] = "anything"
    assert notices.coverage(sample.scope, row) is None


def test_same_day_exact_original_was_public_before_cutoff(sample):
    sample.date = sample.catalog["Data"][0]["PUBLISHDATEDesc"] = sample.body["data"]["notice_date"] = "2026-12-17"
    sample.received = "2026-12-17T00:29:00+08:00"
    assert notices.coverage(sample.scope, sample.build())["original_count"] == 1


@pytest.fixture
def merged(sample, monkeypatch):
    monkeypatch.setattr(evidence, "SOURCE_ROOT", sample.root)
    row = sample.build()
    path = Path(row["evidence_ref"])
    folder = path.parent.parent
    old = notices.coverage(sample.scope, row)
    assert old == notices.coverage(sample.scope, row, directory=folder)
    proof = folder / "worker-evidence" / CODE / "derived/notice-recheck.json"
    save(proof, dict(coverage=old), share_materials=False)
    body = read(sample.receipt)
    public = dict(article_id=ARTICLE, url=BODY_URL, raw_path=str(sample.root / body["file"]),
                  raw_sha256=body["sha256"], available_at=body["received_at"], published_date=sample.date)
    row.update(evidence_ref=str(proof), evidence_sha256=sha256(proof.read_bytes()).hexdigest(),
               information_cutoff=CUT, public_sources=[public])
    row["observations"]["coverage_check"] = old
    save(path, dict(read(path), items=[row]), replace=True)
    return SimpleNamespace(row=row, target=sample.scope, folder=folder, proof=proof, path=path, original=old)


def test_independent_notice_is_separate_from_current_ledger_and_legacy_replay(merged):
    first = merged.path.read_bytes()
    assert notices.coverage(merged.target, merged.row) is None
    result = notices.coverage(merged.target, merged.row, directory=merged.folder)
    assert result == merged.original and result["original_count"] == 1
    assert not result["terms_verified"] and merged.path.read_bytes() == first


@pytest.mark.parametrize("bad", ["wrong_fund", "other_batch", "changed_proof", "changed_summary", "raw_hash",
                                 "wrong_article", "wrong_time", "self", "missing_receipt", "unbound"])
def test_independent_notice_requires_same_scope_proof_and_complete_sources(merged, bad):
    row = merged.row
    if bad in {"wrong_fund", "other_batch"}:
        root = merged.folder if bad == "wrong_fund" else merged.folder.parent / "another-run"
        other = root / "worker-evidence" / ("008888" if bad == "wrong_fund" else CODE) / "derived/recheck.json"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(merged.proof.read_bytes())
        row["evidence_ref"] = str(other)
    elif bad == "changed_proof":
        merged.proof.write_bytes(merged.proof.read_bytes() + b" ")
    elif bad == "changed_summary":
        row["observations"]["coverage_check"]["original_count"] = 0
    elif bad == "raw_hash":
        row["public_sources"][0]["raw_sha256"] = "0" * 64
    elif bad == "wrong_article":
        row["public_sources"][0]["article_id"] = "AN202612161234567891"
    elif bad == "wrong_time":
        row["information_cutoff"] = AT
    elif bad == "self":
        row["evidence_ref"] = str(merged.path)
    elif bad == "missing_receipt":
        row["public_sources"] = []
    elif bad == "unbound":
        row["summary"] = "未写入清单的另一行"
    if bad != "unbound":
        save(merged.path, dict(read(merged.path), items=[row]), replace=True)
    assert notices.coverage(merged.target, row, directory=merged.folder) is None
