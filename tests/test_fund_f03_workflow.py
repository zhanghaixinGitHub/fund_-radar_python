"""从旧补件的实际查变回执经 F03 冻结、读回、纠错，全程只写隔离库。"""

from copy import deepcopy
from dataclasses import replace

import pytest
from app.commands.fund_daily_f03_review import gap
from app.repositories import fund_evidence_index as repo
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import correct, inspect_use
from app.services.fund_evidence_workflow import FreezePlan
from app.services.fund_f03_impact import report
from app.services.fund_f03_preparation import FactLayout, ResearchPlan

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, SYMBOL
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import packets
from test_fund_evidence_workflow import trial as trial


@pytest.fixture
def research(trial):
    s = trial
    ref, check = inspect_use(s.conn, s.scope, s.receipt)
    field = "CLOSE:" + SYMBOL
    row = dict(gap(field, "OCCURRED", {}, status="REUSED_VERIFIED"),
               event_at=check["published_at"], receipt_id=s.receipt, ref=check["raw_sha256"])
    layout = FactLayout(((field, ("index_points", SYMBOL), s.receipt),), (row,))

    def assemble(scope, records):
        facts, items = layout(scope, records)
        facts["calendar"] = dict(sessions=["2026-12-14", "2026-12-15"], last_completed="2026-12-15")
        return facts, items

    plan = FreezePlan(s.store, s.scope, (s.receipt,), "m1", "r1", "c1", ("NAV",), (s.result,))
    s.plan = ResearchPlan(plan, assemble)
    s.record = s.plan.enrich(s.packets["T1"]["input"])
    s.packets = packets(s.record)
    s.opts = dict(owner_hash=s.scope.owner_hash, fund_code=CODE, batch_id=s.scope.batch_id, captured_at=CHECKED,
                  expected_cutoff=CUTOFF, packets=s.packets)
    s.layout = layout
    assert s.version == ref["fact_version_id"]
    return s


def test_checked_fact_only_freezes_once_and_correction_is_targeted(research):
    s = research
    key = s.plan.freeze(**s.opts)
    count = len(s.store.root.objects)
    summary = {"funds": [dict(fund_code=CODE, evidence_manifest=key)]}
    assert s.plan.confirm(summary) == digest(s.record["f03_research"])
    assert s.plan.freeze(**s.opts) == key and count == len(s.store.root.objects)
    assert not report(s.record)["outputs"]["T1"]["eligible"]
    assert key in correct(s.conn, s.version, s.register(price=102))
    with pytest.raises(ValueError, match="INPUT_CHANGED"):
        s.plan.confirm(summary)
    assert s.store.replay(s.scope, key)["changed_inputs"] == [s.version]


@pytest.mark.parametrize("horizon", ["T5_V1", "T20_V1", "M6_V1"])
def test_derived_fact_cannot_change_between_periods(research, horizon):
    s = research
    obj = s.packets[horizon]
    obj["input"]["data"]["f03_research"]["analysis_hash"] = digest("modified")
    obj["input_hash"] = digest(obj["input"])
    with pytest.raises(ValueError, match="PERIOD_INPUT_CHANGED"):
        s.plan.freeze(**s.opts)
    assert repo.versions(s.conn, "MANIFEST", s.scope.keys()) == []


@pytest.mark.parametrize("change", ["field", "private", "foreign", "pending", "date"])
def test_layout_rejects_wrong_field_owner_reference_or_publication(research, change):
    s = research

    def altered(scope, records):
        if change == "field":
            return replace(s.layout, slots=(("different", ("point",), s.receipt),))(scope, records)
        if change == "private":
            return replace(s.layout, slots=(("CLOSE:" + SYMBOL, ("owner_scope",), s.receipt),))(scope, records)
        facts, items = deepcopy(s.plan.assemble(scope, records))
        if change == "foreign":
            items[0]["ref"] = digest("not the actual reference")
        if change == "pending":
            del items[0]["receipt_id"]
        if change == "date":
            facts["index_points"][SYMBOL]["published_at"] = "2026-12-15T09:00:00+08:00"
        return facts, items

    with pytest.raises(ValueError, match="LAYOUT|ITEM_BINDING|UNMAPPED_RECEIPT|PUBLICATION_BINDING"):
        replace(s.plan, assemble=altered).identity()
