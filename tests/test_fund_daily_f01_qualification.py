"""T10 同口径、日期、版本和主备失败测试。只使用内存样本。"""

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from app.commands.fund_daily_f01_qualification import sample_switches
from app.services.fund_source_qualification import Need, Sample, assess_sample, choose, page_check

DAY = date(2026, 12, 15)
CUTOFF = datetime.fromisoformat("2026-12-16T07:00:00+08:00")
CLOSE = datetime.fromisoformat("2026-12-15T16:00:00-05:00")
SEEN = datetime.fromisoformat("2026-12-16T06:15:00+08:00")
REV = "c" * 64
REQUEST = Need("NDX.US", "close", DAY, "点", CUTOFF, CLOSE, "REGULAR_CLOSE")
QUOTED = Sample("issuer", "original", "SAMPLE", True, "NDX.US", "close", DAY, "点", Decimal("120.9"),
                SEEN, received_version=REV, checked_version=REV, session="REGULAR_CLOSE")


@pytest.mark.parametrize(("change", "reason"), [
    ({"code": "QQQ.US"}, "WRONG_SHARE_OR_SECURITY"), ({"unit": "美元"}, "WRONG_BASIS"),
    ({"field": "adjusted"}, "WRONG_BASIS"), ({"session": None}, "WRONG_SESSION"),
    ({"session": "PRE_MARKET"}, "WRONG_SESSION"), ({"observed": None}, "TIME_UNVERIFIED"),
    ({"observed": SEEN.replace(tzinfo=None)}, "TIME_UNVERIFIED"),
    ({"observed": CLOSE - timedelta(seconds=1)}, "NOT_CLOSED"), ({"observed": CUTOFF.replace(second=1)}, "LATE"),
    ({"published": SEEN.replace(minute=16)}, "PUBLICATION_CONFLICT"),
    ({"published": SEEN, "publication_version": "d"*64}, "PUBLICATION_VERSION_UNVERIFIED"),
    ({"valid_until": CUTOFF}, "EXPIRED"), ({"checked_version": ""}, "VERSION_UNVERIFIED"),
    ({"status": "SUSPENDED"}, "SUSPENDED"), ({"allowed": False}, "NO_PERMISSION"),
    ({"status": "NOT_PUBLISHED"}, "NOT_PUBLISHED"), ({"revised": True}, "REVISION_PENDING"),
    ({"value": Decimal("NaN")}, "INVALID_VALUE"), ({"value": True}, "INVALID_VALUE"),
    ({"value": Decimal("0")}, "INVALID_VALUE"), ({"origin": ""}, "MISSING_IDENTITY"),
    ({"status": "success?"}, "UNKNOWN"),
])
def test_market_boundaries(change, reason):
    assert assess_sample(REQUEST, replace(QUOTED, **change)) == reason


def test_public_at_close_and_late_fetch_require_same_version():
    assert CLOSE.astimezone(CUTOFF.tzinfo).isoformat() == "2026-12-16T05:00:00+08:00"
    assert assess_sample(REQUEST, replace(QUOTED, observed=SEEN.replace(hour=5))) == "CANDIDATE"
    assert assess_sample(REQUEST, QUOTED) == "CANDIDATE"
    late = replace(QUOTED, observed=CUTOFF.replace(hour=11), published=CLOSE, publication_version=REV)
    assert assess_sample(REQUEST, late) == "CANDIDATE"
    assert assess_sample(REQUEST, replace(late, published=CLOSE.replace(hour=15))) == "NOT_CLOSED"


@pytest.mark.parametrize(("changes", "expected"), [
    ({"origin": "original"}, 1), ({"origin": "different"}, 1),
    ({"origin": "different", "checked_version": "d"*64, "received_version": "d"*64}, 2),
])
def test_independence(changes, expected):
    backup = replace(QUOTED, source="repost", **changes)
    assert choose(REQUEST, QUOTED, backup)["independent"] == expected


@pytest.mark.parametrize("reason", ["SUSPENDED", "NOT_PUBLISHED"])
def test_do_not_override_market_event_with_vendor_print(reason):
    first = replace(QUOTED, status=reason)
    assert choose(REQUEST, first, replace(QUOTED, origin="backup"))["decision"] == "QUARANTINE"


def test_switches_are_auditable():
    samples = sample_switches()
    assert len(samples) == 20
    assert samples["share"]["checks"][0]["reason"] == "WRONG_SHARE_OR_SECURITY"
    assert samples["truncated"]["checks"][0]["reason"] == "TRUNCATED"
    assert samples["mismatch"]["selected"] is None
    assert samples["parser_error"]["checks"][0]["reason"] == "FORMAT_CHANGED"
    assert samples["no_rights"]["checks"][1]["reason"] == "NO_PERMISSION"


@pytest.mark.parametrize(("pages", "last", "total", "unique", "expected"), [
    ((1, 2), 2, 82, 82, "COMPLETE"), ((1, 2), 2, 82, 81, "TRUNCATED"),
    ((1, 3), 3, 2, 2, "TRUNCATED"), ((1, 1), 2, 2, 2, "TRUNCATED"),
    ((1,), 1, 0, 0, "EMPTY"), ((1,), None, 3, 3, "TRUNCATED"), ((), None, None, None, "NOT_PAGED"),
])
def test_pagination(pages, last, total, unique, expected):
    assert page_check(pages, last, total, unique) == expected


def test_mismatched_receipt_stops_before_replay(monkeypatch):
    from app.commands import fund_daily_f01_qualification as qualification

    monkeypatch.setattr(qualification, "load_reports", lambda: ({}, {"prior": "v2"}))
    monkeypatch.setattr(qualification, "small_file", lambda path: b'{"input_sha256":{"prior":"v1"}}')
    monkeypatch.setattr(qualification, "review", lambda: pytest.fail("must stop on digest mismatch"))
    with pytest.raises(ValueError, match="QUALIFICATION_CHANGED"):
        qualification.crosscheck()
