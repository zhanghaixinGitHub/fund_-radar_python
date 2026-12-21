"""回放时只用内存中的行情和本地小夹具，不访问外网或实际账本。"""

import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path

import pytest
from app.commands import fund_daily_candidate_check as check

CUTOFF = datetime.fromisoformat("2026-12-16T00:30:00+08:00")
LATE = "2026-12-16T12:06:00+08:00"
FIELDS = ["ts_code", "trade_date", "pre_close", "close", "pct_chg"]
VALUES = ["000300.SH", "20261215", 100, 101, 1]


def _body(rows, more=False):
    return json.dumps({"data": {"fields": FIELDS, "items": rows, "has_more": more}, "code": 0}).encode()


def _row(source):
    return {"status": "REUSED_VERIFIED", "fund_code": "002112", "field": "CLOSE:000300.SH",
            "required_date": "2026-12-15", "observations": {"source": source, "quote": {
                "source_ref": "sample", "date": "2026-12-15",
                "close": "101.000", "previous_close": "100", "change_pct": 1}}}


def test_reused_shares_file_without_bypassing_cutoff(tmp_path, monkeypatch):
    monkeypatch.setattr(check, "PROJECT", tmp_path)
    data = _body([VALUES, ["000905.SH", *VALUES[1:]]])
    h = sha256(data).hexdigest()
    path = tmp_path / "data/fund-insights/market-workflow/sources" / (h + ".json")
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    row = _row({"id": "sample", "raw_sha256": h, "raw_path": str(path), "available_at": LATE,
                "published_date": "2026-12-15"})
    other = deepcopy(row)
    other["field"] = "CLOSE:000905.SH"
    args = {"002112": {"day": check.DAY, "fund_code": "002112", "items": [row, other],
                       "window": {"window_open_at": CUTOFF.isoformat()}}}
    reads = []

    def load(path, **kwargs):
        reads.append(path)
        return path.read_bytes()

    monkeypatch.setattr(check, "original_bytes", load)
    result = check.inspect(args, None)
    assert reads == [path] and result["production_accepted"] == 0
    assert result["counts"] == {"QUOTE_MATCH": 2} and result["timing"] == {"LATE_WITHOUT_EXACT_PUBLIC_TIME": 2}
    assert str(tmp_path) not in str(result)
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="BYTES_CHANGED"):
        check.inspect(args, None)


@pytest.mark.parametrize("column,wrong", [(0, "000905.SH"), (1, "20261214"), (2, 98), (3, 102), (4, -1)])
def test_wrong_identity_price_or_move(column, wrong):
    values = VALUES.copy()
    values[column] = wrong
    assert not check._match(_row({"id": "sample"}), check._quotes(_body([values])))


def test_ambiguous_unsafe_and_incomplete():
    with pytest.raises(ValueError, match="DUPLICATE"):
        check._quotes(_body([VALUES, VALUES]))
    with pytest.raises(ValueError, match="INCOMPLETE"):
        check._quotes(_body([VALUES], more=True))
    with pytest.raises(ValueError, match="PATH_INVALID"):
        check._path(_row({}), {"raw_sha256": "0" * 64, "raw_path": str(Path("..") / "escape.json")})


def test_evidence_times_are_not_interchangeable():
    assert check._timing({"received_at": LATE, "published_date": "2026-12-15"}, CUTOFF).startswith("LATE_")
    assert check._timing({"available_at": LATE, "published_at": LATE}, CUTOFF) == "TIME_CONFLICT"
    assert check._timing({"published_at": "2026-12-15T16:20:00+00:00"}, CUTOFF) == "PUBLIC_TIME_TO_VERIFY"
    assert check._timing({"published_at": "2026-12-15T00:01:00"}, CUTOFF) == "TIME_UNKNOWN"
    assert check._timing({"received_at": CUTOFF.isoformat()}, CUTOFF) == "OBSERVED_BY_CUTOFF"
