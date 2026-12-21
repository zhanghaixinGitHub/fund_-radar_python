"""固定计划、单日及多期入口、跳过和损坏边界。"""

from dataclasses import replace

import pytest
from app.services import prediction_trial_v2
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_review import prepare_daily_review
from app.services.fund_f04_brief import _check_trial, _compact, _metrics, _targets

from test_fund_evidence_quotes import CODE
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import trial as trial
from test_fund_f03_workflow import research as research
from test_fund_f04_brief import shadow as shadow


@pytest.mark.parametrize("field", ["model_version", "rule_version", "calculation_version", "pending", "results",
                                   "receipts", "source_hash"])
def test_wrong_frozen_plan_or_original_cannot_be_relabelled(shadow, field):
    s = shadow
    if field == "source_hash":
        s.frozen["funds"][0][field] = digest("other")
    else:
        value = "other" if field.endswith("version") else (digest("other"),)
        s.plan = replace(s.plan, plan=replace(s.plan.plan, **{field: value}))
    with pytest.raises(ValueError, match="PLAN_CHANGED|FROZEN_SOURCE"):
        s.make_brief()
    assert not s.archive.root.exists()


def test_missing_field_object_breaks_profile_and_expansion(shadow):
    s = shadow
    packet = s.make_brief()["packet"]
    path = next(s.archive.root.glob("*/objects/*/*.json"))
    path.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="CHANGED"):
        s.reader.compare(s.plan, s.frozen, packet)
    with pytest.raises(ValueError, match="CHANGED"):
        s.archive.versions(s.scope, packet["profile"])


def test_no_full_series_and_no_secret_in_expansion():
    data = {"market": [{"accessToken": "secret", "price": i} for i in range(12)],
            "article": {"account": "PRIVATE", "html": "secret", "text": "公开条款" * 180}}
    assert _compact(data, expand=True) == {"market": [{"price": i} for i in range(12)],
                                           "article": {"text": "公开条款" * 180}}
    dates = [f"2026-10-{n:02d}" for n in range(1, 31)]
    assert _metrics({"missing_dates": dates})["missing_dates"] == dict(
        count=30, first=dates[0], last=dates[-1], digest=digest(dates))


@pytest.mark.parametrize("origin", ["window", "calendar_evidence"])
def test_single_date_and_sibling_clocks_must_match(shadow, origin):
    base, end = "2026-12-15", "2026-12-16"
    for key, row in shadow.packets.items():
        if key == "T1":
            row["input"][origin] = (dict(base_nav_date=base, target_nav_date=end) if origin == "window"
                                    else dict(base_date=base, target_date=end))
        else:
            row["input"]["dates"].update(baseNavDate=base, startDate=end)
    assert _targets(shadow.packets)["T1"] == dict(base=base, target=end, status="BOUND")
    shadow.packets["T20_V1"]["input"]["dates"]["baseNavDate"] = end
    with pytest.raises(ValueError, match="WINDOW"):
        _targets(shadow.packets)


@pytest.mark.parametrize("fault", ["none", "owner", "source", "T5_V1", "T20_V1", "M6_V1"])
def test_bound_prepared_entry_and_every_original(shadow, tmp_path, monkeypatch, fault):
    from app.services import fund_exposure_common

    s = shadow
    manifest = dict(inventory=dict(owner_hash=digest("other") if fault == "owner" else s.scope.owner_hash,
                                   scope=[CODE]),
                    selection=[dict(fund_code=CODE)])
    monkeypatch.setattr(fund_exposure_common, "read", lambda *_: manifest)
    packet = dict(fund_code=CODE, source_kind="FROZEN", source_path="source", source_hash=digest(s.packets["T1"]),
                  periods={k: dict(source_path=k, source_hash=digest(v)) for k, v in s.packets.items()})
    s.frozen["funds"][0].update(source_hash=packet["source_hash"], source_path="source")
    if fault in packet["periods"]:
        packet["periods"][fault]["source_hash"] = digest("other")
    elif fault == "source":
        packet["source_path"] = "other"
    monkeypatch.setattr(prediction_trial_v2, "checked_input", lambda *_: (packet, s.packets["T1"]["input"]))
    if fault == "none":
        _check_trial(tmp_path, s.scope, s.frozen, s.packets)
        assert s.reader.prepare(s.plan, s.frozen, trial=tmp_path)["compared"]["trial_checked"]
    else:
        with pytest.raises(ValueError, match="TRIAL"):
            s.reader.prepare(s.plan, s.frozen, trial=tmp_path)
        assert not s.archive.root.exists()


@pytest.mark.parametrize("wrong", ["zero", "foreign", "fund"])
def test_original_entry_stops_before_any_identity_or_freeze(shadow, tmp_path, monkeypatch, wrong):
    from app.services import fund_daily_review

    s = shadow
    request = dict(owner_hash=s.scope.owner_hash, fund_code=CODE, window={}, policy_hash="", materials_hash="",
                   materials_input_hash="")
    monkeypatch.setattr(fund_daily_review, "read", lambda *_: request)
    if wrong == "zero":
        s.account["units"] = 0
        result = prepare_daily_review(tmp_path, dict(path="mock"), research=s.plan, shadow=s.reader)
        assert result["preparation_status"] == "NO_POSITIVE_HOLDING"
    else:
        request["owner_hash" if wrong == "foreign" else "fund_code"] = "other"
        with pytest.raises(ValueError, match="REQUEST_SCOPE"):
            prepare_daily_review(tmp_path, dict(path="mock"), research=s.plan, shadow=s.reader)
    assert not s.reads and not s.archive.root.exists()


def test_ordinary_data_may_not_differ_between_horizons(shadow):
    shadow.packets["M6_V1"]["input"]["data"]["ordinary_earnings"] = "other"
    with pytest.raises(ValueError, match="PERIOD_INPUT_CHANGED"):
        shadow.plan.check_periods(shadow.packets)


@pytest.mark.parametrize("case", ["other", "empty", "held"])
def test_default_position_source_only_reads_current_owner(tmp_path, monkeypatch, shadow, case):
    from app.commands import fund_prediction_followthrough
    from app.services import fund_exposure_common
    from app.services.fund_f04_brief import ShadowReview

    monkeypatch.setattr(fund_exposure_common, "PROJECT", tmp_path)
    monkeypatch.setattr(fund_exposure_common, "now", shadow.store.clock)
    owner = tmp_path / ".local-runs/automation-owner/account.json"
    owner.parent.mkdir(parents=True)
    owner.write_text('{"owner_user_id":"other"}' if case == "other" else '{"owner_user_id":"owner"}')
    called = []

    def check(_, who):
        called.append(who)
        return [CODE] if case == "held" else []

    monkeypatch.setattr(fund_prediction_followthrough, "owner_scope", check)
    reader = ShadowReview(shadow.archive)
    if case == "other":
        with pytest.raises(ValueError, match="HOLDING_OWNER"):
            reader.prepare(shadow.plan, shadow.frozen)
        assert not called and not shadow.reads
    elif case == "empty":
        assert reader.prepare(shadow.plan, shadow.frozen)["status"] == "NO_POSITIVE_HOLDING"
        assert called == ["owner"] and not shadow.reads
    else:
        observed = reader.prepare(shadow.plan, shadow.frozen)
        assert called == ["owner"] and observed["packet"]["holding"]["status"] == "ADVICE_ONLY"
