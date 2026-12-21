"""公开查阅目录不提升原件权限，也不改变冻结评分。"""

import json
from copy import deepcopy
from datetime import timedelta

import pytest
from app.services import fund_008888_free_sources as routes
from app.services import fund_008888_rating_review as rating
from app.services import fund_stage4_rating as stage
from app.services.direction_1d_protocol import calendar
from app.services.fund_daily_profiles import trial_reminder
from app.services.fund_exposure_common import read

AT = routes.documents.REVIEW_FROM + timedelta(minutes=15)
DAYS = [str(d) for d in calendar()[0] if "2023-11-30" <= str(d) <= "2026-11-30"]


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setattr(routes, "registrations", lambda at: {"TUSHARE_PRO_FUND": {"apis": ["daily"]}})
    monkeypatch.setattr(routes.documents, "now", lambda: AT)
    observations = {key: dict(reason="N", dates=DAYS, originals=["a"])
                    for key in ("dividend", "dividend:012630", "dividend:012970")}
    observations["official_benchmark"] = dict(reason="N", dates=DAYS[:-38], originals=["b"])
    data = dict(nav=DAYS, index_980017=DAYS, _observations=observations, _chip_review="RATING_REVIEW_V1",
                theme_group=True, peer_eligibility=True)
    data.update({"nav:" + peer: DAYS for peer in stage.PEERS})
    return dict(sessions=DAYS, month_end=DAYS[-1], available=data, peers=stage.PEERS)


def test_all_routes_respect_scope_and_do_not_certify(options):
    original = deepcopy(options)
    result = routes.review(AT, options=options)
    assert options == original and not result["accepted"] and not result["published"]
    assert set(result["pending"]) == routes.EXPECTED and len(result["pending"]) == 15
    assert not result["candidate_grants_added"] and not result["outbound_requests"]
    for row in result["rows"].values():
        assert row["sources"] and row["rights"] and row["needs"] and row["action"] and row["affects"]
        assert not row["candidate_authorized"]
        assert all(page["url"].startswith("https://") for page in row["sources"] + row["rights"])
    obs = result["rows"]["official_benchmark"]["observed"]
    assert (obs["unseen_days"], obs["observed_unapproved_days"], obs["approved_days"]) == (38, 688, 0)
    assert result["rows"]["cash_rate"]["observed"]["unseen_days"] == 726
    body = routes.markdown(result)
    assert routes.markdown(json.loads(json.dumps(result, sort_keys=True))) == body
    assert "033193" in body and "990001" in body and "未发送" in body
    assert all(page["after_month_end"] for page in result["rows"]["contract"]["later_notices"])


def test_registration_change_does_not_change_ready_or_readmit(options, monkeypatch):
    old = routes.brief(routes.review(AT, options=options))
    monkeypatch.setattr(routes, "registrations", lambda at: {"CHINAAMC": dict(apis=["data"])})
    current = routes.brief(routes.review(AT, options=options))
    assert old["registration_version"] != current["registration_version"]
    assert old["pending"] == current["pending"] and current["accepted"] == []
    assert "rows" not in current


def test_live_review_saves_compact_routes_and_reuses(tmp_path, options, monkeypatch):
    class Reader:
        def __init__(self, root):
            assert root == tmp_path

        def positions(self, scope):
            return dict(positive=True, business_version="a")

        def rating_options(self, scope):
            return options

    monkeypatch.setattr(rating, "AccountReaders", Reader)
    monkeypatch.setattr(rating, "check_storage", lambda: None)
    monkeypatch.setattr(rating, "now", lambda: AT)
    result = rating.review(tmp_path, "a" * 64, "2026-12-18", AT)
    assert result == read(tmp_path / "rating-review.json")
    assert result["free_sources"]["pending"] == result["pending"]
    monkeypatch.setattr(routes, "review", lambda *a, **kw: pytest.fail("duplicate"))
    assert rating.review(tmp_path, "a" * 64, "2026-12-18", AT) == result


@pytest.mark.parametrize("offset", [-1, 0, 1, 15])
def test_checklist_boundaries(offset):
    when = AT + timedelta(days=offset)
    for code, term in [("008888", "033193"), ("002112", "000171")]:
        assert (term in trial_reminder(code, when)) is (offset == 1)
    assert trial_reminder("017437", when) == ""
    assert trial_reminder("008888", None) == ""
