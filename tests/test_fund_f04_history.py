"""F04 只读对照测试。各类异常仅在测试目录或内存演练，不打开真实旧批次。"""

import json
from copy import deepcopy
from hashlib import sha256

import pytest
from app.services import fund_f04_history as history
from app.services.direction_1d_protocol import canonical, digest

CODE = "017437"
TEXT = "报告附注，历史区间风险，另一段信息，历史区间风险"
QUOTE = dict(kind="DOCUMENT", ref="doc", text="历史区间风险")


def _packet(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = canonical(dict(payload=value, hash=digest(value))).encode()
    path.write_bytes(raw)
    return digest(value), sha256(raw).hexdigest()


def _data():
    return dict(fund_code=CODE, information_cutoff=history.CUTOFF, as_of="2026-12-16T08:30:00+08:00",
                report=dict(endDate="2026-09-30", publishedDate="2026-10-20"),
                documents=[dict(id="doc", body=TEXT, kind="REPORT")],
                companies=[dict(code="ABC", weight_pct="5.12", financials={"not_in_brief": 123})],
                market={"NDX": {"date": "2026-12-15", "close": "100"}}, nav=[], facts={})


@pytest.fixture
def case(tmp_path, monkeypatch):
    data = _data()
    root = tmp_path / ".local-runs" / f"daily-prediction-20261216-fund-{CODE}" / "analysis" / CODE / "version"
    trial = dict(fund_code=CODE, source_kind="FROZEN", source_cutoff=data["as_of"],
                 captured_at="2026-12-16T08:31:00+08:00", periods={})
    for horizon in history.PERIODS:
        path = root / "sources/funds" / CODE / horizon / "input.json"
        value = data if horizon == "T1" else dict(data=data, dates=dict(horizonId=horizon))
        fmt = "CODEX_FUND_INPUT_V1" if horizon == "T1" else "CODEX_COMPREHENSIVE_MULTI_V1"
        version, _ = _packet(path, dict(format=fmt, input=value, input_hash=digest(value)))
        info = dict(source_path=str(path), source_hash=version)
        trial["periods"][horizon] = dict(status="RESOLVED")
        if horizon == "T1":
            trial.update(info)
        else:
            trial["periods"][horizon].update(info)
    packet_hash, _ = _packet(root / "trial/inputs" / f"{CODE}.json", trial)
    reading = [dict(kind="DOCUMENT", ref="doc", start=TEXT.rfind(QUOTE["text"]), end=len(TEXT))]
    reviews = [dict(horizon=h, packet_hash=packet_hash, policy_hash="policy", fund_code=CODE,
                    decision="ABSTAIN", factors=[dict(id="f", quotes=[QUOTE], coverage_refs=["doc"])],
                    dominant_factors=[], strongest_counter=["f"], reading=reading,
                    checks=dict(pricing=dict(refs=["doc"])), limitations=["证据仍待补齐"])
               for h in history.PERIODS]
    raw = canonical(reviews).encode()
    (root / "trial/reviews.json").write_bytes(raw)
    frozen = dict(fund_code=CODE, time_context=dict(cutoff=data["as_of"]), source_hash=trial["source_hash"],
                  source_path=trial["source_path"], legacy_material_gaps=["原有缺项"])
    _, freeze_hash = _packet(root / "sources/freeze-summary.json", dict(
        production_publication=False, owner_hash=digest("owner"), frozen_count=1, funds=[frozen],
        captured_at=data["as_of"], policy_hash="policy"))
    _packet(root.parents[2] / "run.json", dict(owner_user_id="owner", scope=[CODE], scope_hash=digest([CODE])))
    account = tmp_path / ".local-runs/automation-owner/account.json"
    account.parent.mkdir()
    account.write_text('{"owner_user_id":"owner"}')
    monkeypatch.setattr(history, "PINS", {CODE: ("version", freeze_hash, sha256(raw).hexdigest())})
    monkeypatch.setattr(history, "PROJECT", tmp_path)
    monkeypatch.setattr(history, "validate_reading_evidence", lambda *_: None)
    return root


def test_account_binding_precedes_old_information_and_reviews(case, monkeypatch):
    _packet(case.parents[2] / "run.json", dict(owner_user_id="other", scope=[CODE], scope_hash=digest([CODE])))
    monkeypatch.setattr(history, "_source", lambda *_: pytest.fail("read other owner"))
    with pytest.raises(ValueError, match="OWNER"):
        history.historical()


def test_historical_only_uses_frozen_paths_and_produces_no_answers(case):
    writes = {p: p.stat().st_mtime_ns for p in case.rglob("*") if p.is_file()}
    report = history.historical()
    assert history.historical() == report
    assert writes == {p: p.stat().st_mtime_ns for p in writes}
    assert report["full_bytes"] == sum(p.stat().st_size for p in case.glob(f"sources/funds/{CODE}/*/input.json"))
    item = report["funds"][CODE]
    assert item["recorded_cutoff"] == "2026-12-16T00:30:00+08:00"
    assert item["prepared_at"] == "2026-12-16T08:30:00+08:00"
    assert report["evidence_eligible"] is False and report["production_accepted"] == 0
    assert item["distinct_excerpts"] == item["reading_references"] == item["legacy_gaps"] == 1
    assert item["review_equal"] == 4 and item["omitted_review_fields"] == []
    assert "ABSTAIN" not in canonical(report) and "历史区间" not in canonical(report)
    assert "5.12" not in canonical(report) and str(case) not in canonical(report)


@pytest.mark.parametrize("file", ["sources/freeze-summary.json", "trial/reviews.json",
                                  f"trial/inputs/{CODE}.json", *(f"sources/funds/{CODE}/{h}/input.json"
                                                                 for h in history.PERIODS)])
def test_modified_file_rejected_even_when_rehashed(case, file):
    path = case / file
    obj = json.loads(path.read_bytes())
    if isinstance(obj, list):
        obj[0]["decision"] = "UP"
        path.write_bytes(canonical(obj).encode())
    else:
        _packet(path, {**obj["payload"], "owner_hash": "another-owner"})
    with pytest.raises(ValueError, match="PIN|PACKET"):
        history.historical()


def test_mismatched_cutoff_and_other_scope_never_accepted(case):
    data, trial, *_ = history._load(CODE)
    path = case / "sources/funds" / CODE / "T1/input.json"
    for change in (dict(information_cutoff="2026-12-16T07:00:00+08:00"), dict(fund_code="008888")):
        value = dict(data, **change)
        trial["source_hash"], _ = _packet(path, dict(format="CODEX_FUND_INPUT_V1", input=value,
                                                    input_hash=digest(value)))
        with pytest.raises(ValueError, match="CUTOFF"):
            history._source(case, CODE, trial, "T1", None)
    trial["source_path"] = str(case / "unrelated.json")
    with pytest.raises(ValueError, match="LOCATION"):
        history._source(case, CODE, trial, "T1", None)


@pytest.mark.parametrize("problem", ["late", "cross_reference", "no_body", "factor", "duplicate"])
def test_quotes_must_remain_in_each_period_reading(case, problem):
    data, trial, reviews, gaps, _ = history._load(CODE)
    row = reviews[-1]
    if problem == "late":
        row["reading"][0]["start"] += 1
    elif problem == "cross_reference":
        row["checks"]["pricing"]["refs"] = ["other"]
    elif problem == "no_body":
        data["documents"][0]["body"] = ""
    elif problem == "factor":
        row["strongest_counter"] = ["not-in-this-period"]
    else:
        data["documents"].append(deepcopy(data["documents"][0]))
    with pytest.raises(ValueError, match="F04_HISTORY_"):
        history._compare(data, trial, reviews, gaps)


@pytest.mark.parametrize("error", [FileNotFoundError("other path"), ValueError("DAILY_MARKET_ORIGINAL_MISMATCH"),
                                   ValueError("sensitive information")])
def test_original_not_verified_separates_history_from_current_permission(case, monkeypatch, error):
    def reject(*_):
        raise error

    monkeypatch.setattr(history, "validate_reading_evidence", reject)
    report = history.historical()
    assert report["review_equal"] == 4 and report["evidence_checked"] == 0
    assert sum(report["funds"][CODE]["evidence_failures"].values()) == 1
    assert "sensitive" not in canonical(report) and "other path" not in canonical(report)


def test_io_errors_not_treated_as_source_issues(case, monkeypatch):
    def fail(*_):
        raise OSError("storage")

    monkeypatch.setattr(history, "validate_reading_evidence", fail)
    with pytest.raises(OSError, match="storage"):
        history.historical()


@pytest.mark.parametrize("error", ["dropped", "moved", "changed"])
def test_excerpt_integrity_and_repeated_text(error):
    key = "DOCUMENT", "doc"
    spans = {key: [(TEXT.rfind(QUOTE["text"]), len(TEXT))]}
    excerpts = {}
    encoded = history._encode(QUOTE, spans, {key: TEXT}, excerpts)
    assert history._decode(encoded, excerpts, {key: TEXT}) == QUOTE
    item = excerpts[digest(QUOTE)]
    assert item["offset"] == TEXT.rfind(QUOTE["text"])
    if error == "dropped":
        excerpts.clear()
    elif error == "moved":
        item["offset"] += 1
    else:
        item["quote"] = dict(QUOTE, text="新资料")
    with pytest.raises(ValueError, match="EXCERPT"):
        history._decode(encoded, excerpts, {key: TEXT})


def test_separate_history_report_never_overwrites(case, tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.prediction_trial_v2.storage_check", lambda *_: None)
    first = history.write_report()
    assert history.write_report() == first
    path = tmp_path / ".local-runs/daily-recovery/reports/2026-12-17/f04-history.json"
    assert sha256(path.read_bytes()).hexdigest() == first["sha256"]
    path.write_text("previous", encoding="utf-8")
    with pytest.raises(ValueError, match="REPORT_MISMATCH"):
        history.write_report()
    assert path.read_bytes() == b"previous"
