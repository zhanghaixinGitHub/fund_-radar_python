"""沿用登录巡检。仅维护 008888 的目录与共用原件，后台摘要不能替代原批次签收。"""

import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from app.services import simulation_recovery as recovery
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.material_file_access import physical_path

HOME = PROJECT / ".local-runs/fund-close-recovery/008888/documents"
CODE = "008888"
SLOTS = (time(7), time(17, 5), time(19), time(22), time(23, 45))


def _read(path):
    if path.resolve() != path or physical_path(path).stat().st_size > 16 * 1024 * 1024:
        raise ValueError("DOCUMENT_PATH")
    return read(path)


def _put(path, value, *, immutable=False):
    if path.resolve() != path:
        raise ValueError("DOCUMENT_PATH")
    if not (immutable and physical_path(path).is_file()):
        save(path, value, replace=not immutable, share_materials=False)
    if _read(path) != value:
        raise ValueError("DOCUMENT_READBACK")


def daily_view(directory, cutoff, *, expand=False):
    """只能读取本账户在原计划时刻前封存的摘要。空缺时不回退别日或读取旧任务。"""
    from app.services.fund_daily_scope import single_run_name
    from app.services.fund_f03_preparation import scope_of

    if cutoff.tzinfo is None:
        return {}
    cutoff = cutoff.astimezone(ZONE)
    root = PROJECT / ".local-runs" / single_run_name(cutoff, CODE)
    if Path(directory).resolve() != root or cutoff.time() != time(0, 30):
        return {}
    state = _read(root / "run.json")
    if state.get("sandbox_008888") or state.get("scope") != [CODE]:
        return {}
    scope = scope_of(state)
    if scope.fund_code != CODE or datetime.fromisoformat(scope.cutoff) != cutoff:
        return {}
    path = HOME / scope.owner_hash / "daily" / (str(cutoff.date()) + ".json")
    if not path.is_file():
        return {}
    data = _read(path)
    if (data["owner_hash"] != scope.owner_hash or data["fund_code"] != CODE
            or datetime.fromisoformat(data["cutoff"]) != cutoff
            or not cutoff - timedelta(days=1) <= datetime.fromisoformat(data["as_of"]) < cutoff):
        raise ValueError("DOCUMENT_CUTOFF")
    result = {k: data[k] for k in ("as_of", "new", "revised", "verified", "pending", "gaps", "impacts")}
    result.update(version=digest(data), query="documents", evidence_eligible=False)
    if expand:
        result.update({k: data[k] for k in ("items", "portfolio", "sources")})
    return result


def _permits(owner, at=None):
    from app.services.fund_008888_document_content import bind_permissions
    from app.services.fund_ready_account import _session

    with _session() as session:
        return bind_permissions(session, owner, cutoff=at)


def _owner():
    from app.services.fund_close_recovery import _position

    owner, held = _position()
    return owner if held else None


def active_book(at):
    """按当时生效版本复查。历史任务不会提前使用本日取回的持仓。"""
    if at.tzinfo is None:
        raise ValueError("DOCUMENT_CLOCK")
    if not (HOME / "books").is_dir():
        return None
    owner = _owner()
    if not owner:
        return None
    book, pair = _pair_at(HOME, owner, at)
    if not book:
        return None
    from app.services.fund_008888_document_content import verify_saved

    permits = _permits(owner, at)
    if not all(verify_saved(entry["row"], entry["result"], authorize=permits, cutoff=at)
               for entry in pair.values()):
        raise ValueError("DOCUMENT_BOOK_REVIEW")
    return book


def _pair_at(home, owner, at):
    from app.services.fund_008888_document_ledger import combine

    path = home / "books" / (owner + ".json")
    if not path.is_file():
        return None, None
    timeline = _read(path)
    active = [r for r in timeline if datetime.fromisoformat(r["effective_at"]) <= at]
    if not active:
        return None, None
    selected = max(active, key=lambda r: r["effective_at"])
    packet = _read(home / owner / "pairs" / (selected["version"] + ".json"))
    if (digest(packet) != selected["version"] or packet["owner_hash"] != owner
            or datetime.fromisoformat(packet["checked_at"]) > datetime.fromisoformat(selected["effective_at"])):
        raise ValueError("DOCUMENT_BOOK_VERSION")
    book = combine(packet["pair"])
    if digest(book) != selected["book"]:
        raise ValueError("DOCUMENT_BOOK_CONFLICT")
    return book, packet["pair"]


def as_portfolio(book, cutoff):
    """和原有研究名单使用同样的字段。这里只接受经 active_book 核准的双报告。"""
    reports = {code: dict(id=ref["version"], endDate=book["as_of"], publishedDate=ref["published_on"],
                          sourceUrl=ref["url"]) for code, ref in book["reports"].items()}
    watch = []
    for item in book["top10"]:
        symbol, exchange = item["code"].split(".")
        watch.append(dict(security=item["code"], symbol=symbol, name=item["name"],
                          quote_id={"SH": "1.", "SZ": "0."}[exchange] + symbol,
                          **{key: item[key] for key in ("direct_pct", "etf_pct", "combined_pct")}))
    # 完整报告按原金额计算的权重可能有十几位小数。保留十进制原值供逐项复算。
    return dict(reports=reports, target_fund_pct=book["target_fund_pct"], watch=watch,
                coverage_pct=book["covered_pct"], outside_coverage_pct=book["uncovered_pct"],
                weight_missing=[], age_days=(cutoff.date() - date.fromisoformat(book["as_of"])).days,
                basis="DISCLOSED_ONLY")


def _publish_pair(home, owner, pair, book, at):
    # 不在单日首收窗口中间换证券。更正和下一季按各自验证时刻留档，不改历史版本。
    next_close = at.replace(hour=17, minute=0, second=0, microsecond=0)
    if at >= next_close:
        next_close += timedelta(days=1)
    path = home / "books" / (owner + ".json")
    records = _read(path) if path.exists() else []
    if records and records[-1]["book"] == digest(book) and records[-1].get("pair") == digest(pair):
        return
    packet = dict(owner_hash=owner, checked_at=at.isoformat(), pair=pair)
    _put(home / owner / "pairs" / (digest(packet) + ".json"), packet, immutable=True)
    records = [r for r in records if r["effective_at"] != next_close.isoformat()]
    records.append(dict(effective_at=next_close.isoformat(), version=digest(packet),
                        book=digest(book), pair=digest(pair)))
    _put(path, records)


def _cancel_pending(home, owner, at):
    """生效前收到无法核实的更正，取消待生效版本。保留旧收件和所有已生效历史。"""
    path = home / "books" / (owner + ".json")
    if path.is_file():
        records = _read(path)
        known = [r for r in records if datetime.fromisoformat(r["effective_at"]) <= at]
        if records != known:
            _put(path, known)


def _alerts(state, stocks):
    from app.services.fund_008888_document_catalog import accounting_notice

    for item in state["entries"].values():
        row = item["row"]
        if row["entity"] not in stocks or row["kind"] not in ("COMPANY_REPORT", "ORDER"):
            continue
        report = row["kind"] == "COMPANY_REPORT"
        # 老目录可能把“采用会计准则编制财务报告”记成报表。保留其版本和待核原件，
        # 不把会计准则公告的目录版本变化算成一份定期报告的更正。
        if (report and not row["revision"] and not row["period"]
                and accounting_notice(row["source"], row["title"])):
            continue
        if not (row["revision"] or item.get("previous") or
                (report and (row["period"] or "") > state["base"]["as_of"])):
            continue
        yield dict(code=row["entity"], category="REPORT_REVISION" if report else "ORDER_REVISION",
                   id=row["doc_id"], date=row.get("published_on"), sha256=digest(row))


def alerts_for(ctx, at):
    """新版只能让旧计算暂停，不能仅凭目录把新版作为已核报表。"""
    owner = ctx["owner_hash"]
    if len(owner) != 64 or any(c not in "0123456789abcdef" for c in owner):
        return []
    at = at.astimezone(ZONE)
    cutoff = _timing(at - timedelta(microseconds=1))[1]
    path = HOME / owner / "daily" / (str(cutoff.date()) + ".json")
    if not path.is_file():
        return []
    data = _read(path)
    if (data["owner_hash"] != owner or data["fund_code"] != CODE or data["cutoff"] != cutoff.isoformat()
            or not cutoff - timedelta(days=1) <= datetime.fromisoformat(data["as_of"]) <= at):
        raise ValueError("DOCUMENT_ALERT_TIME")
    return [r for r in data.get("alerts", []) if r["code"] in ctx["weights"]]


def _timing(at):
    slot = max((t for t in SLOTS if t <= at.time()), default=None)
    start = datetime.combine(at.date() if slot else at.date() - timedelta(days=1), slot or SLOTS[-1], ZONE)
    cutoff = datetime.combine(at.date(), time(0, 30), ZONE)
    if at >= cutoff:
        cutoff += timedelta(days=1)
    return start, cutoff


def _impact(item, derived):
    row = item["row"]
    if item["status"] != "VERIFIED":
        return "待核原件或权限"
    if row["kind"] == "ORDER":
        stages = derived.get("orders", {}).get(item["result"]["receipt"]["sha256"], {})
        labels = dict(order="收到订单", delivery="交付", acceptance="验收", revenue="确认收入", collection="回款")
        found = [label for key, label in labels.items() if key in stages]
        return "已核环节 " + "、".join(found) if found else "订单环节待核"
    if row["kind"] == "COMPANY_REPORT":
        data = derived.get("financials") or {}
        if not data:
            return "报表版本待核"
        quarter = data.get("quarter")
        cash = quarter["flows"]["operatingCashflow"]["current_cny"] if quarter else None
        return (f"{data['period']} 单季经营现金流 " + (str(cash) + " 元" if cash is not None else "待核")
                + "，近十二个月净利润 " + (str(data["trailing_profit_cny"]) + " 元"
                                       if data.get("trailing_profit_cny") is not None else "待核"))
    return "核对两层披露" if row["kind"] == "FUND_REPORT" else "待判断影响"


def _summary(state, at, cutoff, changes):
    from app.services.fund_008888_document_ledger import PRIORITY

    today = state.setdefault("today", {})
    if today.get("cutoff") != cutoff.isoformat():
        today.clear()
        today.update(cutoff=cutoff.isoformat(), events={}, previous=state.get("previous_book"))
    for key, action in changes.items():
        if key not in today["events"] or action == "revised":
            today["events"][key] = action
    events = today["events"]
    entries = state["entries"]
    book = state["book"]
    selected = [k for k in entries if entries[k]["group"] in state["sources"]]
    def rank(k):
        item = entries[k]
        return (events.get(k) in ("baseline", None), k not in events,
                not item["row"]["revision"], PRIORITY.index(item["row"]["kind"]),
                item["status"] == "VERIFIED", -datetime.fromisoformat(item["observed_at"]).timestamp(), k)
    items = []
    for key in sorted(selected, key=rank)[:6]:
        r = entries[key]
        row = r["row"]
        items.append(dict(entity=row["entity"], kind=row["kind"], status=r["status"], reason=r["reason"],
                          change=events.get(key, "prior"), doc_id=row["doc_id"],
                          impact=_impact(r, state["derived"].get(row["entity"], {})),
                          published_on=row.get("published_on"), title=" ".join(row["title"].split())[:36]))
    stocks = [r["code"] for r in book["top10"]]
    sources = {k: v.get("status", "UNCHECKED") if v.get("slot") == state["slot"] else "UNCHECKED"
               for k, v in state["sources"].items()}
    return dict(fund_code=CODE, owner_hash=state["owner_hash"], as_of=at.isoformat(), cutoff=cutoff.isoformat(),
                new=sum(v == "new" for v in events.values()), revised=sum(v == "revised" for v in events.values()),
                verified=sum(entries[k]["status"] == "VERIFIED" for k in selected),
                pending=sum(entries[k]["status"] != "VERIFIED" for k in selected),
                gaps=sum(s != "OK" for s in sources.values()) + int(state["book_status"] != "CURRENT"),
                sources=sources, items=items, alerts=list(_alerts(state, stocks)),
                evidence_eligible=False, state_hash=digest(state),
                impacts=sorted({entries[k]["row"]["kind"] for k in events if events[k] != "baseline"}),
                portfolio=dict(period=book["as_of"], count=len(stocks), status=state["book_status"],
                               changed=bool(today["previous"] and today["previous"] != digest(book))))


def _ready(group, slot, at):
    if group.get("slot") != slot:
        return True
    return bool(group.get("retry_at") and datetime.fromisoformat(group["retry_at"]) <= at)


def _scan(state, slots, at, deadline, guard, changes, discover, clock):
    from app.services import fund_008888_document_ledger as ledger

    slot, symbols = slots
    positions = state["sources"]
    groups = [g for g, p in positions.items() if _ready(p, slot, at)]
    if not groups:
        return
    anchors = {g: positions[g].get("anchors", []) for g in groups}
    for page in discover(symbols, deadline=deadline, guard=guard, only=groups, anchors=anchors):
        name = page["group"]
        if name not in groups:
            raise ValueError("DOCUMENT_SCOPE")
        checked = clock()
        position = positions[name]
        if page.get("reason") == "TIME_BUDGET" and page["page"] > 1:
            # 每次由同一个旧定位开始读，不能让慢站点独占每一轮预算。
            page = dict(page, more=False, status="PARTIAL")
        elif page.get("reason") == "TIME_BUDGET":
            break
        ledger.observe(state, page, checked, changes)
        if page["more"]:
            continue
        count = (position.get("attempts", 0) if position.get("slot") == slot else 0) + 1
        position.update(slot=slot, attempts=count, retry_at=None)
        if count < 2 and (page["status"] == "ERROR" or (
                page["status"] == "PARTIAL" and page.get("coverage") != "INITIAL_SAMPLE")):
            position["retry_at"] = (checked + timedelta(minutes=30)).isoformat()


def _baseline(at):
    from app.services.fund_008888_exposure import _disclosed

    return _disclosed(at)[0]


def after_recovery():
    """原登录守护进程专用。手动执行账户检查、人工停机都不触发资料维护。"""
    logon = os.environ.get("FUND_RECOVERY_LOGON", "")
    if not logon.isdecimal() or int(logon) <= 0:
        return None
    manual = PROJECT / ".local-runs/workspace-runtime/recovery-manual-stop.txt"

    def running():
        return not manual.is_file() or abs(int(manual.read_text(encoding="utf-8-sig").strip()) - int(logon)) > 10

    if running():
        return run(enabled=running)


def run(*, home=HOME, clock=now, owner_check=_owner, baseline=_baseline, discover=None, process=None,
        verify=None, permissions=_permits, storage=recovery.check_storage, seconds=24, enabled=lambda: True):
    """登录巡检独立、限时增量执行。测试可替换来源与时钟，不能从命令行注入账户和日期。"""
    from time import monotonic

    from app.services import fund_008888_document_catalog as catalog
    from app.services import fund_008888_document_content as content
    from app.services import fund_008888_document_ledger as ledger

    start = clock().astimezone(ZONE)
    if time(0, 20) <= start.time() < time(2, 35) or time(16, 58) <= start.time() < time(17, 5):
        return {"status": "RESERVED"}
    owner = owner_check()
    if not owner:
        return {"status": "NO_POSITION"}
    if not isinstance(owner, str) or len(owner) != 64 or any(c not in "0123456789abcdef" for c in owner):
        raise ValueError("DOCUMENT_OWNER")
    root = home / owner
    if root.resolve() != root:
        raise ValueError("DOCUMENT_ROOT")
    slot, cutoff = _timing(start)
    slot_key = slot.isoformat()
    path = root / "ledger.json"
    checkpoint = root / "wake.json"
    if checkpoint.is_file() and path.is_file():
        last = _read(checkpoint)
        if (last["owner_hash"] == owner and last["slot"] == slot_key
                and datetime.fromisoformat(last["updated"]) <= start < datetime.fromisoformat(last["next_at"])):
            return dict(status="NOT_DUE", next_at=last["next_at"])
    storage()
    deadline = monotonic() + seconds
    checked = monotonic()

    def guard(force=False):
        nonlocal checked
        if not enabled():
            raise recovery.ScopeChanged
        if clock() >= cutoff or (not force and monotonic() >= deadline):
            raise TimeoutError("DOCUMENT_DEADLINE")
        if force or monotonic() - checked >= 3:
            if owner_check() != owner:
                raise recovery.ScopeChanged
            checked = monotonic()

    with recovery._lock(root):
        state = _read(path) if path.is_file() else dict(owner_hash=owner, entries={}, sources={}, derived={})
        if state["owner_hash"] != owner or (state.get("updated") and datetime.fromisoformat(state["updated"]) > start):
            raise ValueError("DOCUMENT_OWNER_OR_CLOCK")
        base = state.get("base") if state.get("book", {}).get("both_layers_complete") is not None else baseline(start)
        if state.get("base", base) != base:
            raise ValueError("DOCUMENT_BASE_CHANGED")
        state["base"] = base
        previous = state.setdefault("book", base)
        state["previous_book"] = digest(previous)
        symbols = [r["code"] for r in previous["top10"]]
        if len(symbols) != 10:
            raise ValueError("DOCUMENT_HOLDING_SCOPE")
        state["sources"] = {k: state["sources"].get(k, {}) for k in catalog.groups(symbols)}
        permits = permissions(owner)
        license_id = content.license_version(permits)
        changes = {}
        scan_end = deadline - min(6, seconds / 3)
        guard(force=True)
        _scan(state, (slot_key, symbols), start, scan_end, guard, changes, discover or catalog.discover, clock)
        issued = ledger.process_due(state, changes, clock=clock, guard=guard, deadline=deadline - 2, permits=permits,
                                    license_id=license_id, process=process or content.process)
        def recheck(entry):
            return (verify or content.verify_saved)(entry["row"], entry["result"], authorize=permits,
                                                    guard=guard, deadline=deadline)
        pair = {}
        def verify_pair(entry):
            pair[entry["row"]["entity"]] = entry
            return recheck(entry)
        book, status = ledger.portfolio(state, base, verify_pair)
        if status != "CURRENT" and previous != base:
            # 未到生效时刻就发现更正时，连目录跟踪名单一起退回最后已生效的披露。
            # 旧版本仅决定继续查哪些主体，不能解除更正待核。
            book = _pair_at(home, owner, start)[0] or base
        state.update(book=book, book_status=status)
        if book != previous:
            state["sources"] = {k: state["sources"].get(k, {}) for k in catalog.groups(
                [r["code"] for r in book["top10"]])}
        ledger.recalculate(state, changes, recheck)
        storage()
        guard(force=True)
        at = clock().astimezone(ZONE)
        if at >= cutoff or at < start:
            raise ValueError("DOCUMENT_CLOCK")
        upcoming = [t for t in SLOTS if t > at.time()]
        wake = datetime.combine(at.date() if upcoming else at.date() + timedelta(days=1),
                                upcoming[0] if upcoming else SLOTS[0], ZONE)
        for item in [*state["sources"].values(), *state["entries"].values()]:
            if item.get("retry_at") and datetime.fromisoformat(item["retry_at"]) > at:
                wake = min(wake, datetime.fromisoformat(item["retry_at"]))
        if (any(not g.get("slot") or g["slot"] != slot_key for g in state["sources"].values())
                or any(ledger._due(e, at, license_id) and e["group"] in state["sources"]
                       for e in state["entries"].values())):
            wake = min(wake, at + timedelta(minutes=5))
        state.update(slot=slot_key, updated=at.isoformat(), next_at=wake.isoformat())
        if changes:
            packet = dict(checked_at=at.isoformat(), owner_hash=owner, changes=changes,
                          entries={k: state["entries"][k] for k in changes})
            _put(root / "changes" / (digest(packet) + ".json"), packet, immutable=True)
        summary = _summary(state, at, cutoff, changes)
        _put(path, state)
        if status == "CURRENT" and book != base:
            _publish_pair(home, owner, pair, book, at)
        elif status != "CURRENT":
            _cancel_pending(home, owner, at)
        _put(root / "daily" / (str(cutoff.date()) + ".json"), summary)
        _put(checkpoint, {k: state[k] for k in ("slot", "owner_hash", "updated", "next_at")})
        return dict(status="CHECKED", changed=len(changes), processed=issued, gaps=summary["gaps"],
                    pending=summary["pending"], next_at=state["next_at"])
