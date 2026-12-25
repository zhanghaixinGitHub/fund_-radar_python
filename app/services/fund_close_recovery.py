"""原登录巡检的收盘资料环节。按交易日保留一份小结，不创建预测批次。"""

from datetime import date, datetime, time, timedelta
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from app.commands import fund_ready_sources as sources
from app.integrations import tushare_access
from app.integrations.fund_008888_public_quotes import SOURCES as PUBLIC_SOURCES
from app.services import fund_008888_quotes as exchange
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_008888_rating_review import review
from app.services.fund_evidence_index import hashed
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.simulation_recovery import _lock, _write, check_storage

CODE = exchange.CODE
ROOT = PROJECT / ".local-runs" / "fund-close-recovery" / CODE
EXPECTED = (*sources.SYMBOLS[CODE], *exchange.SYMBOLS)
PUBLIC = (*sources.SYMBOLS[CODE], exchange.TARGET)
PUBLIC_FROM = date(2026, 12, 24)
REVIEW_ERRORS = (ValueError, KeyError, TypeError, LookupError, RuntimeError, SQLAlchemyError, TimeoutError,
                 FileNotFoundError)


def bounds(day):
    return (datetime.combine(day, time(17), ZONE),
            datetime.combine(day + timedelta(days=1), time(0, 30), ZONE))


def _position():
    owner = sources.owner_id()
    return digest(owner), CODE in sources._holdings(owner, CODE)


def _api(symbol):
    if symbol in sources.SYMBOLS[CODE]:
        return "index_daily"
    return "fund_daily" if symbol == exchange.TARGET else "daily"


def _only_disabled(row):
    if (row.get("status") != "REVIEW" or not row.get("missing")
            or row["observed"] != len(EXPECTED) - len(row["missing"])):
        return False
    if row.get("trade_date", "") >= PUBLIC_FROM.isoformat():
        # 旧接口停用不能封死新渠道。仅剩新渠道尚无许可时不安排无意义重试。
        return all(symbol in PUBLIC and reason == "ACCESS_REQUIRED" for symbol, reason in row["missing"].items())
    return all(reason == "PAID_API_DISABLED" and not tushare_access.is_free(_api(symbol))
               for symbol, reason in row["missing"].items())


def _public():
    from app.services import fund_008888_free_close

    return fund_008888_free_close


def _current_receipts(day, at, stock):
    """新窗口只认三家登记来源的四份首收，旧指数和 ETF 回包均不能代替。"""
    start, cutoff = bounds(day)
    public = _public().audit(str(day), at=at)
    if (set(public) != set(PUBLIC) or stock["period"] != str(day) or stock["cutoff"] != cutoff.isoformat()
            or stock["network_requests"] or set(stock["rows"]) != set(exchange.symbols_at(start))):
        raise ValueError("CLOSE_BINDING")
    received, missing = {}, {}
    stocks = {s: row for s, row in stock["rows"].items() if s != exchange.TARGET}
    if len(stocks) != 10 or stocks.keys() & public.keys():
        raise ValueError("CLOSE_ROSTER")
    for symbol, item in {**public, **stocks}.items():
        if item["status"] != ("VERIFIED" if symbol in public else "OBSERVED"):
            missing[symbol] = ("NOT_PUBLISHED" if symbol in public and item["status"] == "MISSING"
                               and item.get("reason") == "NOT_PUBLISHED" else item["status"])
            continue
        if symbol in public:
            if item["source_code"] != PUBLIC_SOURCES[symbol][0]:
                raise ValueError("CLOSE_SOURCE")
            if _public().authorization(symbol, at=at) is not True:
                missing[symbol] = "ACCESS_REQUIRED"
                continue
        seen = datetime.fromisoformat(item["received_at"])
        if not start <= seen < cutoff or seen > at:
            missing[symbol] = "OUTSIDE_RECEIPT_WINDOW"
            continue
        received[symbol] = hashed(item["receipt"])
    if len(set(received.values())) != len(received):
        raise ValueError("CLOSE_DUPLICATE")
    return dict(receipts=received, missing=missing)


def _audit(day, at):
    """离线读回。逾期只能查当时的回执，不调用有权发起行情请求的入口。"""
    if day >= PUBLIC_FROM:
        # exchange.run 自行核实每只股票的当期授权、原始凭据和持仓版本。
        return _current_receipts(day, at, exchange.run(str(day)))

    from app.commands.fund_008888_trial import _indices

    start, cutoff = bounds(day)
    period = day.isoformat()
    idx = _indices(period, at)
    stock = exchange.run(period)
    grants = idx["grants"]
    if (idx["period"] != period or stock["period"] != period or stock["cutoff"] != cutoff.isoformat()
            or stock["network_requests"]
            or not grants.get("daily")
            or any(version and version != grants["daily"] for version in grants.values())
            or set(idx["rows"]) != set(sources.SYMBOLS[CODE]) or set(stock["rows"]) != set(exchange.symbols_at(start))):
        raise ValueError("CLOSE_BINDING")
    received, missing = {}, {}
    for symbol, item in {**idx["rows"], **stock["rows"]}.items():
        api = _api(symbol)
        disabled = not tushare_access.is_free(api)
        if not grants.get(api) and (not disabled or item["status"] == "OBSERVED"):
            raise ValueError("CLOSE_BINDING")
        if item["status"] != "OBSERVED":
            missing[symbol] = item["status"]
            if (disabled and start <= at < cutoff and (item["status"] == "MISSING" or "attempts" in item
                    or not grants.get(api) and item["status"] in {"REVIEW_REQUIRED", "NO_PERMISSION"})):
                missing[symbol] = "PAID_API_DISABLED"
            continue
        seen = datetime.fromisoformat(item["received_at"])
        if not start <= seen < cutoff or seen > at:
            missing[symbol] = "OUTSIDE_RECEIPT_WINDOW"
            continue
        received[symbol] = item["receipt"]
    if len(set(received.values())) != len(received):
        raise ValueError("CLOSE_DUPLICATE")
    return dict(receipts=received, missing=missing)


def _retry(result, instant, cutoff):
    """来源可能在第二段开始前就要求停止。各证券的上限仍由原尝试记录强制执行。"""
    times = []
    indices = result.get("indices", {})
    exchange_result = result.get("exchange", {})
    stopped = exchange_result.get("stopped")
    public = result.get("public", {})
    entries = []
    if stopped == "FREE_DAILY_LIMIT":
        times.append(min(datetime.combine(instant.date() + timedelta(days=1), time.min, ZONE), cutoff))
    else:
        entries.extend((result, indices, exchange_result, *indices.get("items", ()),
                        *exchange_result.get("rows", {}).values()))
    for row in entries:
        if row.get("retry_at"):
            due = datetime.fromisoformat(row["retry_at"]).astimezone(ZONE)
            if instant < due < cutoff:
                times.append(due)
    reasons = {row.get("reason") or row.get("status") for row in entries}
    # 官网次日零点前才重查的安排，不得拖延股票原有的短重试或午夜额度恢复。
    if not times and (stopped == "RATE_LIMITED" or reasons & {
            "WINDOW_OR_BUDGET", "REGISTRY_OR_ACCOUNT_UNAVAILABLE", "SERVICE_UNAVAILABLE", "BUSY"}):
        times.append(min(instant + timedelta(minutes=5), cutoff))
    if public.get("reason") == "WINDOW_OR_BUDGET":
        times.append(min(instant + timedelta(minutes=5), cutoff))
    if public.get("retry_at"):
        due = datetime.fromisoformat(public["retry_at"]).astimezone(ZONE)
        if instant < due < cutoff:
            times.append(due)
    return min(times, default=None)


def _day_path(root, day):
    return root / "days" / (day.isoformat() + ".json")


def _store(path, obj):
    save(path, obj, replace=True, share_materials=False)
    if read(path) != obj:
        raise ValueError("CLOSE_READBACK")


def _load(path):
    return read(path) if path.is_file() else {}


def _prior(root, day):
    row = _load(_day_path(root, day))
    if row and (row["fund_code"] != CODE or row["trade_date"] != day.isoformat()
                or row["cutoff"] != bounds(day)[1].isoformat()):
        raise ValueError("CLOSE_DAY_BINDING")
    return row


def _prefetch(day, owner, prior):
    """共用原窗口的 45 秒。股票的调用额度和其他来源的许可、重试相互独立。"""
    start, cutoff = bounds(day)
    deadline = monotonic() + 45

    def budget():
        if monotonic() >= deadline or not start <= now() < cutoff:
            raise TimeoutError

    def guard():
        budget()
        if _position() != (owner, True):
            raise ValueError("CLOSE_ACCOUNT_CHANGED")
        budget()

    result = {}
    missing = prior.get("missing") or {}
    if now().date() == day and "FREE_DAILY_LIMIT" in missing.values():
        result["exchange"] = dict(stopped="FREE_DAILY_LIMIT")
    elif not missing or missing.keys() - set(PUBLIC):
        result["exchange"] = sources.prefetch_exchange(CODE, period=str(day), budget=budget)
    if not missing or missing.keys() & set(PUBLIC):
        try:
            guard()
            result["public"] = _public().prefetch(str(day), guard=guard)
        except TimeoutError:
            result["public"] = dict(reason="WINDOW_OR_BUDGET")
    return result


def _check(day, prior, at, owner, held):
    start, cutoff = bounds(day)
    live = start <= at < cutoff
    row = dict(fund_code=CODE, trade_date=day.isoformat(), cutoff=cutoff.isoformat(),
               owner_hash=owner, expected=len(EXPECTED), status="REVIEW", observed=None, missing={},
               checked_at=at.isoformat(), receipts={}, retry_at=None)
    if prior and prior["owner_hash"] != owner:
        raise ValueError("CLOSE_ACCOUNT_CHANGED")
    anchor = prior.get("first_receipt_set") or prior.get("receipt_set")
    if anchor:
        row["first_receipt_set"] = anchor
    if not held:
        # 关机期间的持仓未知，不能用现在的空仓回写当时无需收取。
        return dict(row, status="NO_POSITION" if live or prior.get("status") == "NO_POSITION" else "UNKNOWN_POSITION")
    result = {}
    # 进入真实采集前再次由现有入口核窗口、份额、许可和每个原件的尝试记录。
    if live and not anchor and (not _only_disabled(prior) or day >= PUBLIC_FROM and any(
            _public().authorization(s, at=at) for s in prior["missing"])):
        result = (_prefetch(day, owner, prior) if day >= PUBLIC_FROM else
                  sources.prefetch_trial_close(CODE, period=day.isoformat()))
    checked = now()
    try:
        evidence = _audit(day, checked)
    except REVIEW_ERRORS:
        return dict(row, reason="EVIDENCE_REVIEW", checked_at=checked.isoformat())
    if _position() != (owner, held):
        raise ValueError("CLOSE_ACCOUNT_CHANGED")
    row.update(**evidence, checked_at=checked.isoformat(), observed=len(evidence["receipts"]))
    if result.get("exchange", {}).get("stopped") == "FREE_DAILY_LIMIT":
        for symbol, reason in row["missing"].items():
            if reason == "MISSING" and _api(symbol) == "daily":
                row["missing"][symbol] = "FREE_DAILY_LIMIT"
    if row["observed"] == len(EXPECTED) and not row["missing"]:
        version = digest(row["receipts"])
        if anchor and version != anchor:
            return dict(row, reason="RECEIPTS_CHANGED")
        return dict(row, status="COMPLETE", receipt_set=version, first_receipt_set=version)
    if anchor:
        # 先前已经收齐。后续丢失、过期或冲突都属于复核异常，不计作当时漏采。
        return dict(row, reason="PREVIOUS_RECEIPT_REVIEW")
    if checked >= cutoff:
        for symbol, reason in prior.get("missing", {}).items():
            if reason == "PAID_API_DISABLED" and row["missing"].get(symbol) == "MISSING":
                row["missing"][symbol] = reason
        return dict(row, status="MISSED")
    if _only_disabled(row):
        return dict(row, reason="ACCESS_REQUIRED" if day >= PUBLIC_FROM else "PAID_API_DISABLED")
    retry = _retry(result, checked, cutoff)
    if retry and retry < cutoff:
        row.update(status="WAITING_RETRY", retry_at=retry.isoformat())
    elif not row.get("reason"):
        row["reason"] = result.get("reason", "RECEIPT_REVIEW")
    return row


def _next(at, day, row):
    start, cutoff = bounds(day)
    if at < start:
        return start
    if at >= cutoff:
        return bounds(at.date())[0]
    if row.get("retry_at"):
        return datetime.fromisoformat(row["retry_at"])
    if _only_disabled(row) and day < PUBLIC_FROM:
        return cutoff
    # 仅缺个人来源登记时在原有两个巡检时刻读本地权限，未获准时不向网站发包。
    if row["status"] in {"NO_POSITION", "REVIEW"} and not _only_disabled(row):
        return min(at + timedelta(minutes=30), cutoff)
    for mark in (cutoff - timedelta(minutes=45), cutoff - timedelta(minutes=10), cutoff):
        if mark > at:
            return mark
    return cutoff


def _upcoming(at):
    return min(point for d in (at.date() - timedelta(days=1), at.date(), at.date() + timedelta(days=1))
               for point in bounds(d) if point > at)


def _summary(root, state, day, last_session):
    """只维护一份便于人读的本机摘要。证据在带摘要校验的逐日文件中。"""
    def local_timestamp(value):
        return datetime.fromisoformat(value).astimezone(ZONE).strftime("%Y-%m-%d %H:%M:%S")

    labels = {"COMPLETE": "已收齐并读回", "NO_POSITION": "无正份额，跳过",
              "MISSED": "过截点仍未收齐", "UNKNOWN_POSITION": "原时点持仓待核",
              "REVIEW": "需要复核", "WAITING_RETRY": "等待允许补取的时间"}
    lines = ["# 008888 收盘巡检", "",
             "[正式研究预检回执](preflight/)按北京时间计划日保存。收盘首收不能替代凌晨的当批查变。", ""]
    if day:
        line = f"{day['trade_date']}　{labels[day['status']]}"
        if day["observed"] is not None:
            line += f"　{day['observed']} / {day['expected']} 份"
        lines += [f"**{line}**", "", f"[交易日回执](days/{day['trade_date']}.json)", ""]
        if day["missing"]:
            reasons = {"NOT_PUBLISHED": "官网尚未更新当日行情", "CONFLICT": "首收证据不一致，待核",
                       "MISSING": "缺少首收原件"}
            lines += ["待核清单", "", *[f"- {s}　{reasons.get(v, v)}" for s, v in sorted(day["missing"].items())], ""]
        if day["retry_at"]:
            lines += ["最早允许补取时间为北京时间 " + local_timestamp(day["retry_at"]) + "。", ""]
    else:
        lines += ["当前没有开放的收盘取件窗口。", ""]
    history = ("本次巡检自 " + state["first_day"] + " 起生效，尚无已到截点的日期。"
               if state["through"] < state["first_day"] else
               "历史漏采检查范围为 " + state["first_day"] + " 至 " + state["through"] + "。")
    lines += [history + "交易日历已核至 " + str(last_session) + "。", "",
              "下次计划检查时间为北京时间 " + local_timestamp(state["next_check_at"]) + "。", ""]
    if state["last_gap"]:
        gap = state["last_gap"]
        lines += [f"最近一次历史异常为 [{gap['day']}](days/{gap['day']}.json)，{labels[gap['status']]}。", ""]
    if state.get("rating", {}).get("status") == "REVIEW":
        lines += ["本轮评分资料复核异常，旧清单不作为本轮结论。", ""]
    elif (root / "rating-review.json").is_file():
        report = read(root / "rating-review.json")
        if report["owner_hash"] != state.get("owner_hash"):
            raise ValueError("RATING_SUMMARY_BINDING")
        lines += ["## 评分资料", "", f"复核于北京时间 {local_timestamp(report['checked_at'])}。"
                  f"对应 {report['month']} 月评，"
                  f"还有 {len(report['pending'])} 类待核。未改动已发布评分。", "",
                  "[查看逐项证据摘要](rating-review.json)", ""]
        if formula := report.get("formula_review"):
            lines += [f"按五项公式去重后，优先核 {len(formula['primary'])} 项，另有 "
                      f"{len(formula['alternative'])} 项可用于另一种取证方式，"
                      f"{len(formula['separate'])} 项单列核对。原资料未自动销项。", ""]
            if tracking := report.get("tracking_review"):
                pair = tracking["comparison"]
                lines += [f"近一年已配对 {pair['pairs']} 个逐日变动。复权净值与价格指数的日均绝对差为 "
                          f"{pair['daily_absolute_diff_pct']} 个百分点。价格指数不含现金项，不能代替合同组合基准。"
                          f"官网组合在这个窗口缺 {tracking['unseen']} 日原值，获准采用 {tracking['eligible']} 日。", ""]
        if ranking := report.get("adjusted_return"):
            lines += [f"按三只同指数联接 C 类复权净值复算，近一年排名 {ranking['ranks'][0]}，"
                      f"近三年年化排名 {ranking['ranks'][1]}，收益分项 {ranking['score']} 分。"
                      "分红实施情况另核，未发布新总分。", ""]
        if any("maintenance" in row for row in report["rows"].values()):
            lines += ["下表天数表示计算窗口的覆盖范围。分红按事件核，费率按生效版本核，持仓按同季报告核。"
                      "缺少使用许可的资料只在授权或来源变化后重新核对。", ""]
        lines += ["| 资料 | 核验结果 | 依据与限制 |", "|---|---|---|"]
        for item in report["rows"].values():
            if item["status"] == "OUT_OF_SCOPE":
                continue
            accepted = item["status"] == "ACCEPTED"
            note = item.get("reason") or ""
            if "approved_days" in item:
                note = (f"可采用 {item['approved_days']} 日，已查待核 {item['observed_unapproved_days']} 日，"
                        f"未取得 {item['unseen_days']} 日。")
                if not accepted and "分红" in item["label"]:
                    note = (f"已见旁证覆盖 {item['observed_unapproved_days']} 日。"
                            "仍需核分配公告、实际实施或期间未分配证明及用途许可。空表不能证明无分红。")
                elif not accepted and item["label"] == "税后活期利率":
                    note = (f"尚有 {item['unseen_days']} 个估值日缺计提结果。"
                            "待核生效利率、税后口径、假期规则和许可后按日计算。")
                elif item.get("needs") and item["label"] == "官网组合基准":
                    note += "须核正式用途许可及缺日原件。"
            if item.get("prices"):
                count = sum(value == "PRICE_VERIFIED" for value in item["prices"].values())
                note += f"已核 {count} 组指数价格，合同组合还需核现金部分。"
                unresolved = [symbol for symbol, value in item["prices"].items() if value != "PRICE_VERIFIED"]
                if unresolved:
                    note += "待核指数为 " + "、".join(unresolved) + "。"
            if not accepted and (local := item.get("local_verification")):
                note = " ".join(filter(None, (local.get("basis"), local.get("remaining")))) or note
                note = note.replace("|", "｜").replace("\n", " ")
            outcome = "已核" if accepted else "待核"
            lines.append(f"| {item['label']} | {outcome} | {note} |")
        if report.get("free_sources", {}).get("as_of") == "2026-11-30":
            lines += ["", "[11 月免费查询入口与授权核对说明]"
                      "(../../daily-recovery/reports/2026-12-18/008888-free-sources.md)。"
                      "该清单是 12 月 18 日的查询记录，最新进度以本表为准。"]
    if (root / "rolling-v1/summary.md").is_file():
        lines += ["", "## 五日资料", "", "[查看最近五日行情和三只基金份额](rolling-v1/summary.md)。"
                  "这份区间资料按实际收到时间独立核对，不补签任何一天的首收。", ""]
    path = root / "summary.md"
    body = "\n".join(lines) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != body:
        _write(path, body)


def cycle(root=ROOT):
    check_storage()
    with _lock(root):
        at = now().astimezone(ZONE)
        days, version = calendar()
        if not days or at.date() < days[0] or at >= bounds(days[-1] + timedelta(days=1))[0]:
            raise ValueError("CLOSE_CALENDAR_UNVERIFIED")
        path = root / "state.json"
        old = _load(path)
        if old and (old["fund_code"] != CODE or datetime.fromisoformat(old["checked_at"]) > at):
            raise ValueError("CLOSE_CLOCK_OR_SCOPE")
        current = at.date() - timedelta(days=at.time() < time(0, 30))
        # 首次安装只从授权后开放的窗口开始。跨日重启从上一次已核截点续查，不漏周五。
        first = date.fromisoformat(old["first_day"]) if old else current
        through = date.fromisoformat(old["through"]) if old else first - timedelta(days=1)
        if first < days[0] or through < first - timedelta(days=1) or through >= current:
            raise ValueError("CLOSE_CURSOR")
        live = current in days and bounds(current)[0] <= at < bounds(current)[1]
        overdue = [d for d in days if through < d < current]
        # 优先保证今天的窗口。长时间离线时分批检查历史，避免巡检超过时限。
        pending = ([current] if live else []) + overdue[:3]
        state = dict(fund_code=CODE, first_day=first.isoformat(), calendar=version,
                     through=through.isoformat(), last_gap=old.get("last_gap"), checked_at=at.isoformat())
        next_at = _upcoming(at)
        notices, active, checked = [], {}, []
        if pending:
            owner, held = _position()
            if old.get("owner_hash", owner) != owner:
                raise ValueError("CLOSE_ACCOUNT_CHANGED")
            state["owner_hash"] = owner
        elif old.get("owner_hash"):
            state["owner_hash"] = old["owner_hash"]
        for day in pending:
            prior = _prior(root, day)
            if prior and prior["owner_hash"] != owner:
                raise ValueError("CLOSE_ACCOUNT_CHANGED")
            waiting = prior.get("retry_at")
            if day == current and held and waiting and at < datetime.fromisoformat(waiting):
                row = prior
                if day >= PUBLIC_FROM and "CONFLICT" in prior["missing"].values():
                    # 旧版把尚未创建的首收指针误报成原件冲突。仅在原重试窗口重读本地凭据。
                    evidence = _audit(day, at)
                    if (evidence["receipts"] == prior["receipts"]
                            and evidence["missing"].keys() == prior["missing"].keys()):
                        missing = {s: ("NOT_PUBLISHED" if s in PUBLIC and v == "CONFLICT"
                                       and evidence["missing"][s] == "NOT_PUBLISHED" else v)
                                   for s, v in prior["missing"].items()}
                        row = dict(prior, missing=missing)
            else:
                row = _check(day, prior, at, owner, held)
            if {k: v for k, v in row.items() if k != "checked_at"} != {
                    k: v for k, v in prior.items() if k != "checked_at"}:
                check_storage()
                _store(_day_path(root, day), row)
            if day == current:
                active = row
                next_at = _next(at, day, row)
            else:
                checked.append(day.isoformat())
                state["through"] = day.isoformat()
            if row["status"] in {"MISSED", "UNKNOWN_POSITION", "REVIEW"}:
                gap = dict(day=day.isoformat(), status=row["status"], observed=row["observed"])
                if day != current:
                    state["last_gap"] = gap
                if row["status"] != prior.get("status") or row["missing"] != prior.get("missing"):
                    notices.append(gap)
        if len(overdue) > len(checked):
            next_at = min(next_at, at + timedelta(minutes=5))
        else:
            state["through"] = (current - timedelta(days=1)).isoformat()
        if active:
            state["active"] = {k: active[k] for k in ("trade_date", "status", "observed", "retry_at")}
        # 可采股票收齐后独立复核评分材料，收费缺口仍保留，不能据此登记收盘齐备。
        if (active and (active["status"] == "COMPLETE" or _only_disabled(active))
                and now() < bounds(current)[1] - timedelta(minutes=3)):
            try:
                evidence = review(root, owner, current.isoformat(), now())
                state["rating"] = dict(status="CHECKED", pending=len(evidence["pending"]),
                                       version=evidence["inputs_hash"])
            except REVIEW_ERRORS:
                state["rating"] = dict(status="REVIEW")
                if old.get("rating") != state["rating"]:
                    notices.append(dict(day=current.isoformat(), status="RATING_REVIEW", observed=None))
                next_at = min(next_at, at + timedelta(minutes=30))
        status = active.get("status", "OUTSIDE_WINDOW")
        if notices:
            gap = notices[0]
            label = "收盘资料已过截点，仍有缺项" if gap["status"] == "MISSED" else "收盘资料需要复核"
            if gap["status"] == "RATING_REVIEW":
                label = "评分资料复核异常"
            message = f"008888 {gap['day']} {label}，本轮发现 {len(notices)} 个异常日期。"
        else:
            count = active.get("observed")
            message = (f"008888 收盘资料已核 {count}/{len(EXPECTED)} 份。" if count is not None
                       else "008888 本次无需取件。")
        state["next_check_at"] = next_at.isoformat()
        if {k: v for k, v in state.items() if k != "checked_at"} != {
                k: v for k, v in old.items() if k != "checked_at"}:
            check_storage()
            _store(path, state)
        _summary(root, state, active, days[-1])
        return dict(status=status, message=message, notify=bool(notices), next_check_at=next_at.isoformat(),
                    observed=active.get("observed"), audited=checked, last_gap=state["last_gap"])
