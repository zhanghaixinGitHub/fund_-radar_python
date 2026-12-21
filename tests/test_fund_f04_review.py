"""小型对照样例。核验脚本不把缺证据的历史回放升级为实跑。"""

from hashlib import sha256

import pytest
from app.commands import fund_daily_f04_review as review
from app.services.direction_1d_protocol import canonical, digest


def sample():
    old, today, records, pages, history = {}, {}, [], {}, {}
    cutoff = "2026-12-16T00:30:00+08:00"
    for code in sorted(review.CODES):
        us = code == "017437"
        old[code] = dict(binding_hash=digest(code), planned_at=cutoff, release_id=None, status="legacy",
                         actual_models=[], usage={"total_tokens": 35})
        today[code] = dict(planned_at="2026-12-17T07:00:00+08:00" if us else "2026-12-17T00:30:00+08:00",
                           status="PAUSED", dispatch_count=0, started_at=None, config_matches_target=True,
                           schedule_matches_target=True)
        records.append(dict(fund_code=code, batch_hash=digest(code), cutoff=cutoff, release_hash=None,
                            report_hash=digest(code), java_report_matches=True, rating_matches=True,
                            java_rating_matches=True, java_applicability="CHANGED", current_forecast=False,
                            passed=False, issues=["OLD"], period_states={"T20_V1": "ESTIMATED_SAVED"}))
        pages[code] = dict(backend_generated="2026-12-16T10:22:11.100+08:00", shown_generated="2026-12-16T02:22:11Z",
                           captured=["2026-12-17T02:22:14Z", "2026-12-17T02:23:15Z"], report_hash=digest(code),
                           path=f"/portfolio/{code}?tab=advice", heading="已有建议需重新评估", exact_text_equal=True,
                           rendered_characters=[100, 100], official_accepted=False, periods_reopened_equal=True,
                           periods=["一日", "五日", "二十日", "半年"], estimated=["二十日"], limits_incomplete=["fees"],
                           independent_limits=us, company_rows=0)
        history[code] = dict(recorded_cutoff=cutoff, review_equal=4, reviewed_periods=4, omitted_review_fields=[],
                             directions_excluded_from_brief=True, evidence_checked=1, reading_references=2,
                             evidence_failures={"UNVERIFIED": 1}, brief_bytes=80, base_bytes=400, full_bytes=1600,
                             comparison_bytes=120)
    return dict(history=dict(funds=history, review_equal=12, evidence_checked=3, reading_references=6,
                             brief_bytes=240, base_bytes=1200, full_bytes=4800, comparison_bytes=360),
                execution=dict(days={"2026-12-16": {"items": old}, "2026-12-17": {"items": today}}),
                release=dict(items=records, historical=True), vue=dict(items=pages))


def test_report_checks_hash_and_does_not_overwrite(tmp_path, monkeypatch):
    versions = {}
    for name, data in sample().items():
        raw = canonical(dict(data, evidence_eligible=False, production_accepted=0)).encode()
        versions[name] = sha256(raw).hexdigest()
        (tmp_path / f"f04-{name}.json").write_bytes(raw)
    monkeypatch.setattr(review, "BASE", tmp_path)
    monkeypatch.setattr(review, "PINS", versions)
    monkeypatch.setattr(review, "storage_check", lambda *_: None)
    review.main()
    review.main()
    path = tmp_path / "f04-review.json"
    result = review.compare(**sample())
    assert path.read_bytes() == canonical(result).encode()
    assert result["production_accepted"] == 0 and not result["use_compact_by_default"]
    path.write_bytes(b"original")
    with pytest.raises(ValueError, match="REPORT_CHANGED"):
        review.main()
    assert path.read_bytes() == b"original"
    (tmp_path / "f04-vue.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="INPUT_VERSION"):
        review.main()


@pytest.mark.parametrize("change", ["batch", "release", "time", "scope", "coverage", "days", "reopen", "direction",
                                    "generated", "holding", "estimated", "total"])
def test_no_success_across_different_dates_owners_or_outputs(change):
    args = sample()
    report = args["release"]["items"][0]
    page = args["vue"]["items"]["017437"]
    history = args["history"]["funds"]["017437"]
    if change == "batch":
        report["batch_hash"] = digest("other")
    elif change == "release":
        report["release_hash"] = digest("other")
    elif change == "time":
        history["recorded_cutoff"] = "2026-12-16T07:00:00+08:00"
    elif change == "scope":
        del args["vue"]["items"]["008888"]
    elif change == "coverage":
        history["evidence_checked"] += 1
    elif change == "days":
        args["execution"]["days"]["2026-12-17"]["items"]["002112"]["dispatch_count"] = 1
    elif change == "reopen":
        page["exact_text_equal"] = False
    elif change == "direction":
        history["directions_excluded_from_brief"] = False
    elif change == "generated":
        page["shown_generated"] = "2026-12-16T02:22:12Z"
    elif change == "holding":
        page["path"] = "/portfolio/002112?tab=advice"
    elif change == "estimated":
        page["estimated"] = []
    else:
        args["history"]["full_bytes"] += 1
    with pytest.raises(ValueError, match="F04_"):
        review.compare(**args)
