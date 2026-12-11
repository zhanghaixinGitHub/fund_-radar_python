from types import SimpleNamespace

import httpx
import pytest
from app.services import fund_daily_advice as advice


class Connection:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, statement, parameters):
        return SimpleNamespace(scalar_one=lambda: {
            "fundCode": parameters["code"], "strategyVersion": advice.VERSION,
            "reportId": "saved", "adviceState": "INSUFFICIENT", "decision": None,
        })


class Engine:
    def connect(self):
        return Connection()

    def dispose(self):
        pass


def test_pending_new_period_does_not_accept_complete_advice_from_old_inputs(monkeypatch):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: ["001632"])
    calls = []
    value = {"fundCode": "001632", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "READY", "decision": "HOLD"}
    class Saved(Connection):
        def execute(self, statement, parameters):
            return SimpleNamespace(scalar_one=lambda: value)
    class SavedEngine(Engine):
        def connect(self):
            return Saved()
    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, request=httpx.Request("POST", url), json=value)
    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), owner="owner",
                              client=SimpleNamespace(post=post))
    result = advice.generate_advice(backend, ["001632"], {"001632": [{"step": "MONTHLY_RATING"}]},
                                    engine_factory=SavedEngine)
    assert len(calls) == 1
    assert result["counts"] == {"WAITING_INPUTS": 1}
    assert result["reports_read_back"] == 1 and result["status"] == "ACTION_REQUIRED"


def test_pending_inputs_still_save_qualified_risk_reduction_without_closing_gaps(monkeypatch):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: ["001632"])
    value = {"fundCode": "001632", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "QUALIFIED", "decision": "REDUCE", "missingOptionalFactors": ["本期评分仍缺项"]}
    class Saved(Connection):
        def execute(self, statement, parameters):
            return SimpleNamespace(scalar_one=lambda: value)
    class SavedEngine(Engine):
        def connect(self):
            return Saved()
    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), owner="owner",
        client=SimpleNamespace(post=lambda url, **kwargs: httpx.Response(
            200, request=httpx.Request("POST", url), json=value)))
    result = advice.generate_advice(backend, ["001632"], {"001632": [{"step": "MONTHLY_RATING"}]},
                                   engine_factory=SavedEngine)
    assert result["counts"] == {"QUALIFIED": 1}
    assert result["reports_read_back"] == 1 and result["status"] == "ACTION_REQUIRED"
    assert result["items"][0]["pending_dependencies"] == [{"step": "MONTHLY_RATING"}]
    assert result["items"][0]["current_period_complete"] is False


def test_saved_report_is_not_current_when_authoritative_input_check_changed():
    saved = {"fundCode": "001632", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "QUALIFIED", "decision": "REDUCE"}
    class ReadConnection(Connection):
        def execute(self, statement, parameters):
            return SimpleNamespace(scalar_one_or_none=lambda: saved)
    class ReadEngine(Engine):
        def connect(self):
            return ReadConnection()
    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"),
        get=lambda url: {**saved, "applicability": "CHANGED"})
    receipt = {"items": [{"fund_code": "001632", "report_id": "saved", "decision": "REDUCE",
                          "advice_state": "QUALIFIED", "status": "QUALIFIED"}]}
    row = advice.read_saved_advice("owner", receipt, backend=backend, engine_factory=ReadEngine)[0]
    assert row["read_back"] is True and row["inputs_current"] is False
    assert row["applicability"] == "CHANGED"


@pytest.mark.parametrize(("decision", "action"), [("HOLD", "继续持有，暂缓加仓"),
                                                     ("REDUCE", "考虑减仓，先核对操作条件"),
                                                     ("AVOID", "暂缓操作")])
def test_single_fund_readback_requires_current_company_evidence_and_complete_body(decision, action):
    evidence = {"fundCode": "008888", "releaseId": "release", "sourceCutoff": "2026-12-04T00:30:00+08:00",
                "holdingAsOf": "2026-09-30", "coveragePct": "50.00",
                "companies": [{"stockCode": str(index), "name": f"重仓公司{index}", "impact": "影响",
                               "weightPct": "5.00", "reason": "经营回款经核实"} for index in range(10)]}
    brief = {**evidence, "action": action, "reasons": ["当时事实"], "reconsider": "资金条件变化后复核"}
    saved = {"fundCode": "008888", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "READY", "decision": decision, "predictionSnapshot": {"adviceEvidence": evidence},
             "adviceBrief": brief, "reassessmentConditions": [brief["reconsider"]],
             "diagnosisSnapshot": {"disclosedOverlap": {"checked": False}}}
    receipt = {"items": [{"fund_code": "008888", "report_id": "saved", "decision": decision,
                          "advice_state": "READY", "status": "READY"}]}

    class ReadConnection(Connection):
        def execute(self, statement, parameters):
            return SimpleNamespace(scalar_one_or_none=lambda: saved)

    class ReadEngine(Engine):
        def connect(self):
            return ReadConnection()

    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"),
                              get=lambda url: {**saved, "applicability": "CURRENT"})
    current = advice.read_saved_advice("owner", receipt, backend=backend, engine_factory=ReadEngine,
                                      announcement_date="2026-12-04")[0]
    stale = advice.read_saved_advice("owner", receipt, backend=backend, engine_factory=ReadEngine,
                                    announcement_date="2026-12-05")[0]
    assert current["announcement_evidence_current"]
    assert current["advice_body_current"]
    assert not stale["announcement_evidence_current"]
    assert not stale["advice_body_current"]
    for missing in ("adviceBrief", "diagnosisSnapshot", "reassessmentConditions"):
        removed = saved.pop(missing)
        partial = advice.read_saved_advice("owner", receipt, backend=backend, engine_factory=ReadEngine,
                                          announcement_date="2026-12-04")[0]
        assert partial["announcement_evidence_current"]
        assert not partial["advice_body_current"]
        saved[missing] = removed


def test_one_fund_failure_does_not_prevent_other_funds_database_readback(monkeypatch):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: ["001632", "006730"])

    def post(url, **kwargs):
        code = url.split("/")[-2]
        response = httpx.Response(503 if code == "001632" else 200, request=httpx.Request("POST", url), json={
            "fundCode": code, "strategyVersion": advice.VERSION,
            "reportId": "saved", "adviceState": "INSUFFICIENT", "decision": None,
        })
        return response

    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), owner="owner",
                              client=SimpleNamespace(post=post))
    result = advice.generate_advice(backend, ["001632", "006730"], {}, engine_factory=Engine)
    assert result["counts"] == {"FAILED": 1, "INSUFFICIENT": 1}
    assert result["items"][1]["read_back"] is True


def test_qualified_direction_is_not_misreported_as_no_advice(monkeypatch):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: ["013275"])
    value = {"fundCode": "013275", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "QUALIFIED", "decision": "REDUCE", "missingOptionalFactors": [],
             "executionConstraints": ["基准日正式净值用于到期核对预测。"]}
    class Saved(Connection):
        def execute(self, statement, parameters):
            return SimpleNamespace(scalar_one=lambda: value)
    class SavedEngine(Engine):
        def connect(self):
            return Saved()
    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), owner="owner",
        client=SimpleNamespace(post=lambda url, **kwargs: httpx.Response(
            200, request=httpx.Request("POST", url), json=value)))
    result = advice.generate_advice(backend, ["013275"], {}, engine_factory=SavedEngine)
    assert result["counts"] == {"QUALIFIED": 1} and result["actionable_count"] == 1
    assert result["items"][0]["execution_constraints"] == value["executionConstraints"]


@pytest.mark.parametrize("decision,conditions", [
    ("HOLD", ["五日和二十日均转跌后复核"]),
    ("AVOID", ["资金和持仓缺项补齐后复核"]),
    ("AVOID", []),
])
def test_daily_reference_keeps_rating_gaps_and_requires_reassessment(monkeypatch, decision, conditions):
    monkeypatch.setattr(advice, "owner_scope", lambda *args: ["001632"])
    value = {"fundCode": "001632", "strategyVersion": advice.VERSION, "reportId": "saved",
             "adviceState": "QUALIFIED", "decision": decision, "dailyReferenceAdvice": True,
             "missingOptionalFactors": ["缺目标执行评分"], "reassessmentConditions": conditions}

    class SavedEngine(Engine):
        def connect(self):
            class Saved(Connection):
                def execute(self, statement, parameters):
                    return SimpleNamespace(scalar_one=lambda: value, scalar_one_or_none=lambda: value)
            return Saved()

    def post(url, **kwargs):
        assert kwargs["params"] == {"dailyReference": "true"}
        return httpx.Response(200, request=httpx.Request("POST", url), json=value)

    backend = SimpleNamespace(settings=SimpleNamespace(core_service_base_url="http://local"), owner="owner",
                              client=SimpleNamespace(post=post))
    pending = [{"step": "COMPLETE_RATING", "status": "PARTIAL"}]
    receipt = advice.generate_advice(backend, ["001632"], {"001632": pending}, engine_factory=SavedEngine)
    row = receipt["items"][0]
    assert row["pending_dependencies"] == pending and receipt["status"] == "ACTION_REQUIRED"
    assert advice.reference_advice_delivered(row) is bool(conditions)
    assert row["status"] == ("QUALIFIED" if conditions else "WAITING_INPUTS")
    if conditions:
        assert row["missing"] == ["缺目标执行评分"]
        assert advice.read_saved_advice("owner", receipt, engine_factory=SavedEngine)[0]["read_back"]
        value["reassessmentConditions"] = []
        assert not advice.read_saved_advice("owner", receipt, engine_factory=SavedEngine)[0]["read_back"]
