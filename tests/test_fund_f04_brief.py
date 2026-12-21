"""按 F02 真正冻结的独立资料和 F03 计算验证影子读法，不连接正式库或网络。"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import Scope, correct
from app.services.fund_f04_archive import Archive
from app.services.fund_f04_brief import ShadowReview, _compact

from test_fund_evidence_quotes import CHECKED, CODE, CUTOFF, SYMBOL
from test_fund_evidence_quotes import sample as sample
from test_fund_evidence_workflow import trial as trial
from test_fund_f03_workflow import research as research


def position(scope):
    return dict(owner_hash=scope.owner_hash, fund_code=scope.fund_code, checked_at=CHECKED, units=1,
                binding=digest(scope.keys()), business_version=digest("trade"),
                snapshot=dict(owner_hash=scope.owner_hash, fund_code=scope.fund_code,
                              weight_pct="5.30", as_of=CUTOFF, known_at=CUTOFF, business_version=digest("before")))


def previous(scope):
    base = dict(owner_hash=scope.owner_hash, fund_code=scope.fund_code, version=digest("release"),
                published_at="2026-12-15T11:00:00+08:00", read_back=True, batch_id="prior")
    rows = {period: dict(direction="UP", support="持仓披露", counter="盈利压力", confidence="LOW",
                         persistence="影响仅限本周", conditions=["若需求下降则重核"]) for period in PERIODS}
    return dict(previous=dict(base, cutoff="2026-12-15T00:30:00+08:00", periods=rows),
                rating=dict(base, value=dict(fundCode=scope.fund_code, asOfDate="2026-11-30", partialScore=60,
                                             scoreCoverage=dict(pointWeight=25, intervalWeight=10, missingWeight=65),
                                             dimensions=[dict(score=60)])))


@pytest.fixture
def shadow(research, tmp_path):
    s = research
    s.frozen = {"funds": [dict(fund_code=CODE, evidence_manifest=s.plan.freeze(**s.opts))]}
    s.archive = Archive(tmp_path / "profiles")
    s.account = position(s.scope)
    s.previous = previous(s.scope)
    s.reader = ShadowReview(s.archive, lambda scope: s.account, lambda scope: s.previous)
    s.make_brief = lambda: s.reader.prepare(s.plan, s.frozen)
    s.reads.clear()
    return s


def test_one_profile_rechecks_evidence_and_all_four_periods(shadow):
    s = shadow
    value = s.make_brief()
    packet = value["packet"]
    assert packet["evidence"]["1"]["value"]["close"] == "101"
    assert packet["rating"]["missing_pct"] == "65" and packet["rating"]["kind"] == "部分分"
    assert set(packet["previous"]) == set(PERIODS) == set(packet["targets"])
    assert packet["previous"]["T1"]["counter"] == "盈利压力"
    assert not packet["evidence_eligible"] and len(packet["impacts"]) == 7
    assert packet["holding"]["weight_pct"] == "5.30" and "units" not in packet["holding"]
    assert packet["changes"]["added"] == ["CLOSE:" + SYMBOL]
    count = list(s.archive.root.rglob("*.json"))
    assert s.make_brief() == value and list(s.archive.root.rglob("*.json")) == count
    s.reads.clear()
    assert s.reader.compare(s.plan, s.frozen, packet)["exact"] and s.reads
    part = s.reader.expand(s.plan, s.frozen, packet, 1, "VERIFY_COUNTER", length=10)
    assert part["more"] and len(part["excerpt"]) == 10 and part["version"] == s.version
    assert part["receipt"] == s.receipt and not part["evidence_eligible"]
    history = s.archive.versions(s.scope, packet["profile"])
    assert history["items"][0]["manifest"] == s.frozen["funds"][0]["evidence_manifest"]
    assert all(b'"packets"' not in path.read_bytes() and b'"units"' not in path.read_bytes() for path in count)


@pytest.mark.parametrize("units", [0, -1, "0.00"])
def test_empty_holding_precedes_all_source_and_history_reads(shadow, units):
    shadow.account["units"] = units
    assert shadow.make_brief()["status"] == "NO_POSITIVE_HOLDING"
    assert not shadow.reads and not shadow.archive.root.exists()


@pytest.mark.parametrize("field,value", [
    ("owner_hash", digest("other")), ("fund_code", "008888"), ("binding", digest("wrong")),
    ("business_version", ""), ("units", "NaN"), ("checked_at", "2026-12-16T00:29:00+08:00"),
    ("checked_at", "2026-12-16T00:36:00+08:00"),
])
def test_wrong_scope_or_time_denied_before_reading_facts(shadow, field, value):
    shadow.account[field] = value
    with pytest.raises(ValueError):
        shadow.make_brief()
    assert not shadow.reads


@pytest.mark.parametrize("field,value", [
    ("owner_hash", digest("other")), ("fund_code", "017437"), ("weight_pct", -3),
    ("known_at", "2026-12-16T00:31:00+08:00"), ("weight_pct", 101),
])
def test_private_version_does_not_enter_prediction_on_mismatch(shadow, field, value):
    shadow.account["snapshot"][field] = value
    with pytest.raises(ValueError):
        shadow.make_brief()


def test_current_holdings_record_never_backfills_forecast(shadow):
    shadow.account["snapshot"]["as_of"] = CHECKED
    shadow.previous.clear()
    packet = shadow.make_brief()["packet"]
    assert packet["holding"] == dict(status="ADVICE_ONLY")
    assert packet["rating"] is None and packet["previous"] == {}
    assert packet["needs_review"] == ["rating", "prior", "holding_at_cutoff", "window"]


@pytest.mark.parametrize("name", ["rating", "previous"])
@pytest.mark.parametrize("field,value", [
    ("owner_hash", digest("foreign")), ("fund_code", "008888"), ("read_back", False),
    ("batch_id", "job-" + CODE), ("published_at", CHECKED), ("version", "unknown"),
])
def test_prior_must_be_authorized_and_published_before_cutoff(shadow, name, field, value):
    shadow.previous[name][field] = value
    with pytest.raises(ValueError):
        shadow.make_brief()


@pytest.mark.parametrize("failure", ["raw", "publication", "grant", "revised", "receipt", "object"])
def test_missing_and_changed_evidence_cannot_be_masked_by_saved_profile(shadow, failure):
    s = shadow
    packet = s.make_brief()["packet"]
    if failure == "raw":
        s.versions.clear()
    elif failure == "publication":
        s.publication_override = b"other"
    elif failure == "grant":
        s.grant["allowed"] = False
    elif failure == "revised":
        correct(s.conn, s.version, s.register(price=102))
    elif failure == "receipt":
        s.checks.clear()
    else:
        s.store.root.objects.clear()
    with pytest.raises((ValueError, KeyError, FileNotFoundError)):
        s.reader.expand(s.plan, s.frozen, packet, 1, "MISSING_EVIDENCE")


@pytest.mark.parametrize("key", ["rating", "previous", "impacts", "specialty_gaps", "evidence", "manifest",
                                 "binding", "changes", "targets", "metrics", "checks", "pending"])
def test_missing_or_forged_critical_summary_rejected(shadow, key):
    s = shadow
    packet = s.make_brief()["packet"]
    packet[key] = "changed"
    with pytest.raises(ValueError, match="BRIEF_CHANGED"):
        s.reader.compare(s.plan, s.frozen, packet)


@pytest.mark.parametrize("number,reason", [(2, "CONFLICT"), (0, "CONFLICT"), ("../1", "CONFLICT"), (1, "free")])
def test_no_arbitrary_lookups(shadow, number, reason):
    s = shadow
    with pytest.raises(ValueError, match="LOOKUP"):
        s.reader.expand(s.plan, s.frozen, s.make_brief()["packet"], number, reason)


def test_compact_never_embeds_history_or_large_sources():
    raw = dict(history=list(range(100)), series=list(range(500)), api_key="secret",
               documents=["body"], logs=["private"], event=dict(description="x" * 3000), amount=5)
    out = _compact(raw)
    assert out["series"] == dict(count=500, first=0, last=499, lookup_required=True)
    assert out["amount"] == 5 and "secret" not in canonical(out) and "private" not in canonical(out)
    assert "xxx" not in canonical(out) and "history" not in out


def save(archive, scope, fields, **changes):
    manifest = digest(scope.keys())
    return archive.save(scope, manifest, fields, dict(comparison_only=True, binding=digest(scope.keys()),
                                                       manifest=manifest, **changes))


def test_version_history_changes_without_recopying_unmodified_material(tmp_path):
    store = Archive(tmp_path / "profile")
    before = Scope(digest("person"), CODE, "job-first", CUTOFF)
    after = replace(before, cutoff="2026-12-17T00:30:00+08:00", batch_id="job-after")
    old = {"contract": "v1", "manager": "a", "expiry": "old"}
    new = {"contract": "v1", "manager": "b", "price": "new"}
    first, _ = save(store, before, old)
    second, delta = save(store, after, new)
    assert delta == dict(added=["price"], revised=["manager"], retired=["expiry"], same=1)
    assert store.versions(after, second, limit=1)["cursor"] == first
    assert len(list(store.root.glob("*/objects/*/*.json"))) == 5
    with pytest.raises(ValueError, match="PROFILE_TIME"):
        save(store, before, old)
    with pytest.raises(ValueError, match="BATCH_CHANGED"):
        save(store, after, old)
    with pytest.raises(FileNotFoundError):
        store.versions(replace(after, owner_hash=digest("other")), second)
    with pytest.raises(ValueError, match="PROFILE_TIME"):
        store.versions(before, second)
    assert store.versions(after, second)["items"][1]["id"] == first


def test_concurrent_same_version_only_one_manifest_and_corruption_blocks(tmp_path):
    store = Archive(tmp_path / "profile")
    scope = Scope(digest("person"), CODE, "batch", CUTOFF)
    with ThreadPoolExecutor(max_workers=3) as pool:
        versions = list(pool.map(lambda _: save(store, scope, {"fee": "v1"}), range(3)))
    assert versions[0] == versions[1] == versions[2]
    assert len(list(store.root.glob("*/manifests/*/*.json"))) == 1
    path = next(store.root.glob("*/manifests/*/*.json"))
    original = deepcopy(path.read_bytes())
    Path(path).write_bytes(b"{}")
    with pytest.raises(ValueError, match="CHANGED"):
        save(store, scope, {"fee": "v1"})
    assert original != path.read_bytes()
