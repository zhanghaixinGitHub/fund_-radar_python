"""原件核对、同指数现金条款和正式评分许可分别验收。"""

import json
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.services import fund_008888_formal_benchmarks as b
from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import Scope

AT = b.SINCE
OWNER = digest("owner")
SCOPE = Scope(OWNER, b.history.CODE, "read", AT.isoformat())
DAYS = [b.history.START, "2026-09-30", "2026-10-08", b.history.AS_OF]
TITLE = "金融机构人民币存款基准利率调整表（2015年10月24日）"
TABLE = TITLE + "单位：年利率% 2015年8月26日2015年10月24日 一、活期存款0.350.35 半年1.551.30一年1.751.50二年"


@pytest.fixture
def local(monkeypatch):
    raw, sources, shared = {}, {}, {}
    for name, n in (("ISSUER", 2), ("PREVIOUS", 1)):
        body = json.dumps(dict(ShowData=DAYS[:n], JiZhunName=[10, 12][:n])).encode()
        key = sha256(body).hexdigest()
        monkeypatch.setattr(b.main, name, key)
        raw[key] = body
        sources[key] = dict(url=b.main.OFFICIAL, acquired_at=(AT - timedelta(days=3 - n)).isoformat())
    for key, path, text in (("table", "2968995/index.html", TABLE), ("directory", "index.html", TITLE)):
        url = b.history.PBC + path
        raw[key] = text.encode()
        sources[key] = dict(url=url, http_status=200, method="GET", format="html", bytes=len(raw[key]))
        alt = f"<p>{text}</p>".encode()
        shared[url] = (alt, dict(received_at=AT.isoformat(), sha256=sha256(alt).hexdigest(), byte_count=len(alt)))
    archive = SimpleNamespace(raw=raw, sources=sources, original=sources.__getitem__, body=lambda k: raw[k].decode())
    inputs = dict(performance=dict(cash_rate_ref="table", cash_rate_directory_ref="directory",
                                   official_benchmark_ref=b.main.ISSUER))
    monkeypatch.setattr(b.history, "_archive", lambda *a: archive)
    monkeypatch.setattr(b.history, "_inputs", lambda *a: dict(r5_inputs=inputs))
    monkeypatch.setattr(b.history, "_calendar", lambda: DAYS)
    monkeypatch.setattr(b, "_owner", lambda: OWNER)
    monkeypatch.setattr(b, "now", lambda: AT)
    monkeypatch.setattr(b, "lookup_original", lambda url, *a: shared.get(url))
    options = {"_rating_checks": {k: dict(status="NO_PERMISSION") for k in b.FIELDS[:2]},
               "_observations": {"official_benchmark": dict(
                   dates=DAYS[:2], originals=[b.main.ISSUER], levels=digest([[DAYS[0], "1E+1"], [DAYS[1], "12"]]))}}
    return SimpleNamespace(archive=archive, options=options, shared=shared)


def _apply(options, *, scope=SCOPE, days=DAYS, at=AT):
    b.apply_existing(None, scope, at, days, options)
    return {k: v.get("local_verification") for k, v in options["_rating_checks"].items()}


def test_only_notes_are_added_and_raw_values_do_not_admit_any_day(local):
    original = deepcopy(local.options)
    notes = _apply(local.options)
    assert notes == _apply(local.options)
    assert "0.35%" in notes["cash_rate"]["basis"] and "共用原件" in notes["cash_rate"]["basis"]
    assert "税后" in notes["cash_rate"]["remaining"]
    official = notes["official_benchmark"]
    assert "重合 1 日" in official["basis"] and "覆盖 2 日" in official["basis"]
    assert "获准使用 0 日" in official["basis"] and "2026-10-08 至 2026-11-30" in official["remaining"]
    for row in local.options["_rating_checks"].values():
        assert len(row.pop("local_verification")["version"]) == 64
    assert local.options == original


@pytest.mark.parametrize("issue", ["wrong_url", "hash", "wrong_level", "different_date", "conflict"])
def test_invalid_official_does_not_affect_cash_or_approve_a_date(local, issue):
    held = local.options["_observations"]["official_benchmark"]
    if issue == "wrong_url":
        local.archive.sources[b.main.PREVIOUS]["url"] = b.main.OFFICIAL.replace("008888", "008887")
    elif issue == "hash":
        local.archive.raw[b.main.ISSUER] += b" "
    elif issue == "wrong_level":
        held["levels"] = digest("revised")
    elif issue == "different_date":
        held["dates"] = DAYS[1:3]
    else:
        local.options["_rating_checks"]["official_benchmark"]["status"] = "CONFLICT"
    notes = _apply(local.options)
    assert notes["official_benchmark"]["status"] == "VERSION_REVIEW"
    assert notes["cash_rate"]["status"] == "CASH_TERMS_REQUIRED"
    assert "official_benchmark" not in local.options


def test_shared_copy_cannot_override_older_version_or_cross_cutoff(local):
    meta = local.shared[b.history.PBC + "index.html"][1]
    meta["sha256"] = digest("changed")
    result = _apply(local.options)
    assert result["cash_rate"]["status"] == "VERSION_REVIEW"
    meta["received_at"] = (AT + timedelta(seconds=1)).isoformat()
    result = _apply(local.options)
    assert "共用原件" not in result["cash_rate"]["basis"]
    assert result["cash_rate"]["status"] == "CASH_TERMS_REQUIRED"


def test_partial_permission_and_completed_check_remain_intact(local):
    field = "official_benchmark"
    local.options["_rating_checks"][field] = dict(status="CHECKED", original=digest("issuer"))
    local.options["_observations"][field]["dates"] = DAYS[1:2]
    local.options[field] = DAYS[:1]
    assert "获准使用 1 日" in _apply(local.options)[field]["basis"]
    assert local.options[field] == DAYS[:1]
    local.options[field] = DAYS
    assert _apply(local.options)[field] is None
    assert local.options[field] == DAYS


@pytest.mark.parametrize("issue", ["scope", "owner", "day", "old", "future"])
def test_changed_scope_clears_stale_notes(local, issue):
    _apply(local.options)
    args = {}
    if issue in ("scope", "owner"):
        args["scope"] = Scope(OWNER if issue == "scope" else digest("other"), b.history.CODE, "read",
                              (AT - timedelta(seconds=int(issue == "scope"))).isoformat())
    elif issue == "day":
        args["days"] = DAYS[1:]
    else:
        args["at"] = AT + timedelta(seconds=1 if issue == "future" else -1)
    assert not any(_apply(local.options, **args).values())


def test_peer_recheck_binds_catalog_and_only_claims_replayed_markets(local, monkeypatch):
    proof = {"catalog": "version"}
    checks = local.options["_rating_checks"]
    checks.update(peer_benchmarks=dict(status="REVIEW_REQUIRED", source="CHIP_DISCLOSURE",
                                       references=b.docs.exposure.MONTHLY),
                  theme_group=dict(status="CHECKED", members=list(b.docs.GROUP), receipt=digest(proof), grant="v1"),
                  price_metrics=dict(as_of=b.history.AS_OF, sessions=len(DAYS), basis="PRICE_COMPONENT_ONLY",
                                     composite_verified=False, missing={"990001.CSI": "EMPTY"},
                                     price_series=5, version=digest("prices")))
    ctx = dict(catalog=digest(proof))
    classes = {c: SimpleNamespace(benchmark="指数收益率×95%+" + ("人民币" if c == "008888" else "") +
                                  "活期存款税后利率×5%") for c in b.docs.GROUP}
    monkeypatch.setattr(b.idx, "_context", lambda *a: ctx)
    monkeypatch.setattr(b.history, "_grant_info", lambda *a: SimpleNamespace(fingerprint="v1"))
    monkeypatch.setattr(b.docs, "_binding", lambda *a: {})
    monkeypatch.setattr(b.docs, "_replay", lambda *a: (classes, {}, proof))
    monkeypatch.setattr(b.idx, "_lookup", lambda ctx, market: market)
    monkeypatch.setattr(b.idx, "_packet", lambda p, market, cutoff: (b"{}", dict(proof=market)))
    monkeypatch.setattr(b.idx, "_matches", lambda *a: [])
    result = _apply(local.options)["peer_benchmarks"]
    assert "三个市场" in result["basis"] and "980017" in result["basis"] and "5 组价格" in result["basis"]
    assert "peer_benchmarks" not in local.options
    monkeypatch.setattr(b.idx, "_matches", lambda raw, market: ["990001.CSI"] if market == "CSI" else [])
    updated = _apply(local.options)["peer_benchmarks"]
    assert "三个市场" not in updated["basis"] and updated["version"] != result["version"]
    checks["theme_group"]["receipt"] = digest("new")
    assert _apply(local.options)["peer_benchmarks"]["status"] == "VERSION_REVIEW"
    assert "peer_benchmarks" not in local.options
