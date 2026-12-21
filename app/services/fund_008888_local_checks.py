"""只复核当轮留下的历史、费用和目录样本。目录不能证明盈利预期、交易条件或正式发布。"""

import json
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.services.direction_1d_protocol import digest
from app.services.fund_008888_budget_trial import require, stamp, verify_raw
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_commander import identity
from app.services.fund_exposure_common import read
from app.services.material_file_access import original_bytes

CODE = "008888"
PROSPECTUS = "27d16fbd37fd9a98c21f708331ed973610b56d7c44fef65f3b5783664978e2d2"


def settlement(evidence):
    require(evidence["raw_sha256"] == PROSPECTUS, "SETTLEMENT_REVISION")
    raw = original_bytes(Path(evidence["raw_path"]), expected_hash=PROSPECTUS)
    normalized = re.sub(r"\s+", "", json.loads(raw)["data"]["notice_content"])
    sentence, = re.findall(r"投资者赎回申请生效后，基金管理人将在T[＋+]7日[（(]包括该日[）)]"
                           r"内将赎回款项划往基金份额持有人账户。", normalized)
    return dict(version=PROSPECTUS, original=sentence, limit="划款不等于到账，异常情形及实际渠道另核。")


def outcomes(worker, cutoff, end):
    doc = read(worker / "derived/history-observation.json")
    table = doc["history"]["factor_history"]
    require(cutoff <= stamp(doc["read_at"]) <= end and table["fund_code"] == CODE
            and stamp(table["cutoff"]) == cutoff and table["excluded_from_accuracy"] is True, "OUTCOME_TIME")
    counts = {h: Counter() for h in PERIODS}
    keys = set()
    for row in table["observations"]:
        start, finish = row["base_nav"], row["end_nav"]
        require(all(stamp(v["observed_at"]) <= cutoff and Decimal(v["value"]).is_finite()
                    and Decimal(v["value"]) > 0 and len(v["hash"]) == 64 for v in (start, finish)), "OUTCOME_NAV")
        a, b = Decimal(start["value"]), Decimal(finish["value"])
        actual = "UP" if b > a else "DOWN" if b < a else "FLAT"
        key = (row["horizon"], row["base"], row["target"])
        require(key not in keys and stamp(row["adopted_at"]) < cutoff
                and date.fromisoformat(row["base"]) < date.fromisoformat(row["actual_date"]) < cutoff.date()
                and row["actual"] == actual and row["decision"] in ("UP", "DOWN"), "OUTCOME_DUP_OR_DIRECTION")
        keys.add(key)
        count = counts[row["horizon"]]
        count["matches"] += int(row["decision"] == actual)
        count["sample_count"] += 1
    require(len(keys) == table["sample_count"] and all(counts[h][k] == table["horizons"][h][k]
            for k in ("sample_count", "matches") for h in counts), "OUTCOME_COUNT")
    return dict(sample_count=len(keys), matches={h: [c["matches"], c["sample_count"]] for h, c in counts.items()},
                receipt=digest(doc), eligible_for_accuracy=False)


def accounts(worker, binding, cutoff, end):
    doc = read(worker / "derived/account-check.json")
    execution, review, channels = doc["execution"], doc["review"], doc["channels"]
    require(cutoff <= stamp(doc["checked"]) <= end and cutoff <= stamp(execution["advice_as_of"]) <= end
            and execution["owner_scope"] == binding["owner_hash"]
            and execution["business_version"] == review["account_version"] and review["positive"] is True,
            "ACCOUNT_OWNER")
    distributor = channels["distributor"]
    require(cutoff <= stamp(distributor["at"]) <= end, "ACCOUNT_CHANNEL_TIME")
    verify_raw(distributor["raw_path"], distributor["raw_sha256"])
    for source in channels["originals"]:
        evidence = source["evidence"]
        require(stamp(evidence["available_at"]) <= end and source["id"] == evidence["id"]
                and date.fromisoformat(evidence["published_date"]) < cutoff.date(), "ACCOUNT_TERMS_TIME")
        verify_raw(evidence["raw_path"], evidence["raw_sha256"])
    bands = channels["fees"]
    require(channels["originals"] and review["fee_schedule_matches"] is True and bands == {
        "purchase_rate": "0.00", "redeem_bands": [{"min_days": 0, "max_days": 6, "rate": "0.015"},
                                                  {"min_days": 7, "max_days": None, "rate": "0.00"}]},
        "ACCOUNT_TERMS")
    terms, = [item["evidence"] for item in channels["originals"] if item["evidence"]["raw_sha256"] == PROSPECTUS]
    return dict(receipt=digest(doc), settlement=settlement(terms),
                channel_snapshot=distributor["at"], unconfirmed=review["at_execution"],
                fee_bands=bands, executable=False)


def _research(samples, cutoff):
    # 同机构、同股票、同预测年份才是可比的线索。目录没有研报原文，不传预测值和方向。
    comparable, seen = defaultdict(set), set()
    for field, sample in samples.items():
        if not field.startswith("report_") or sample["status"] != "SAMPLE":
            continue
        for row in sample["rows"]:
            if (row["timing"] != "CANDIDATE" or field != "report_" + row["symbol"]
                    or not row.get("institution_id") or not row.get("authors") or not row.get("article_id")
                    or date.fromisoformat(row["published_date"]) >= cutoff.date()):
                continue
            if row["article_id"] in seen:
                continue
            seen.add(row["article_id"])
            for year, value in (row.get("eps_by_year") or {}).items():
                if value is not None and str(year).isdigit() and int(year) >= cutoff.year:
                    comparable[row["symbol"], row["institution_id"], year].add(row["published_date"])
    return dict(reports=len(seen), comparable_groups=sum(len(days) >= 2 for days in comparable.values()),
                confirmed_revision=False)


def directories(directory, cutoff, end):
    data = read(directory / "worker-evidence/008888/observations/discovery.json")
    require(data["identity"] == identity(read(directory / "run.json")) and data["fund_code"] == CODE
            and stamp(data["cutoff"]) == cutoff <= stamp(data["observed_at"]) <= end
            and data["evidence_eligible"] is False, "DIRECTORY_TIME")
    groups = defaultdict(Counter)
    samples = data["details"]["samples"]
    for sample in samples.values():
        if not sample.get("observed_at"):
            require(sample["status"] == "ACCESS_STOPPED" and not sample["rows"], "DIRECTORY_UNDATED")
            groups[sample["group"]]["ACCESS_STOPPED"] += 1
            continue
        require(cutoff <= stamp(sample["observed_at"]) <= end, "DIRECTORY_SAMPLE")
        counts = groups[sample["group"]]
        counts[sample["status"]] += 1
        counts["time_pending"] += sample["timing_counts"].get("TIME_PENDING", 0)
    occurrences = [p for row in data["candidates"] for p in row["occurrences"]
                   if p.get("published_at") and stamp(p["published_at"]) <= cutoff]
    return dict(receipt=digest(data), groups={k: dict(v) for k, v in groups.items()},
                research=_research(samples, cutoff), article_occurrences=len(occurrences),
                article_links=len({p["url"] for p in occurrences}), evidence_eligible=False)
