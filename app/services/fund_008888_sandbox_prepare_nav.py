"""复用定时净值、分红的计划、授权与逐页解析，仅在本次演练目录持久化。"""

from datetime import date, timedelta
from hashlib import sha256

from app.db.session import get_engine
from app.services import fund_f03_nav as nav
from app.services.direction_1d_protocol import calendar, digest
from app.services.fund_008888_daily_scope import CODE
from app.services.fund_008888_round_prepare import _market
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_exposure_common import _publish, now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import _session
from app.services.material_file_access import physical_path


class _Pages(nav.Pages):
    def _save_raw(self, raw):
        key = sha256(raw).hexdigest()
        path = self.root / "raw" / (key + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        if not physical_path(path).exists():
            _publish(path, raw)
        require(self._read_raw(key) == raw, "NAV_RAW")
        return key

    def _read_raw(self, sha):
        path = self.root / "raw" / (sha + ".json")
        require(path.resolve() == path, "NAV_PATH")
        return physical_path(path).read_bytes()


def refresh(batch, service, cutoff):
    """当前补查结果只用于核对同步，预测端另取截点前可见、已收且无冲突的版本。"""
    guard = service.guard
    guard()
    started = now()
    scope = scope_of(bound(batch))
    require(service.scope.keys() == scope.keys() and scope.cutoff == cutoff.isoformat()
            and list(nav.validate_registered_codes((CODE,))) == [CODE], "NAV_SCOPE")
    sessions, version = calendar()
    end = cutoff.date() - timedelta(days=1)
    month = nav.last_completed_month(cutoff.date())
    days = {date.fromisoformat(str(d)) for d in service.nav_dates}
    require(days.issubset(sessions) and all(month.replace(year=month.year - 3, day=1) <= d <= end for d in days)
            and sessions[0] <= end and end.year <= sessions[-1].year, "NAV_DATES")
    days.update(d for d in sessions if end - timedelta(days=13) <= d <= end)
    days = tuple(sorted(days))
    start = min(end - timedelta(days=13), *days)
    with _session() as session:
        snapshot = nav._snapshot(session, CODE, start, end)
    require(snapshot.symbol == CODE + ".OF", "NAV_SHARE")
    root = batch / "nav"
    root.mkdir(exist_ok=False)
    transport = nav.Transport(guard, verify_grant=lambda grant, api: nav._current_grant(get_engine(), grant, api))
    try:
        pages = _Pages(root, cutoff, snapshot.grants, transport, guard)
        ranges = nav._plan(pages, snapshot, days, sessions, end, version)
        result, staged, dividends = nav._collect(snapshot, pages, ranges, days, CODE)
    finally:
        transport.close()
    guard()
    with _session() as session:
        require(nav._identity(snapshot) == nav._identity(nav._snapshot(session, CODE, start, end)), "NAV_BASELINE")
    manifest = dict(binding=digest(scope.keys()), baseline=nav._identity(snapshot), result=result,
                    additions={k: [r.content_hash for r in rows] for k, rows in staged.items()},
                    dividends=[r.content_hash for r in dividends], formal=False)
    save(root / "result.json", manifest, share_materials=False)
    require(read(root / "result.json") == manifest, "NAV_READBACK")
    prices = _market([CODE], directory=batch, cutoff=scope.cutoff, expected=cutoff, check_budget=guard,
                     required_dates={CODE: list(service.nav_dates)})["items"][0]
    require(not prices["conflicts"] and not result["nav_conflicts"], "NAV_CONFLICT")
    return dict(scope=[CODE], checked_at=started.isoformat(), information_cutoff=scope.cutoff, formal=False,
                status="SUCCEEDED" if result["status"] == "SUCCEEDED" else "PARTIAL_SUCCESS",
                items=[dict(result, read_back_at=now().isoformat())], forecast_prices=prices)
