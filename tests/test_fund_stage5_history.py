"""只用临时同版小包。T17 先锁输入、后对旧答案，不能升级历史材料。"""

import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_stage5_context as context
from app.services import fund_stage5_history as replay
from app.services.direction_1d_protocol import canonical, digest

CODES = ("002112", "008888", "017437")
WHEN = "2026-12-15T18:22:03+08:00"
CAPTURE = "2026-12-16T11:11:00+08:00"


def emit(path, value, *, packed=False):
    obj = dict(payload=value, hash=digest(value)) if packed else value
    raw = canonical(obj).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def document(key, **kw):
    body = "private_excerpt_" + key
    return dict(dict(id=key, body=body, kind="REPORT", url="https://example.invalid/report",
                     body_hash=digest(body), source_hash=digest(body), body_scope="FULL_TEXT",
                     available_at=WHEN, published_at=WHEN, published_date="2026-12-15"), **kw)


def source(code):
    docs = [document("early"), document("late", available_at=CAPTURE), document("private", kind="ACCOUNT_SNAPSHOT"),
            document("directory", evidence_eligible=False), document("aux", official_intraday_observation=True)]
    facts = {key: dict(source_refs=[key], text="fact_" + key) for key in ("early", "late", "private")}
    facts = {"fact_" + k: v for k, v in facts.items()}
    return dict(fund_code=code, information_cutoff=replay.old.CUTOFF, as_of=CAPTURE, documents=docs, facts=facts)


def answer(code, horizon, packet):
    quote = dict(kind="DOCUMENT", ref="early", text="private_excerpt_early")
    late = dict(kind="DOCUMENT", ref="late", text="private_excerpt_late")
    reading = [dict(kind="DOCUMENT", ref=q["ref"], start=0, end=len(q["text"])) for q in (quote, late)]
    return dict(fund_code=code, horizon=horizon, packet_hash=packet, policy_hash=digest("policy"),
                reading=reading, classification=dict(proofs=[quote]), checks={"counter_search": dict(refs=["early"])},
                factors=[dict(id="one", quotes=[quote]), dict(id="two", quotes=[quote],
                                                              price_observations=[dict(quote=late)])],
                dominant_factors=["one"], strongest_counter=["two"], scenarios=[dict(refs=["early", "late"])],
                sensitivity_cases=[dict(refs=["early"])], change_conditions=["private_change_condition"],
                recovery_conditions=[], abstention_reasons=[], limitations=["private_impact"],
                counter_search_result="recorded", counter_search_scope="recorded",
                period_assessment=dict(missing_effect="private_gap_reason"))


@pytest.fixture
def sample(tmp_path, monkeypatch):
    owner = "customer_never_export"
    monkeypatch.setattr(replay.old, "PROJECT", tmp_path)
    account = tmp_path / ".local-runs/automation-owner/account.json"
    emit(account, dict(owner_user_id=owner))
    history, pins, roots = {}, {}, {}
    for code in CODES:
        run = tmp_path / ".local-runs" / ("daily-prediction-20261216-fund-" + code)
        root = run / "analysis" / code / digest(code)
        roots[code] = root
        state = dict(owner_user_id=owner, scope=[code], scope_hash=digest([code]), scope_selection=dict(
            policy="SINGLE_HOLDING", fund_code=code, ranked=[dict(fund_code=code)]))
        state_hash = emit(run / "run.json", state, packed=True)
        data, periods = source(code), {}
        for period in replay.old.PERIODS:
            path = root / "sources/funds" / code / period / "input.json"
            value = data if period == "T1" else dict(data=data, dates=dict(horizonId=period))
            fmt = "CODEX_FUND_INPUT_V1" if period == "T1" else "CODEX_COMPREHENSIVE_MULTI_V1"
            packet = dict(format=fmt, input=value, input_hash=digest(value))
            emit(path, packet, packed=True)
            periods[period] = dict(source_path=str(path), source_hash=digest(packet), status="FROZEN",
                                   end_date="2026-12-31", nominal_end_date="2026-12-31")
        first = periods["T1"]
        trial = dict(fund_code=code, format="FUND_PREDICTION_V2_TRIAL_INPUT", source_kind="FROZEN", periods=periods,
                     source_cutoff=CAPTURE, captured_at=CAPTURE, source_path=first["source_path"],
                     source_hash=first["source_hash"])
        trial_pin = emit(root / "trial/inputs" / (code + ".json"), trial, packed=True)
        row = dict(trial, time_context=dict(cutoff=CAPTURE), legacy_material_gaps=["legacy_gap"])
        frozen = dict(owner_hash=digest(owner), production_publication=False, directions_generated=0,
                      frozen_count=1, funds=[row], policy_hash=digest("policy"), captured_at=CAPTURE)
        freeze_pin = emit(root / "sources/freeze-summary.json", frozen, packed=True)
        reviews = [answer(code, h, digest(trial)) for h in replay.old.PERIODS]
        review_pin = emit(root / "trial/reviews.json", reviews)
        history[code] = (digest(code), freeze_pin, review_pin)
        pins[code] = state_hash, trial_pin
    monkeypatch.setattr(replay, "PINS", pins)
    monkeypatch.setattr(replay.old, "PINS", history)
    return SimpleNamespace(roots=roots, account=account, pins=history)


def test_three_inputs_projected_and_verified_before_first_answer(sample, monkeypatch):
    events = []
    verify, read = context.verify_ordinary, replay.old._read

    def observe(data, summary):
        events.append(("projected", data["fund_code"]))
        return verify(data, summary)

    def monitor(path, **kwargs):
        if path.name == "reviews.json":
            events.append(("answer", path.parents[2].name))
        return read(path, **kwargs)

    monkeypatch.setattr(context, "verify_ordinary", observe)
    monkeypatch.setattr(replay.old, "_read", monitor)
    first = replay.run()
    assert events == [(action, code) for action in ("projected", "answer") for code in CODES]
    assert replay.run() == first
    assert first["status"] == "HISTORICAL_ONLY" and not first["switch_approved"]
    assert first["current_batch_verified"] is False and first["production_accepted"] == 0
    for row in first["funds"].values():
        assert row["ordinary_bytes"] < row["base_bytes"] < row["full_bytes"]
        assert row["indexed_candidates"] == 2 and row["indexed_and_checked"] == 1
        assert row["original_audit"] == {"SOURCE_CHECKED": 2} and row["excluded_reading_references"] == {"LATE": 1}
        assert row["verified_precutoff_receipts"] == 0 and row["reviewed_periods"] == 4
        assert row["ordinary_equivalence"] == row["positive_share_snapshot"] == "UNPROVEN"
        for period in row["periods"].values():
            assert period["dominant"]["source_checked"] == 1
            assert period["counter"]["source_checked"] == period["scenarios"]["in_index"] == 0
            assert period["quotes"] == dict(total=4, in_index=3, source_checked=3)
            assert period["change_conditions"] == dict(total=1, literal_in_ordinary=0)
    for value in ("private_", "http", "customer_never_export", "legacy_gap_reason", str(sample.account)):
        assert value not in canonical(first)


def test_changed_answer_cannot_change_selection_or_fill_historical_conditions(sample):
    code = CODES[0]
    prior = replay._prepare(code)
    path = sample.roots[code] / "trial/reviews.json"
    reviews = json.loads(path.read_bytes())
    for r in reviews:
        r["factors"][1]["price_observations"] = []
        r["change_conditions"] *= 2
    version, freeze, _ = sample.pins[code]
    sample.pins[code] = (version, freeze, emit(path, reviews))
    after = replay._prepare(code)
    assert after["info"] == prior["info"] and after["slots"] == prior["slots"]
    row = replay._compare(after)["periods"]["T1"]
    assert row["change_conditions"] == dict(total=2, literal_in_ordinary=0)
    assert row["counter"]["source_checked"] == 1


@pytest.mark.parametrize("issue", ["owner", "absent", "trial", "freeze", "changed_period", "review",
                                   "packet", "quote", "factor", "field_ref", "span"])
def test_unproved_freeze_or_review_never_uses_another_version(sample, issue):
    code = CODES[0]
    root = sample.roots[code]
    expected = "FREEZE_UNPROVEN"
    if issue == "owner":
        emit(sample.account, dict(owner_user_id="someone_else"))
    elif issue == "absent":
        sample.pins[code] = (digest("missing"), *sample.pins[code][1:])
    elif issue == "trial":
        emit(root / "trial/inputs" / (code + ".json"), {"different": True}, packed=True)
    elif issue == "freeze":
        emit(root / "sources/freeze-summary.json", {"owner": "changed"}, packed=True)
    elif issue == "changed_period":
        emit(root / "sources/funds" / code / "M6_V1/input.json", {"changed": True}, packed=True)
    else:
        expected = "REVIEW_UNPROVEN"
        version, freeze, _ = sample.pins[code]
        path = root / "trial/reviews.json"
        answers = json.loads(path.read_bytes())
        row = answers[0]
        if issue == "review":
            answers.pop()
        elif issue == "packet":
            row["packet_hash"] = digest("another")
        elif issue == "quote":
            row["classification"]["proofs"][0]["text"] = "not_in_the_frozen_source"
        elif issue == "factor":
            row["strongest_counter"] = ["absent"]
        elif issue == "field_ref":
            row["checks"]["counter_search"]["refs"] = ["other_source"]
        else:
            row["reading"][0]["end"] = 0
        sample.pins[code] = (version, freeze, emit(path, answers))
    output = replay.run()
    assert output["status"] == "INCOMPLETE" and output["funds"][code]["status"] == expected
    other = "FREEZE_UNPROVEN" if issue == "owner" else "HISTORICAL_ONLY"
    assert output["funds"][CODES[1]]["status"] == other


@pytest.mark.parametrize("failure,expected", [(ValueError("COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE"), "DIRECTORY"),
                                               (FileNotFoundError(), "MISSING_ORIGINAL"),
                                               (ValueError("sensitive_path"), "ORIGINAL_UNPROVEN")])
def test_origin_failure_is_counted_without_exposing_text_or_changing_index(sample, monkeypatch, failure, expected):
    def broken(*_args):
        raise failure

    monkeypatch.setattr(replay, "validate_reading_evidence", broken)
    data = replay.run()
    row = data["funds"][CODES[0]]
    assert row["original_audit"] == {expected: 2}
    assert row["indexed_references"] == 1 and row["indexed_and_checked"] == 0
    assert "sensitive_path" not in canonical(data)


def test_nonrecoverable_io_propagates(sample, monkeypatch):
    def broken(*_args):
        raise OSError("STORAGE_FAILURE")

    monkeypatch.setattr(replay, "_audit", broken)
    with pytest.raises(OSError, match="STORAGE_FAILURE"):
        replay.run()
