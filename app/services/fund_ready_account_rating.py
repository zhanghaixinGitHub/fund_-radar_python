"""F05 只读当月评分资料。补件从本月原件开始，引用另读发布并按同一原件重算。"""

import json
from dataclasses import replace
from datetime import date, timedelta

from sqlalchemy import text

from app.models.fund import SimulationMarketRefresh
from app.repositories.fund_sync import TUSHARE_SOURCE_CODE as TS
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_daily_rating_sources import raw_input, read_published_rating
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav import _snapshot, _usable
from app.services.fund_f03_rating import calculate_rating, check_readback
from app.services.fund_rating_disclosure import SINCE as DISCLOSURE_FROM
from app.services.fund_rating_disclosure import VERSION as DISCLOSURE_VERSION
from app.services.fund_rating_period import last_completed_month
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.material_content import source_exists, source_text


def dossier(code, cutoff):
    """只查该份额的已登记指针。跨月不续用，损坏的同月原件不能静默放行。"""
    root = archive_root()
    pointer = root / "pipeline" / "updates" / f"{code}.json"
    if not source_exists(pointer):
        return None, None
    value = json.loads(source_text(pointer, encoding="utf-8"))
    if value["fund_code"] != code:
        raise ValueError("READY_DOSSIER_SHARE")
    observed = date.fromisoformat(value["as_of_date"])
    if observed.replace(day=1) != last_completed_month(cutoff.date()).replace(day=1):
        return None, None
    ref = value["dossier"]
    record = raw_input(code, cutoff.date(), dossier_ref=ref, root=root, frozen_at=cutoff)
    if record["as_of"] != str(observed) or stamp(record["bundle"]["verified_at"]) > stamp(cutoff):
        raise ValueError("READY_DOSSIER_VERSION")
    return ref, record


def _visible(row, cutoff):
    # 仅有公告日而没有公开时刻时，不用当天资料。被改过的记录不能倒填较早轮次。
    if max(row.created_at, row.updated_at) > cutoff or row.nav_date >= cutoff.date():
        return False
    if row.ann_date and not row.nav_date <= row.ann_date <= cutoff.date():
        return False
    if row.source_published_at:
        return row.source_published_at <= cutoff and row.source_published_at.astimezone(ZONE).date() >= row.nav_date
    return row.ann_date is not None and row.ann_date < cutoff.date()


def _coverage(snapshot, watermark, cutoff, through, days):
    grants = {name: g for name, g in snapshot.grants.items() if g.verified <= cutoff}
    visible = [(row, source) for row, source in snapshot.navs if _visible(row, cutoff)]
    selected, conflicts = _usable(replace(snapshot, grants=grants, navs=visible))
    # 境外估值只列本份额已公布且可验证的实际日。缺失的跨市映射仍保留专项待办。
    if days is None:
        days = sorted(selected)
    dates = [str(d) for d in days]
    available = {"nav": [str(d) for d in days if d in selected]}
    if cutoff >= DISCLOSURE_FROM:
        # 当前授权不能倒签旧库。先保留冲突与已见日期，后续只由另验的当期原件补入。
        current = now()
        valid = [(row, src) for row, src in visible if src in grants and grants[src].verified <= row.created_at
                 and current < row.created_at + timedelta(days=grants[src].retention)]
        approved, _ = _usable(replace(snapshot, grants=grants, navs=valid))
        available["nav"] = [str(d) for d in days if d in approved and d not in conflicts]
        held = {str(d) for d in days if d in selected} - set(available["nav"])
        if held:
            hashes = sorted((str(row.nav_date), src, row.content_hash, str(row.created_at))
                            for row, src in visible if str(row.nav_date) in held)
            available["_observations"] = dict(nav=dict(reason="HISTORICAL_GRANT_PENDING", dates=sorted(held),
                                                       originals=[digest(hashes)]))
    if snapshot.symbol == "017437.OF" and cutoff >= DISCLOSURE_FROM:
        # 结算同步完成无法证明整个境外评分期的现金分配和实施情况。
        return dates, available
    if snapshot.symbol == "002112.OF":
        from app.services.fund_002112_trial_rating import SINCE

        # 同步时间只说明账本巡检已执行。三年分红需对应份额、日期范围和实施证据。
        if cutoff >= SINCE:
            return dates, available
    if snapshot.symbol == "008888.OF":
        from app.services.fund_ready_runtime import FIRST_DAY

        # 手动行情同步即使查询为空也可能推进模拟结算水位。新轮月评不得据此认定三年全期分红。
        # 个别已入库事件同样不能证明其余日期，另由对应区间的同版证据核验。
        if cutoff.astimezone(ZONE).date() >= FIRST_DAY:
            return dates, available
    grant = grants.get(TS)
    checked = watermark.dividends_verified_at if watermark and watermark.status == "SUCCEEDED" else None
    if (grant and "fund_div" in grant.apis and checked and grant.verified <= checked <= cutoff
            and checked.astimezone(ZONE).date() > through):
        available["dividend"] = dates
    return dates, available


def options(session, code, cutoff, *, scope=None):
    through = last_completed_month(cutoff.date())
    start = through.replace(year=through.year - 3, day=1)
    ref, record = dossier(code, cutoff)
    end = None
    days = None
    if code != "017437":
        sessions, _ = calendar()
        days = [d for d in sessions if start <= d <= through]
        if days and through <= sessions[-1] and days[-1].replace(day=1) == through.replace(day=1):
            end = str(days[-1])
    snapshot = _snapshot(session, code, start, through)
    watermark = session.get(SimulationMarketRefresh, code)
    dates, available = _coverage(snapshot, watermark, cutoff, through, days)
    if code == "017437" and record and dates and record["as_of"] == dates[-1]:
        end = record["as_of"]
    if record and end and record["as_of"] != end:
        raise ValueError("READY_DOSSIER_MONTH_END")
    result = dict(sessions=dates, available=available, month_end=end)
    if ref:
        result["dossier_ref"] = ref
    if code == "008888" and end:
        from app.services.fund_ready_account_chip import chip_coverage

        peers, chip = chip_coverage(record, dates, cutoff, snapshot.grants.get(TS), review_end=end)
        result["peers"] = peers
        if "_observations" in chip and "_observations" in available:
            available["_observations"].update(chip.pop("_observations"))
        available.update(chip)
    if scope and dates:
        from app.services.fund_stage4_rating_access import existing

        if scope.fund_code != code or scope.keys()["cutoff"] != stamp(cutoff):
            raise ValueError("READY_RATING_SCOPE")
        if cutoff >= DISCLOSURE_FROM:
            available["_disclosure"] = DISCLOSURE_VERSION
        existing(session, scope, cutoff, dates, available)
        if code == "008888":
            from app.services.fund_008888_applicable import attach

            attach(session, scope, cutoff, result)
        if code == "002112":
            from app.services.fund_002112_trial_rating import apply_existing

            apply_existing(snapshot, scope, cutoff, dates, available)
    return result


def read_rating(session, scope, cutoff):
    """不凭发布状态认定分数。先核合法有效期，再比对原件、各项计算和读回。"""
    code = scope.fund_code
    _, record = dossier(code, cutoff)
    if not record:
        return None
    row = session.execute(text("""
        SELECT b.batch_id,b.completed_at FROM fund_rating_current c JOIN fund_rating_batch b USING(batch_id)
        JOIN fund_rating_result r USING(batch_id)
        WHERE r.fund_code=:code AND r.status IN ('PARTIAL','SCORED') AND b.status='PUBLISHED'
              AND NOT b.withdrawn AND b.as_of_date=:day AND b.completed_at<=:cutoff AND r.valid_until>:cutoff
        ORDER BY b.completed_at DESC, b.batch_id DESC LIMIT 1
    """), dict(code=code, day=date.fromisoformat(record["as_of"]), cutoff=cutoff)).mappings().first()
    if not row or str(row["batch_id"]) == scope.batch_id:
        return None
    receipt = read_published_rating(session, code, record["as_of"], batch_id=row["batch_id"])
    if not receipt or digest(receipt["bundle"]) != digest(record["bundle"]):
        return None
    calculated = calculate_rating(code, cutoff.date(), record["bundle"], frozen_at=cutoff, root=archive_root())
    bound = check_readback(calculated, receipt)
    return dict(owner_hash=scope.owner_hash, fund_code=code, published_at=row["completed_at"].isoformat(),
                batch_id=str(row["batch_id"]), version=digest([row["batch_id"], bound["public"]]),
                value=bound["public"], read_back=bound["read_back"])
