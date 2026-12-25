"""离线验证隔离端口、正式建议客户端、发布隔离与按期读回。"""

from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from app.services import fund_008888_desktop_start as desktop
from app.services import fund_008888_sandbox_http as bridge
from app.services import fund_008888_sandbox_release_runtime as runtime
from app.services import prediction_review_v2_publication as publication
from app.services import prediction_window_v2
from app.services.fund_exposure_common import save

AT = datetime.fromisoformat("2026-12-24T00:35:00+08:00")


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "bound", lambda *_: None)
    monkeypatch.setattr(runtime, "bound", lambda *_: None)
    window = prediction_window_v2.window(AT)
    evidence = dict(releaseId="unique", fundCode="008888", sourceCutoff=AT.isoformat())
    first = dict(baseNavDate="2026-12-24", startDate="2026-12-25", sourceCutoff=AT.isoformat())
    review = dict(fundCode="008888", periods=[first])
    forecast = dict(release_id="unique", adopted_at=AT.isoformat(), views={"008888": review})
    rows = dict(forecast=forecast, rating=dict(rating={"fundCode": "008888"}))
    store = SimpleNamespace(state=dict(window=window), batch=tmp_path, load=rows.__getitem__)
    monkeypatch.setattr(publication, "public_view", lambda view, *a, **k: view)
    monkeypatch.setattr(bridge, "monthly", lambda: rows["rating"]["rating"])
    path = publication.advice_evidence_path("unique", root=tmp_path)
    save(path, evidence, share_materials=False)
    rows["presentation"] = bridge.projected(store, lambda: AT)
    return store, rows, path


@pytest.mark.parametrize("field", ("releaseId", "fundCode", "sourceCutoff", "removed"))
def test_never_reads_earlier_or_other_evidence(snapshot, field):
    store, rows, path = snapshot
    changed = dict(rows["presentation"]["adviceEvidence"])
    if field == "removed":
        rows["forecast"]["release_id"] = "absent"
    else:
        changed[field] = "another"
        save(path, changed, share_materials=False, replace=True)
    with pytest.raises(ValueError, match="CURRENT_PUBLICATION"):
        bridge.current(store, lambda: AT)


def test_real_java_cannot_substitute_its_own_review(snapshot):
    store, rows, _ = snapshot
    position = dict(fundCode="008888", shares="12", availableShares="11", frozenShares="3", marketValue="100")
    account = runtime._normalize(dict(position=position, portfolio=[position], orders=[], plans=[]))
    with bridge.transport(store, lambda: AT) as (endpoint, reads):
        assert httpx.get(endpoint["url"] + bridge.RATING, trust_env=False).status_code == 403
        with pytest.raises(ValueError, match="TRANSPORT_SCOPE"):
            runtime.decide(store.batch, dict(transport=endpoint, review={}))
        payload = dict(transport=endpoint, personal=account, diagnosis={}, at=AT.isoformat())
        result = runtime.decide(store.batch, payload)
    assert set(reads) == {bridge.RATING, bridge.FORECAST}
    assert result["predictionSnapshot"]["adviceEvidence"] == rows["presentation"]["adviceEvidence"]
    assert result["ratingSnapshot"] == rows["rating"]["rating"]


def test_wire_guard_blocks_paid_before_transport(tmp_path, monkeypatch):
    calls = []

    def handle(client, request):
        calls.append(request.method)
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    with desktop.audit_tushare(tmp_path, "test"):
        with httpx.Client(trust_env=False) as client:
            with pytest.raises(ValueError, match="PAID_DISABLED"):
                client.post("https://api.tushare.pro", json={"api_name": "index_daily", "params": {}})
            client.post("https://api.tushare.pro", json={"api_name": "daily", "params": {}})
    assert calls == ["POST"]
