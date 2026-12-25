"""账户条件没有通过，不抹掉已按当批发布正文读回的四期。"""

import pytest
from app.services import fund_daily_execution as report
from app.services import fund_daily_quality_readback as quality
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_exposure_common import save


@pytest.mark.parametrize("fault", [None, "different_job", "missing_file", "changed_period", "different_release",
                                   "period_count", "missing_view", "unreviewed", "other_fund", "unavailable"])
def test_diagnostic_has_no_authority_and_requires_the_same_four_periods(tmp_path, fault):
    binding = {"job_id": "first"}
    rows = [dict(horizon=h, direction_available=True, review_complete=True,
                 record_ids=[f"original:008888:{h}"]) for h in PERIODS]
    if fault == "unreviewed":
        rows[-1]["review_complete"] = False
    if fault == "unavailable":
        rows[0]["direction_available"] = False
    diagnostic = dict(release_id="original", periods=sorted(PERIODS), batch_hash=digest(binding),
                      view_hash=digest("view"), period_hash=digest(rows), advice_body=True, position_pending=True)
    checks = dict(fund_code="008888", passed=False, issues=["F03_EXECUTION_READBACK"], forecast_readback=diagnostic)
    if fault == "different_job":
        diagnostic["batch_hash"] = digest({"job_id": "second"})
    if fault == "changed_period":
        rows[0]["status"] = "REPLACED"
    if fault == "different_release":
        diagnostic["release_id"] = "other"
    if fault == "period_count":
        diagnostic["periods"].pop()
    if fault == "missing_view":
        diagnostic.pop("view_hash")
    if fault == "other_fund":
        checks["fund_code"] = "002112"
    if fault != "missing_file":
        save(tmp_path / "fund-business/008888/business-status.json",
             dict(identity=binding, fund_code="008888", periods=rows), share_materials=False)
    got = report._forecast_readback(tmp_path, binding, checks)
    assert got == ({} if fault else diagnostic)
    assert not checks["passed"] and "release" not in checks
    if fault == "unavailable":
        with pytest.raises(quality.DirectionUnavailable):
            quality._release_id(rows, "008888")
