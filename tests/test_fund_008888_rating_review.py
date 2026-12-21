"""区分已核、待授权和缺失，旧批次沿用其原始派工摘要。"""

from datetime import datetime

import pytest
from app.services import fund_008888_rating_review as r
from app.services import fund_stage4_rating as stage
from app.services import fund_stage4_rating_pages as pages
from app.services.direction_1d_protocol import calendar
from app.services.fund_evidence_index import Scope

AT = datetime.fromisoformat("2026-12-18T18:25:00+08:00")
END = "2026-11-30"
DATES = [str(d) for d in calendar()[0] if "2023-11-30" <= str(d) <= END]


def inputs():
    observed = {key: dict(reason="NEEDS_RIGHTS", dates=DATES, originals=["abc"])
                for key in ("dividend", "dividend:012630", "dividend:012970")}
    observed["official_benchmark"] = dict(reason="NEEDS_RIGHTS", dates=DATES[:-38], originals=["test"])
    data = dict(nav=DATES, index_980017=DATES, _observations=observed, _chip_review="RATING_REVIEW_V1",
                theme_group=True, peer_eligibility=True)
    data.update({"nav:" + peer: DATES for peer in stage.PEERS})
    return dict(sessions=DATES, month_end=END, available=data, peers=stage.PEERS)


def test_17_keys_make_15_open_jobs_and_no_new_dividend_query(tmp_path, monkeypatch):
    opts = inputs()
    out = r.summarize(opts, AT)
    assert set(out["rows"]) == set(r.LABELS) == set(stage.CHIP_ACTIONS)
    assert set(out["accepted"]) == {"peer_eligibility", "theme_group"}
    assert not out["ready"] and not out["published"]
    assert len(out["pending"]) == 15
    assert all(out["rows"][k]["action"] for k in out["pending"])
    for key in ("dividend", "dividend:012630", "dividend:012970"):
        item = out["rows"][key]
        assert item["approved_days"] == item["unseen_days"] == 0
        assert item["status"] == "REVIEW" and item["observed_unapproved_days"] == 726
    assert out["rows"]["official_benchmark"]["unseen_days"] == 38
    monkeypatch.setattr(pages, "collect", lambda *a, **kw: pytest.fail("repeat collection"))
    result = stage.maintain(Scope("a" * 64, r.CODE, "test", AT.isoformat()), options=opts, directory=tmp_path,
                            budget=lambda: None, clock=lambda: AT)
    assert set(result["actions"]) == set(out["pending"])
    assert result["missing_dates"] == dict(official_benchmark=38, cash_rate=726)


def test_legacy_inputs_preserve_historical_action_scope():
    opts = inputs()
    del opts["available"]["_chip_review"]
    out = r.summarize(opts, AT)
    assert out["rows"]["dividend:012630"]["action"] is None
    assert out["rows"]["contract"]["action"] is None


def test_live_review_checks_scope_reuses_and_detects_changed_position(tmp_path, monkeypatch):
    versions = iter(["abc", "abc", "old", "new"])
    monkeypatch.setattr(r, "check_storage", lambda: None)
    monkeypatch.setattr(r, "now", lambda: AT)
    monkeypatch.setattr(r.AccountReaders, "positions",
                        lambda self, scope: dict(positive=True, business_version=next(versions)))
    monkeypatch.setattr(r.AccountReaders, "rating_options", lambda self, scope: inputs())
    saved = r.review(tmp_path, "a" * 64, "2026-12-18", AT)
    assert r.review(tmp_path, "a" * 64, "2026-12-18", AT) == saved
    with pytest.raises(ValueError, match="BINDING"):
        r.review(tmp_path, "b" * 64, "2026-12-18", AT)
    with pytest.raises(ValueError, match="POSITION_CHANGED"):
        r.review(tmp_path, "a" * 64, "2026-12-18", AT, force=True)
    assert r.read(tmp_path / "rating-review.json") == saved
