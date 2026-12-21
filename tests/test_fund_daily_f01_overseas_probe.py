"""不联网。仅回放小型汇率对照及来源权限限制。"""

import pytest
from app.commands import fund_daily_f01_overseas_probe as probe

CUTOFF = "2026-12-16T00:30:00+08:00"


def _sample():
    return {"url": probe.FX, "status": "SAMPLE",
            "rows": [{"trade_date": probe.DAYS[0], "usd_cny": "6.7066"},
                     {"trade_date": probe.DAYS[1], "usd_cny": "6.7057"}]}


def test_pair_quoted_per_hundred_only_once():
    result = probe.compare(probe.PUBLIC, _sample(), CUTOFF)
    assert [r["comparison"] for r in result] == ["MATCH", "MATCH"]
    assert [r["cny_per_usd"] for r in result] == ["6.7066", "6.7057"]


@pytest.mark.parametrize("bad", [
    {"usd_units": 1}, {"columns": ["日期", "日元"]}, {"observed_at": CUTOFF},
    {"selected": [["2026-12-15", "670.66"]] * 2}, {"started_at": "2026-12-16T17:00:00+08:00"},
])
def test_bad_date_order_unit_or_pair(bad):
    with pytest.raises(ValueError):
        probe.compare(probe.PUBLIC | bad, _sample(), CUTOFF)


def test_missing_and_conflicting_values_do_not_pass():
    sample = _sample()
    sample["rows"].pop()
    sample["rows"][0]["usd_cny"] = 670.66
    result = probe.compare(probe.PUBLIC, sample, CUTOFF)
    assert [r["comparison"] for r in result] == ["CONFLICT", "MISSING_PRIOR"]
    sample["rows"] *= 2
    with pytest.raises(ValueError, match="DUPLICATE_FX"):
        probe.compare(probe.PUBLIC, sample, CUTOFF)


def test_no_overwrite_or_extra_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "BASE", tmp_path)
    monkeypatch.setattr(probe, "storage_check", lambda since: None)
    monkeypatch.setattr(probe, "review", lambda: {"production_accepted": 0})
    probe.main()
    probe.main()
    path, = tmp_path.iterdir()
    path.write_bytes(b"older report")
    with pytest.raises(ValueError, match="PROBE_CHANGED"):
        probe.main()
    assert path.read_bytes() == b"older report"
