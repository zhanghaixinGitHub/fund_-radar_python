"""R04 预测存储隔离回放。只用内存模拟查询结果，不连接业务库。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.repositories import direction_1d as repo
from app.repositories import prediction_store
from app.services import direction_1d_revisions as revisions
from app.services import fund_information_labels, material_packet_storage
from app.services.direction_1d_protocol import ZONE, canonical, digest

NOW = datetime(2026, 12, 17, 7, tzinfo=ZONE)
EXPIRES = NOW + timedelta(days=7)
CODE = "017437"
FEATURE = {"fundCode": CODE, "knowledgeCutoff": NOW.isoformat(), "value": 1}


def result(row):
    response = Mock()
    response.mappings.return_value.first.return_value = row
    return response


def feature_conflict(original, **overrides):
    row = {
        "snapshot_id": "original",
        "fund_code": CODE,
        "knowledge_cutoff": NOW,
        "content_hash": digest(original),
        "payload": original,
        **overrides,
    }
    inserted = Mock()
    inserted.scalar.return_value = None
    stored = Mock()
    stored.mappings.return_value = [row]
    c = Mock()
    c.execute.side_effect = [inserted, stored]
    return c


def test_feature_new_and_existing_snapshot_keep_original_identity():
    c = Mock()
    c.execute.return_value.scalar.return_value = "new"
    assert prediction_store.snapshot(c, CODE, NOW, FEATURE) == "new"
    assert c.execute.call_count == 1
    assert prediction_store.snapshot(feature_conflict(FEATURE), CODE, NOW, FEATURE) == "original"
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        prediction_store.snapshot(c, "002112", NOW, FEATURE)
    assert c.execute.call_count == 1


@pytest.mark.parametrize(
    "change",
    [
        {"fund_code": "008888"},
        {"knowledge_cutoff": NOW + timedelta(seconds=1)},
        {"content_hash": digest({})},
        {"payload": {**FEATURE, "value": 2}},
    ],
)
def test_feature_reuse_rejects_inconsistent_column_or_content(change):
    with pytest.raises(ValueError, match="SCOPE_MISMATCH|HASH_INVALID"):
        prediction_store.snapshot(feature_conflict(FEATURE, **change), CODE, NOW, FEATURE)


def test_feature_reuse_resolves_old_reference_and_rejects_missing_original(monkeypatch):
    text = "核验资料" * 1024
    identity = material_packet_storage.checksum(text.encode())
    data = {"fund_code": CODE, "as_of": NOW.isoformat()}
    payload = {"data": data, "report": text}
    reference = {
        "path": ["report"],
        "source_hash": identity,
        "content_hash": "frozen",
        "characters": len(text),
        "body_hash": identity,
    }
    old = {
        "storage_format": material_packet_storage.FORMAT,
        "value": {"data": data, "report": None},
        "references": [reference],
    }
    repository = Mock()
    repository.get.return_value = SimpleNamespace(complete=True, content_hash="frozen", decode=lambda: text)
    monkeypatch.setattr(material_packet_storage, "repository", lambda: repository)
    assert prediction_store.snapshot(feature_conflict(payload, payload=old), CODE, NOW, payload) == "original"
    assert old["value"]["report"] is None
    repository.get.return_value = None
    with pytest.raises(ValueError, match="REFERENCE_INVALID"):
        prediction_store.snapshot(feature_conflict(payload, payload=old), CODE, NOW, payload)


def test_reuse_restores_only_signed_zero_and_never_changes_old_row():
    original = {**FEATURE, "values": [-0.0, 1]}
    stored = {**original, "values": [0.0, 1]}
    assert prediction_store.snapshot(feature_conflict(original, payload=stored), CODE, NOW, original) == "original"
    assert digest(stored) != digest(original)
    stored["values"][1] = 2
    with pytest.raises(ValueError, match="HASH_INVALID"):
        prediction_store.snapshot(feature_conflict(original, payload=stored), CODE, NOW, original)


def test_revision_reuses_latest_only_and_refuses_damaged_identity():
    a = {"fund_code": CODE, "protocol": "test", "target_nav_date": "2026-12-17", "value": "A"}
    b = {**a, "value": "B"}

    def row(sequence, data):
        return {"revision_sequence": sequence, "input_identity": digest(data), "identity_payload": data, "result": None}

    c = Mock()
    c.execute.side_effect = [
        result(row(1, a)),
        result({**row(1, a), "identity_payload": b}),
        result(row(1, a)),
        result(row(2, b)),
        result(row(2, b)),
        result(row(3, a)),
    ]
    assert revisions.select_revision(c, a, EXPIRES) == row(1, a)
    with pytest.raises(ValueError, match="REVISION_INPUT_HASH_MISMATCH"):
        revisions.select_revision(c, a, EXPIRES)
    assert revisions.select_revision(c, b, EXPIRES) == row(2, b)
    assert revisions.select_revision(c, a, EXPIRES) == row(3, a)
    assert all("UPDATE" not in str(call.args[0]) for call in c.execute.call_args_list)


def label_case(analysis=True):
    body = {
        "fund_code": CODE,
        "task_key": "task",
        "input_snapshot_id": "original-input",
        "base_nav_date": "2026-12-15",
        "target_nav_date": "2026-12-16",
        "target_definition": "UNIT_NAV_DIRECTION",
        "expires_at": EXPIRES.isoformat(),
    }
    scope = {"fund_code": CODE} if analysis else {}
    revision = digest({"base": "a", "target": "b", **(scope or {"events": []})})
    payload = {
        **scope,
        "task_key": "task",
        "input_snapshot_id": "original-input",
        "target_nav_date": body["target_nav_date"],
        "target_definition": body["target_definition"],
        "kind": "FORWARD_ORIGINAL",
        "status": "AVAILABLE",
        "revision_key": revision,
        "events": [],
        "base_source": {**scope, "nav_date": body["base_nav_date"], "content_hash": "a"},
        "target_source": {**scope, "nav_date": body["target_nav_date"], "content_hash": "b"},
    }
    row = {"snapshot_id": "saved", "payload": payload, "content_hash": digest(payload), "expires_at": EXPIRES}
    return body, revision, row


@pytest.mark.parametrize("analysis", [True, False])
def test_label_only_reuses_the_same_input_and_revision(analysis):
    body, revision, row = label_case(analysis)
    c = Mock()
    c.execute.side_effect = [result(row), result(None)]
    assert repo.cached_label(c, body, revision, NOW)["payload_json"] == canonical(row["payload"])
    assert repo.cached_label(c, {**body, "input_snapshot_id": "new-input"}, revision, NOW) is None
    statement, params = c.execute.call_args.args
    assert "payload->>'input_snapshot_id'=:input_id" in str(statement) and params["input_id"] == "new-input"


@pytest.mark.parametrize("change", ["hash", "fund", "target", "source", "input", "expiry"])
def test_label_damage_or_wrong_scope_is_not_reused(change):
    body, revision, row = label_case()
    payload = row["payload"]
    if change == "fund":
        payload["base_source"]["fund_code"] = "008888"
    elif change == "target":
        payload["target_nav_date"] = "2026-12-14"
    elif change == "source":
        payload["target_source"]["content_hash"] = "corrected"
    elif change == "input":
        payload["input_snapshot_id"] = "foreign"
    elif change == "expiry":
        row["expires_at"] += timedelta(days=1)
    row["content_hash"] = "broken" if change == "hash" else digest(payload)
    c = Mock()
    c.execute.return_value = result(row)
    with pytest.raises(ValueError, match="LABEL_.*MISMATCH"):
        repo.cached_label(c, body, revision, NOW)


def test_label_expiry_stops_lookup_and_does_not_extend_retention(monkeypatch):
    body, revision, row = label_case()
    c = Mock()
    c.execute.return_value = result({**row, "expires_at": NOW})
    assert repo.cached_label(c, body, revision, NOW) == {"status": "EVIDENCE_EXPIRED"}
    monkeypatch.setattr(repo, "clock", lambda: EXPIRES)
    monkeypatch.setattr(fund_information_labels, "get_engine", lambda: pytest.fail("到期不得查库"))
    assert fund_information_labels.labels(body) == {"status": "EVIDENCE_EXPIRED"}
