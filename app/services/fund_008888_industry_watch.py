"""半导体行业目录只查缺日和修订。复用已有观察，不联网，不另存金额，不交给评分。"""

from datetime import datetime, time, timedelta

from app.integrations.fund_pilot_markets import FLOW
from app.services import fund_008888_sequences as market
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_daily_scope import trading_day
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_ready_sources_receipts import check

ROOT = PROJECT / ".local-runs"


def _snapshot(path, day, owner, days, version, at):
    from app.services.fund_f03_preparation import scope_of

    directory = path.parents[3]
    check(path.resolve() == path and path.stat().st_size <= 2 * 1024 * 1024)
    record = read(path)
    identity = record["identity"]
    bound = scope_of(read(directory / "run.json"))
    cutoff = datetime.combine(day, time(0, 30), ZONE)
    last = trading_day(identity["window"], cutoff)
    check(identity == read(directory / "commander.json")["identity"]
          and identity["owner_hash"] == owner == bound.owner_hash
          and identity["job_id"] == bound.batch_id and identity["day"] == day.isoformat()
          and identity["scope"] == [market.CODE] and record["fund_code"] == bound.fund_code == market.CODE
          and market._time(bound.cutoff) == market._time(record["cutoff"]) == cutoff
          and identity["window"]["calendar_version"] == version and record["evidence_eligible"] is False)
    sample = record["details"]["samples"]["sector"]
    check(cutoff <= market._time(sample["observed_at"]) <= market._time(record["observed_at"]) <= at
          and sample["group"] == "flows" and sample["url"].startswith(FLOW + "BK1036&klt=101&"))
    rows, ref = market._sample_rows(sample, "sector", days, at)
    check(0 < len(rows) <= 22)
    values = {}
    for row in rows:
        stamp = row["trade_date"]
        check(stamp not in values and stamp <= last
              and row["board"] == "BK1036" and row["method"] == "EASTMONEY_ORDER_CLASSIFICATION")
        values[stamp] = (market._number(row["main_net_cny"]), market._number(row["main_net_pct"]))
    return values, digest([identity, ref])


def audit(ctx, at, *, root=ROOT):
    """查最近八个自然日的原目录，各自最多含 22 个交易日。缺日、重复和变动分列。"""
    sessions, version = calendar()
    days = [d.isoformat() for d in sessions if d.isoformat() <= ctx["days"][-1]]
    check(version == ctx["calendar"] and days[-6:] == ctx["days"])
    batches, invalid, values, overlaps, conflicts = {}, [], {}, set(), set()
    for offset in reversed(range(8)):
        day = at.astimezone(ZONE).date() - timedelta(days=offset)
        path = root / f"daily-prediction-{day:%Y%m%d}-fund-008888/worker-evidence/008888/observations/discovery.json"
        if not path.is_file():
            continue
        try:
            rows, ref = _snapshot(path, day, ctx["owner_hash"], days, version, at)
        except (*market.INVALID, IndexError, AttributeError):
            invalid.append(day.isoformat())
            continue
        batches[day.isoformat()] = ref
        for stamp, row in rows.items():
            if stamp in values:
                overlaps.add(stamp)
                if row != values[stamp]:
                    conflicts.add(stamp)
            values[stamp] = row
    usable = set(values) - conflicts
    return dict(board="BK1036", through=days[-1], snapshots=batches, review=invalid, overlap=len(overlaps),
                revised=sorted(conflicts), missing_5=[d for d in days[-5:] if d not in usable],
                missing_20=[d for d in days[-20:] if d not in usable], evidence_eligible=False,
                industry_flow=None, status="DIRECTORY_ONLY" if batches else "UNAVAILABLE")
