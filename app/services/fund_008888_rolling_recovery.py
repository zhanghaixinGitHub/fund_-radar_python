"""随原收盘巡检执行。先保 14 份首收，五日资料使用独立限次与版本。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError

from app.integrations import tushare_access
from app.services import fund_008888_rolling as rolling
from app.services import fund_008888_rolling_source as source
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_industry_watch import audit
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_sources import _reason
from app.services.fund_ready_index_window import Deferred
from app.services.simulation_recovery import Busy, _lock, _write, check_storage

HOME = source.HOME
REVIEW_ERRORS = (*rolling.INVALID, RuntimeError, SQLAlchemyError, TimeoutError)


def _bounds(at, last):
    """不跨 00:30 截点或下一轮 17 点。历史缺口补取一律按新收件时刻留存。"""
    day = date.fromisoformat(last)
    limit = datetime.combine(at.date(), time(0, 30), ZONE)
    if at >= limit:
        limit = datetime.combine(at.date(), time(17), ZONE)
        if at >= limit:
            limit = datetime.combine(at.date() + timedelta(days=1), time(0, 30), ZONE)
    return limit, datetime.combine(day, time(22, 15), ZONE)


def _due(times, when):
    if when:
        times.append(datetime.fromisoformat(when) if isinstance(when, str) else when)


def collect(ctx, start_before, *, home=HOME):
    limits, wait, blocked = {}, [], {}
    providers = {}
    nav_ctx = dict(ctx, grant=source.grant_at(now(), source.NavProvider))
    source.check(ctx["grant"]["version"] == nav_ctx["grant"]["version"], "VERSION_CHANGED")
    deadline, nav_start = _bounds(now(), ctx["days"][-1])
    # 先给可采的股票留足时间，其余项目只读已有回执，不改变封存范围和授权版本。
    requests = rolling.requests(ctx["days"], stocks=ctx.get("weights"))
    for req in sorted(requests, key=lambda r: not tushare_access.is_free(r["api"])):
        api, code = req["api"], req["params"]["ts_code"]
        key = api + "/" + code
        binding = nav_ctx if api == "fund_nav" else ctx
        try:
            if source.load(binding, req, now(), home=home):
                continue
            if not tushare_access.is_free(api):
                limits[key] = "PAID_API_DISABLED"
                continue
            if api in blocked or api not in binding["grant"]["apis"]:
                limits[key] = blocked.get(api, "NO_PERMISSION_OR_PROVIDER_REJECTED")
                continue
            if api == "fund_nav" and now() < nav_start:
                limits[key] = "WAIT_NAV"
                _due(wait, nav_start)
                continue
            try:
                source.pending(binding, req, now(), home=home)
            except Deferred as old:
                # 单件已用尽机会或在等重试，不能挡住其他证券。全源冷却另由共享锁检查。
                limits[key] = str(old)
                _due(wait, old.retry_at)
                if str(old) in {"DENIED", "NO_PERMISSION", "PROVIDER_REJECTED"}:
                    blocked[api] = "NO_PERMISSION_OR_PROVIDER_REJECTED"
                continue
            if now() >= min(start_before, deadline - timedelta(seconds=30)):
                limits[key] = "DEFERRED"
                _due(wait, now() + timedelta(minutes=5))
                continue
            cls = source.NavProvider if api == "fund_nav" else source.SeriesProvider
            if cls not in providers:
                providers[cls] = cls()
            source.acquire(binding, req, providers[cls], deadline, home=home, start_before=start_before)
        except Deferred as exc:
            limits[key] = "DEFERRED" if not exc.attempts and str(exc) == "LATE" else str(exc)
            _due(wait, exc.retry_at)
            if str(exc) in {"DENIED", "NO_PERMISSION", "PROVIDER_REJECTED"}:
                blocked[api] = "NO_PERMISSION_OR_PROVIDER_REJECTED"
            if str(exc) in {"RATE_LIMITED", "NETWORK_ERROR"}:
                # 不把整个名单用作网络可用性探针。
                if not exc.retry_at:
                    _due(wait, now() + timedelta(minutes=30))
                break
        except tushare_access.TushareAccessDenied as exc:
            # 扣额前的限制未发出请求。保留具体原因，不继续逐个试探剩余额度。
            limits[key] = blocked[api] = _reason(exc)
            if str(exc) == "FREE_DAILY_LIMIT":
                reset = datetime.combine(now().date() + timedelta(days=1), time.min, ZONE)
                if reset < deadline:
                    _due(wait, reset)
            elif str(exc) == "RATE_LIMITED":
                _due(wait, now() + timedelta(minutes=5))
        except REVIEW_ERRORS as exc:
            limits[key] = _reason(exc)
    return sum(p.count for p in providers.values()), limits, min(wait, default=None)


def _display(value, places=2):
    return "待核" if value is None else f"{Decimal(str(value)):,.{places}f}"


def _summary(data, state):
    last = data["days"][-1]
    top = data["details"]["top10"]
    etf = data["brief"]["etf"] or {}
    units = data["details"]["shares"]
    estimate = data["details"]["estimated"]
    lines = ["# 008888 五日行情与基金份额", "",
             f"交易日为 {data['days'][1]} 至 {last}，基数日为 {data['days'][0]}。",
             f"已读回 {len(data['refs'])}/22 份区间回执。最后一份核验于 {data['available_at'] or '待核'}。",
             "只供当时已收到这些资料的后续批次研究。原有单日首收和历史预测不变。", "",
             f"目标基金 159995 五日价格变化 {_display(etf.get('return_pct'), 5)}%，"
             f"区间最大回撤 {_display(etf.get('max_drawdown_pct'), 5)}%。"
             f"前十按披露权重估算贡献 {_display(top['five_day']['combined_pp'], 6)} 个百分点。", "",
             "## 逐日变化", "",
             "份额单位为万份。估算金额为各基金当日份额差额乘当日单位净值再相加，单位为万元。", "",
             "| 交易日 | 前十涨平跌 | 159995 | 159801 | 159813 | 样本合计 | 估算金额 |",
             "|---|---|---:|---:|---:|---:|---:|"]
    group = [units["by_code"].get(code) for code in source.ETFS] + [units["sample_aggregate"]]
    for day, stock in zip(data["days"][1:], top["daily"], strict=True):
        b = stock["breadth"]
        changes = [_display(row["daily"][day]["delta_10k"] if row else None) for row in group]
        money = _display(estimate["daily"][day]["total_10k_cny"] if estimate else None)
        breadth = f"{b['up']} / {b['flat']} / {b['down']}" if b["matched"] == 10 else "待核"
        lines.append("| " + " | ".join([day, breadth, *changes, money]) + " |")
    total = [_display(row["five_day_delta_10k"] if row else None) for row in group]
    progress = data["details"]["dated_membership"]
    observed = set.intersection(*(set(progress[code]) for code in source.ETFS))
    report = state["industry"]
    lines += ["| 五日 | — | " + " | ".join([*total, _display(data["brief"]["estimated_10k_cny"])]) + " |", "",
              f"样本口径为{data['brief']['sample_basis']}。份额并非金额，估算值不代表实际现金流或行业净流入。",
              f"基数日和五个交易日中，三只基金均在次日 00:30 前核过基准的有 {len(observed)}/6 日。",
              "前十只股票取自同一季披露，不代表全部成分或实时仓位。", "", "## 半导体行业资金目录", "",
              f"复核了 {len(report['snapshots'])} 批已有目录。重叠 {report['overlap']} 日，"
              f"数值有差异 {len(report['revised'])} 日，另有 {len(report['review'])} 批待核。",
              f"剔除有差异的日期后，近五日缺 {len(report['missing_5'])} 日，"
              f"近二十日缺 {len(report['missing_20'])} 日。",
              "这里只查日期和修订。缺少独立授权及可用原文，金额不用于评分或预测。", "", "## 待核事项", ""]
    lines.extend("- " + gap for gap in data["gaps"])
    lines.extend(f"- {k}　{v}" for k, v in state["pending"].items())
    if state["retry_at"]:
        lines.append("- 最早复查时间为 " + state["retry_at"])
    if state["window"]:
        lines += ["", f"[查看本期核验记录]({state['window']})"]
    if state.get("fundamentals", {}).get("through") == last:
        lines += ["", "[查看同日估值、经营现金流和订单进展](fundamentals/summary.md)"]
    else:
        lines += ["", "本轮经营与估值资料待核。"]
    return "\n".join(lines) + "\n"


def run(*, start_before=None, home=HOME):
    check_storage()
    with _lock(home):
        at = now()
        ctx = source.context(at)
        count, pending, retry = collect(ctx, start_before or at + timedelta(seconds=50), home=home)
        check_storage()
        result = rolling.seal(ctx, now(), home=home)
        industry = audit(ctx, now(), root=home.parents[2])
        # 先让原有巡检与已在途的请求完成。财报解析单独留出时间，出错不改变收盘回执。
        from app.services.fund_008888_fundamentals import maintain

        try:
            if start_before and now() >= start_before:
                extra = {"status": "DEFERRED"}
                due = now() + timedelta(minutes=5)
                retry = min(retry, due) if retry else due
            else:
                extra = maintain(ctx, result, home=home / "fundamentals")
        except (Busy, *REVIEW_ERRORS):
            extra = {"status": "REVIEW"}
            due = now() + timedelta(minutes=30)
            retry = min(retry, due) if retry else due
        last = result["days"][-1]
        path = home / "state.json"
        state = dict(fund_code=source.chip.CODE, through=last, status=result["status"], scope=digest(ctx),
                     checked=len(result["refs"]), expected=22, available_at=result["available_at"],
                     pending={**result["problems"], **pending}, retry_at=retry.isoformat() if retry else None,
                     window=f"windows/{digest(ctx)}.json" if result["status"] == "CAPTURED" else None,
                     current_matches=len(result["current_matches"]), version=digest(result), industry=industry,
                     fundamentals=extra)
        if not path.is_file() or read(path) != state:
            save(path, state, replace=True, share_materials=False)
            source.check(read(path) == state, "VERSION_CHANGED")
        summary = home / "summary.md"
        body = _summary(result, state)
        if not summary.is_file() or summary.read_text(encoding="utf-8") != body:
            _write(summary, body)
        return dict(state, requests=count)


def after_close(result, started):
    """原巡检子进程最多等待 90 秒。预留一次在途请求和收尾时间，不改变首收状态。"""
    at = now()
    if result["status"] not in ("COMPLETE", "OUTSIDE_WINDOW", "REVIEW", "WAITING_RETRY"):
        return
    retry = None
    try:
        # 原收盘巡检先执行，临近其下次重试时不再发起区间请求。
        primary = datetime.fromisoformat(result["next_check_at"])
        if result["status"] == "WAITING_RETRY" and primary <= at + timedelta(seconds=90):
            return
        if at >= started + timedelta(seconds=45):
            retry = at + timedelta(minutes=5)
        else:
            state = run(start_before=started + timedelta(seconds=45))
            result["rolling"] = {k: state[k] for k in ("status", "through", "checked", "expected", "requests")}
            if state.get("fundamentals"):
                result["fundamentals"] = state["fundamentals"]
            if state["retry_at"]:
                retry = datetime.fromisoformat(state["retry_at"])
    except (Busy, *REVIEW_ERRORS):
        result["rolling"] = {"status": "REVIEW"}
        retry = at + timedelta(minutes=30)
    if retry:
        result["next_check_at"] = min(datetime.fromisoformat(result["next_check_at"]), retry).isoformat()
