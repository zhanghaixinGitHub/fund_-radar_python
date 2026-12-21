"""只使用内存小样本，无联网、数据库、评分发布及目录写入。"""

import pytest
from app.commands import fund_daily_rating_dependencies as probe


def nav_fixture():
    doc = {"code": 0, "data": {"has_more": False, "fields": ["ts_code", "nav_date", "ann_date", "unit_nav"],
                              "items": [["002112.OF", "20261124", "20261125", "1.01"],
                                        ["002112.OF", "20261130", "20261201", "1.02"]]}}
    ref = {"params_without_credentials": {"ts_code": "002112.OF", "start_date": "20261125", "end_date": "20261130"}}
    return doc, ref


def test_nav_does_not_silently_include_unrequested_rows(monkeypatch):
    monkeypatch.setattr(probe, "_original", lambda *_: nav_fixture())
    result = probe._nav({}, {})
    assert result["outside_request"] == 1 and result["month_end"] == "2026-11-30"
    assert "unit_nav" not in result


@pytest.mark.parametrize("case", ["pagination", "duplicate", "wrong_code", "late", "missing_month_end", "out_of_range"])
def test_nav_rejects_invalid_month_end(monkeypatch, case):
    doc, ref = nav_fixture()
    rows = doc["data"]["items"]
    if case == "pagination":
        doc["data"]["has_more"] = True
    elif case == "duplicate":
        rows.append(rows[-1])
    elif case == "wrong_code":
        rows[-1][0] = "008888.OF"
    elif case == "late":
        rows[-1][2] = "20261217"
    elif case == "out_of_range":
        ref["params_without_credentials"]["end_date"] = "20261126"
    else:
        rows.pop()
    monkeypatch.setattr(probe, "_original", lambda *_: (doc, ref))
    with pytest.raises(ValueError, match="RATING_PROBE_NAV"):
        probe._nav({}, {})


@pytest.mark.parametrize("case", ["missing", "default"])
def test_chip_cannot_count_defaults_as_replayed(monkeypatch, case):
    observed = dict.fromkeys(probe.NAMES, {})
    if case == "missing":
        observed.pop("return")
    monkeypatch.setattr(probe, "_archive", lambda _: {"observations": observed})
    monkeypatch.setattr(probe, "calculate", lambda _: {"dimensions": {"fee": {"state": "默认分"}}})
    with pytest.raises(ValueError, match="CHIP_DEFAULT"):
        probe._chip({"research_archive": {}})


def test_path_escape_and_changed_month_inputs_rejected(monkeypatch):
    with pytest.raises(ValueError, match="ARCHIVE"):
        probe._archive({"file": "../other.json", "sha256": "a" * 64})
    monkeypatch.setattr(probe, "_archive", lambda _: {"as_of_date": "2026-10-31"})
    with pytest.raises(ValueError, match="INPUT_BINDING"):
        probe._input({"fee": {"inputs": {"as_of_date": probe.MONTH}, "input_archive": {}}}, "fee")


def test_later_summary_cannot_replace_historical_terms(monkeypatch):
    doc = {"success": 1, "data": {"notice_date": "2026-12-02", "notice_title": "华宝基金产品资料概要"}}
    monkeypatch.setattr(probe, "_original", lambda *_: (doc, {"published_on": "2026-12-02"}))
    with pytest.raises(ValueError, match="NOTICE"):
        probe._notice({"legal_name": "华宝"}, "summary_ref", {}, "产品资料概要")
