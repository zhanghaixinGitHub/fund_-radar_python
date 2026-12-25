"""三只基金分别从原补件台账进入冻结、审阅、按编号核对与完整输入回切。"""

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from app.services import fund_f03_rating as rating
from app.services import fund_ready_runtime as runtime
from app.services import prediction_trial_v2 as trial
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_review import prepare_daily_review
from app.services.fund_evidence_manifest import MemoryStore
from app.services.fund_exposure_common import read, save
from app.services.fund_f04_archive import Archive
from app.services.fund_f04_brief import ShadowReview
from app.services.fund_ready_research import research_plan

import test_fund_ready_overseas as us
import test_fund_ready_sources as cn
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import packets
from test_fund_f04_brief import previous
from test_fund_ready_overseas import controlled as controlled
from test_fund_ready_sources import case as case

WINDOW = dict(base_nav_date="2026-12-16", target_nav_date="2026-12-17")
TARGETS = {"T5_V1": "2026-12-23", "T20_V1": "2027-01-15", "M6_V1": "2027-06-17"}
RAW_TEXT = "只应在完整输入中读到的隔离样例正文"


def _source(request, code):
    if code == "017437":
        fixture = request.getfixturevalue("controlled")
        target, task = us.SCOPE, us._task("CLOSE:NDX.US")
        fixture.add(task["field"], us._stock("us.NDX"))
        row = fixture.review.consume(task, scope=target)
        store = fixture.store

        def remove():
            fixture.s.versions.pop(row["evidence_sha256"])
    else:
        fixture = request.getfixturevalue("case")
        target = cn.scope(code)
        symbol = "000300.SH" if code == "002112" else "980017.SZ"
        task = cn.task(target, symbol)
        cn.stage(fixture, code, symbol)
        row = cn.consume(fixture, target, symbol)
        store = fixture.source.store

        def remove():
            (fixture.raw / (row["evidence_sha256"] + ".json")).unlink()

    assert row["status"] == "REUSED_VERIFIED"
    return target, task, {**task, **row}, replace(store, root=MemoryStore()), remove


def _four_periods(data):
    result = packets(data)
    for key, end in TARGETS.items():
        content = result[key]["input"]
        content["dates"].update(baseNavDate=WINDOW["base_nav_date"], startDate=WINDOW["target_nav_date"],
                                endDate=end, endDateStatus="RESOLVED" if key == "T5_V1" else "ESTIMATED")
        result[key]["input_hash"] = digest(content)
    return result


def _trial(directory, scope, research, inputs):
    """测试持仓和政策版本由夹具给出。真实准备器校验逐期原件和选择清单。"""
    code, clock = scope.fund_code, research.plan.store.clock()
    identity = dict(owner_hash=scope.owner_hash, fund_code=code, window=WINDOW, policy_hash=digest(trial.policy_v2()),
                    materials_input_hash=digest("isolated"), materials_hash=digest(inputs), nav_input_hash=None)
    request_path = directory / "request.json"
    save(request_path, identity)
    folder = directory / "analysis" / code / digest(dict(identity, f03_input=research.identity()))
    sources = folder / "sources"
    root = sources / "funds" / code
    manifest = research.freeze(owner_hash=scope.owner_hash, fund_code=code, batch_id=scope.batch_id,
                               captured_at=clock.isoformat(), expected_cutoff=scope.cutoff, packets=inputs)
    for key, packet in inputs.items():
        save(root / key / "input.json", packet, share_materials=False)
    hashes = {key: digest(packet) for key, packet in inputs.items()}
    entry = dict(fund_code=code, source_kind="FROZEN", source_path=str(root / "T1/input.json"),
                 packet_hashes=hashes, reason="隔离核验", sample_label="本轮")
    row = dict(entry, source_hash=hashes["T1"], evidence_manifest=manifest)
    save(root / "freeze-status.json", row)
    selection = sources / "selection.json"
    selection.write_text(canonical([entry]), encoding="utf-8")
    frozen = dict(frozen_count=1, owner_hash=scope.owner_hash, funds=[row], selection_path=str(selection))
    save(sources / "freeze-summary.json", frozen)
    inventory = dict(owner_hash=scope.owner_hash, scope=[code], profiles=[dict(fund_code=code)])
    trial.prepare_trial(folder / "trial", selection, holdings=inventory, clock=clock)
    return dict(path=str(request_path)), folder / "trial", frozen


@pytest.fixture(params=["002112", "008888", "017437"])
def linked(request, tmp_path, monkeypatch, historical_tushare):
    code = request.param
    scope, task, row, store, remove = _source(request, code)
    monkeypatch.setattr(trial, "PROJECT", tmp_path)
    monkeypatch.setattr(trial, "storage_check", lambda *args: {"count": 0, "isolated": True})
    directory = tmp_path / ".local-runs" / "review"
    header = dict(job_id=scope.batch_id, window=WINDOW)
    pending = [dict(task, field=k) for k in ("NOTICES", "rating_cost")]
    save(directory / "supplement-catalog.json", dict(header, tasks=[task, *pending]))
    save(directory / "supplement-funds" / (code + ".json"),
         dict(header, day=scope.cutoff[:10], fund_code=code, items=[row]))
    research = research_plan(directory, scope, WINDOW, store)
    data = research.enrich(dict(fund_code=code, information_cutoff=scope.cutoff, as_of=scope.cutoff,
                                window=WINDOW, forecast_calendar_verified=False,
                                documents=[dict(available_at=scope.cutoff, body=RAW_TEXT, url="https://example.invalid")],
                                facts={"event": dict(required_in_analysis=True, description=RAW_TEXT)},
                                newly_added_section={"note": RAW_TEXT}))
    inputs = _four_periods(data)
    packet, folder, frozen = _trial(directory, scope, research, inputs)
    reports = previous(scope)
    reports["rating"]["value"] = rating._compute(code, rating._example(code))["public"]

    def position(bound):
        assert bound.keys() == scope.keys()
        return dict(owner_hash=bound.owner_hash, fund_code=code, binding=digest(bound.keys()),
                    positive=True, checked_at=store.clock().isoformat(), business_version=digest("isolated-ledger"))

    reader = ShadowReview(Archive(tmp_path / "profiles"), positions=position, references=lambda _: reports)
    return SimpleNamespace(scope=scope, code=code, row=row, directory=directory, plan=research, frozen=frozen,
                           request=packet, trial=folder, reader=reader, reports=reports, remove=remove, inputs=inputs)


def test_three_fund_positive_freeze_and_numbered_lookup(linked):
    s = linked
    result = s.reader.prepare(s.plan, s.frozen, trial=s.trial)
    packet = result["packet"]
    assert packet["version"] == "F04_SHADOW_V2"
    audit = result["compared"]["equivalence"]
    assert audit["exact"] and audit["counts"]["periods"] == 4 and audit["counts"]["outputs"] == 7
    assert audit["counts"]["verified_items"] == 1 and audit["counts"]["effects"] == 21
    decision = result["compared"]["decision"]
    assert decision["status"] == "FULL_REQUIRED" and decision["active_input"] == "FULL"
    assert not decision["switch_approved"] and {"PENDING_EVIDENCE", "REFERENCES_INCOMPLETE"} <= set(
        decision["blockers"])
    assert {"RECONCILE_DOCUMENTS", "RECONCILE_FACTS", "UNMAPPED_INPUT"} <= set(decision["blockers"])
    assert packet["ordinary"]["required_facts"] == 1 and packet["ordinary"]["unmapped"] >= 1
    assert RAW_TEXT not in canonical(packet) and "example.invalid" not in canonical(packet)
    assert packet["fund"] == s.code and packet["cutoff"] == s.scope.cutoff
    assert packet["comparison_only"] and not packet["evidence_eligible"]
    assert result["compared"]["trial_checked"] and not result["compared"]["production_accepted"]
    assert packet["holding"]["status"] == "ADVICE_ONLY"
    assert {v["field"] for v in packet["gaps"].values()} == {"NOTICES", "rating_cost"}
    for key, value in packet["gaps"].items():
        assert packet["details"][key][0] == value["template"]
        template = packet["templates"][value["template"]]
        assert template["recheck"] and template["next"] and len(template["effects"]) == 7
    assert packet["targets"]["T20_V1"]["endDateStatus"] == "ESTIMATED"
    assert all(item["counter"] and item["conditions"] for item in packet["previous"].values())
    assert len(packet["evidence"]) == 1
    excerpt = s.reader.expand(s.plan, s.frozen, packet, 1, "VERIFY_COUNTER", length=80)
    assert excerpt["receipt"] == s.row["evidence_index_ref"]["receipt_id"]
    assert len(excerpt["excerpt"]) <= 80 and not excerpt["evidence_eligible"]
    assert RAW_TEXT not in canonical(excerpt)
    assert s.reader.compare(s.plan, s.frozen, packet)["exact"]
    for number, reason in ((2, "CONFLICT"), (1, "UNRESTRICTED")):
        with pytest.raises(ValueError):
            s.reader.expand(s.plan, s.frozen, packet, number, reason)


def test_swap_or_missing_evidence_is_never_accepted(linked):
    s = linked
    packet = s.reader.prepare(s.plan, s.frozen, trial=s.trial)["packet"]
    for field in ("gaps", "previous", "targets", "evidence", "templates", "details"):
        changed = deepcopy(packet)
        changed[field].pop(next(iter(changed[field])))
        with pytest.raises(ValueError):
            s.reader.compare(s.plan, s.frozen, changed)
    s.remove()
    with pytest.raises((KeyError, FileNotFoundError, ValueError)):
        s.reader.expand(s.plan, s.frozen, packet, 1, "MISSING_EVIDENCE")
    # 回切完整输入不能绕过原有冻结凭据。
    with pytest.raises((KeyError, FileNotFoundError, ValueError)):
        prepare_daily_review(s.directory, s.request, research=s.plan, shadow=None)


class _TrialConnection:
    """使用真实 SQLite 保存点，保留夹具的外层事务。"""

    def __init__(self, conn):
        self.conn, self.tx = conn, None

    def begin(self):
        self.tx = self.conn.begin_nested()

    def commit(self):
        self.tx.commit()
        self.tx = None

    def rollback(self):
        if self.tx is not None:
            self.tx.rollback()
            self.tx = None


def test_full_input_switch_does_not_rewrite_the_freeze_or_promote_comparison(linked, tmp_path, monkeypatch):
    s = linked
    before = digest(s.frozen)
    store = s.plan.plan.store
    monkeypatch.setattr(runtime, "LOCAL", tmp_path / ".local-runs")
    service = runtime.ReadyPreparation(s.directory, clock=store.clock)
    service.scope, service.window = s.scope, WINDOW
    service.opened_scope, service.shadow = s.scope.keys(), s.reader
    service.adapters = SimpleNamespace(store=store)
    service.conn = _TrialConnection(store.conn)
    service.guard = lambda: None
    with_shadow = service.prepare_review(s.code, s.request)
    comparison = with_shadow["f04_comparison"]
    assert comparison["decision"]["active_input"] == "FULL"
    value = service.lookup(s.code, comparison["path"], number=1, reason="MATERIAL_CHANGE", length=48)
    assert value["receipt"] == s.row["evidence_index_ref"]["receipt_id"]
    assert not value["evidence_eligible"] and len(value["excerpt"]) <= 48
    full = prepare_daily_review(s.directory, s.request, research=s.plan, shadow=None)
    assert with_shadow["prepared_input"] == full["prepared_input"]
    assert with_shadow["preparation_status"] == full["preparation_status"] == "READ_AND_JUDGE"
    assert "f04_comparison" in with_shadow and "f04_comparison" not in full
    assert digest(read(s.trial.parent / "sources/freeze-summary.json")) == before
    entry, = read(s.trial / "manifest.json")["selection"]
    _, actual = trial.checked_input(s.trial, entry)
    assert actual == s.inputs["T1"]["input"] and "comparison_only" not in actual


def test_no_holding_or_wrong_account_stops_before_profile_creation(linked):
    s = linked
    position = s.reader.positions(s.scope)
    empty = replace(s.reader, positions=lambda _: dict(position, positive=False))
    blocked = empty.prepare(s.plan, s.frozen, trial=s.trial)
    assert blocked["status"] == "NO_POSITIVE_HOLDING" and "packet" not in blocked
    wrong = replace(s.reader, positions=lambda _: dict(position, owner_hash=digest("another")))
    with pytest.raises(ValueError, match="HOLDING_OWNER"):
        wrong.prepare(s.plan, s.frozen, trial=s.trial)
    assert not s.reader.archive.root.exists()
