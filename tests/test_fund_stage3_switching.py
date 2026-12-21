"""T10 主备切换、故障归因和镜像防重。只用隔离样本。"""

import json
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from app.integrations.tushare import TushareIntegrationError
from app.services.fund_f03_sources import Unavailable, parse_market, read_announcements

from test_fund_f03_sources import AT, NOTICE, SCOPE, _fail, _market, _route, _row, _run, _sources, _task, market_data


@pytest.mark.parametrize(
    "reason,status",
    [
        ("UNKNOWN", "REVIEW_REQUIRED"),
        ("EMPTY", "REVIEW_REQUIRED"),
        ("TRUNCATED", "TEMPORARY_FAILURE"),
        ("NETWORK_ERROR", "TEMPORARY_FAILURE"),
        ("PROGRAM_ERROR", "REVIEW_REQUIRED"),
        ("UNIMPLEMENTED", "REVIEW_REQUIRED"),
        ("WRONG_SHARE", "REVIEW_REQUIRED"),
    ],
)
@pytest.mark.parametrize("first", [True, False])
def test_secondary_rejection_cannot_erase_actual_gap(reason, status, first):
    a, b = (reason, "DENIED") if first else ("DENIED", reason)
    record = _run(_route(lookup=_fail(a)), _route("BACKUP", lookup=_fail(b)))
    assert record["status"] == status and record["observations"]["reason"] == reason
    assert [v["reason"] for v in record["observations"]["source_checks"]] == [a, b]
    assert "evidence_index_ref" not in record


@pytest.mark.parametrize(
    "code,reason",
    [
        (401, "DENIED"),
        (403, "DENIED"),
        (429, "RATE_LIMITED"),
        (503, "NETWORK_ERROR"),
        (404, "PROVIDER_REJECTED"),
        (400, "PROVIDER_REJECTED"),
    ],
)
def test_http_status_without_leaking_credential(code, reason):
    req = httpx.Request("GET", "https://example.org/query?token=do-not-show")
    exc = httpx.HTTPStatusError("do-not-show", request=req, response=httpx.Response(code, request=req))
    primary = _route(lookup=_fail(exc))
    result = _run(primary)
    assert result["observations"]["reason"] == reason and "do-not-show" not in str(result)
    ok = _run(primary, _route("BACKUP"))
    assert ok["observations"]["route"] == "BACKUP"
    assert ok["observations"]["source_checks"][0]["reason"] == reason


@pytest.mark.parametrize(
    "exc,expected",
    [
        (NotImplementedError("do-not-show"), "UNIMPLEMENTED"),
        (AttributeError("do-not-show"), "PROGRAM_ERROR"),
        (ValueError("EXPOSURE_PROVIDER_REJECTED"), "PROVIDER_REJECTED"),
        (TushareIntegrationError("index", "do-not-show"), "PROVIDER_REJECTED"),
        (ValueError("PROVIDER_TRUNCATED"), "TRUNCATED"),
    ],
)
def test_unimplemented_and_nonspecific_errors_are_not_license_failures(exc, expected):
    result = _run(_route(lookup=_fail(exc)), _route("BACKUP", permit=lambda *_: False))
    assert result["observations"]["reason"] == expected and result["status"] != "ACCESS_REQUIRED"
    assert "do-not-show" not in str(result)


@pytest.mark.parametrize(
    "reason", ["DENIED", "TRUNCATED", "UNKNOWN", "UNIMPLEMENTED", "NETWORK_ERROR", "NOT_PUBLISHED"]
)
def test_repeated_attempt_does_not_relabel_failures_as_empty(reason):
    calls = Mock(side_effect=Unavailable(reason))
    source = _sources(_route(lookup=lambda *_: None, fetch=calls))
    for _ in range(2):
        result = source.consume(_task(), scope=SCOPE)
        assert result["observations"]["reason"] == reason
    calls.assert_called_once()


def test_mirror_never_replaces_source_or_counts_as_independent():
    primary = _route(origin="https://PRIMARY.EXAMPLE/one")
    mirror = _route("MIRROR", origin="https://primary.example/two")
    assert _run(primary, mirror)["observations"]["independent_sources"] == 1
    rejected = replace(primary, permit=lambda *_: False)
    assert _run(rejected, mirror)["status"] == "REVIEW_REQUIRED"
    unreachable = replace(mirror, lookup=lambda *_: pytest.fail("同一上游被拒不能再从镜像取件"))
    assert _run(rejected, unreachable)["status"] == "REVIEW_REQUIRED"
    pull = Mock()
    empty = replace(mirror, lookup=lambda *_: None, fetch=pull)
    assert _run(rejected, empty)["status"] == "REVIEW_REQUIRED"
    pull.assert_not_called()

    def same(*_):
        return dict(_row(), evidence_sha256="c" * 64)

    assert _run(_route(lookup=same), _route("OTHER", lookup=same))["observations"]["independent_sources"] == 1


def test_mirror_cannot_block_missing_primary_fetch():
    pull = Mock()
    primary = _route(lookup=lambda *_: _row() if pull.called else None, fetch=pull)
    mirror = _route("MIRROR", origin="primary/")
    record = _run(primary, mirror)
    pull.assert_called_once()
    assert record["observations"]["route"] == "PRIMARY"
    assert record["observations"]["independent_sources"] == 1


def test_provider_not_published_contradiction_isolated_and_primary_unknown_visible():
    other = _route("BACKUP", lookup=_fail("NOT_PUBLISHED"))
    assert _run(_route(), other)["status"] == "MISMATCH"
    assert _run(_route(lookup=_fail("UNKNOWN")), other)["observations"]["reason"] == "UNKNOWN"


@pytest.mark.parametrize("bad", [None, False, [], {}, (), ""])
def test_empty_or_failed_verifier_cannot_pass(bad):
    result = _sources(_route(), verify=lambda *_: bad).consume(_task(), scope=SCOPE)
    assert result["status"] == "REVIEW_REQUIRED" and "evidence_index_ref" not in result


def test_indeterminate_permission_never_reads_or_reports_actual_denial():
    result = _run(_route(permit=lambda *_: None, lookup=lambda *_: pytest.fail("no grant")))
    assert result["status"] == "REVIEW_REQUIRED" and result["observations"]["reason"] == "UNVERIFIED"


@pytest.mark.parametrize("code", [False, 1, -2002])
def test_service_error_is_not_incomplete_pagination(code):
    with pytest.raises(Unavailable, match="PROVIDER_REJECTED"):
        _market({**market_data(), "code": code})


def test_empty_duplicate_and_truncated_official_quote_are_not_evidence():
    data = dict(indexCode="980017", indexName="国证芯片", item=["timestamp", "close", "percent", "amount"], data=[])
    for changes, reason in [
        ({}, "EMPTY"),
        ({"has_more": True}, "TRUNCATED"),
        ({"data": [[AT.timestamp() * 1000 - 86400000, 99, -0.01, 30]] * 2}, "AMBIGUOUS"),
    ]:
        with pytest.raises(Unavailable, match=reason):
            parse_market("980017", json.dumps(dict(data={**data, **changes})).encode(), cutoff=AT)


def test_generator_cannot_be_consumed_by_page_validation_then_skip_body():
    raw = b"confirmed C share"
    from hashlib import sha256

    fake = Mock()
    fake.announcement.return_value = (raw, {"sha256": sha256(raw).hexdigest()})
    result = read_announcements(
        fake,
        "002112",
        iter([NOTICE]),
        pages=[1],
        last=1,
        total=1,
        known=lambda _: None,
        validate=lambda b: b == raw,
        guard=lambda: None,
    )
    assert len(result) == 1 and result[0]["id"] == NOTICE["id"]
    fake.announcement.assert_called_once()
    with pytest.raises(Unavailable, match="UNVERIFIED"):
        read_announcements(
            fake,
            "002112",
            [NOTICE],
            pages=[1],
            last=1,
            total=1,
            known=lambda _: None,
            validate=lambda _: False,
            guard=lambda: None,
        )
