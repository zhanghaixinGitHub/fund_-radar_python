"""从本轮目录和 F02 回执组装专项输入。清单、旧摘要和人工填的来源字段均不构成凭据。"""

from datetime import date, datetime
from pathlib import Path

from app.repositories import fund_evidence_index as repo
from app.services.direction_1d_protocol import ZONE, calendar, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_supplements import task_key
from app.services.fund_evidence_index import inspect_use, stamp
from app.services.fund_evidence_workflow import FreezePlan
from app.services.fund_exposure_common import read
from app.services.fund_f03_impact import OUTPUTS, PENDING, VERIFIED, VERSION, require
from app.services.fund_f03_preparation import FactLayout, ResearchPlan


def _keyed(rows, code):
    by_key = {}
    for row in rows:
        key = task_key(row)
        require(key[0] == code and key not in by_key, "READY_LEDGER_KEY")
        by_key[key] = row
    return by_key


def current_rows(directory, scope, window):
    """先看当批任务，再左连接本轮逐条回执，缺行保留。"""
    path = Path(directory)
    code = scope.fund_code
    catalog, proof = path / "supplement-catalog.json", path / "supplement-funds" / (code + ".json")
    if not catalog.is_file() or not proof.is_file():
        return []
    todo, checked = read(catalog), read(proof)
    day = datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date().isoformat()
    require(all(r["job_id"] == scope.batch_id and r["window"] == window for r in (todo, checked))
            and checked["fund_code"] == code and checked["day"] == day, "READY_LEDGER_SCOPE")
    tasks, rows = _keyed(todo["tasks"], code), _keyed(checked["items"], code)
    require(rows.keys() <= tasks.keys(), "READY_LEDGER_UNKNOWN")
    pairs = []
    for key, task in sorted(tasks.items(), key=lambda item: (item[0][1], item[0][2] or "")):
        if task.get("information_cutoff"):
            require(stamp(task["information_cutoff"]) == scope.keys()["cutoff"], "READY_LEDGER_TIME")
        pairs.append((task, rows.get(key, dict(status="NOT_ATTEMPTED"))))
    return pairs


def impact_item(task, row, proof=None):
    """派生输出自身不反向成为预测前提。账户条件和评分另在业务入口按版本核验。"""
    field = task["field"]
    phase, level, effect = "OCCURRED", "B", "LOWER"
    targets = set(task.get("affects") or ()) & set(PERIODS)
    if field.startswith("outcome_"):
        phase, targets, level, effect = "DUE", {"outcome"}, "A", "BLOCK"
    elif field.startswith("advice_"):
        targets = {"advice"}
    elif field.startswith("rating_"):
        targets = {"rating"}
    elif field.startswith("discovery_"):
        phase, level = "AUXILIARY", "C"
    elif field in ("prediction_t1", "prediction_t5_v1", "prediction_t20_v1", "prediction_m6_v1"):
        targets = set()
    elif field in ("FX", "VALUATION_CALENDAR", "NOTICES", "CLOSE:NDX.US", "CLOSE:000300.SH",
                   "CLOSE:000905.SH", "CLOSE:CBA00203", "CLOSE:980017.SZ", "CLOSE:000171.SH"):
        targets, level, effect = set(PERIODS), "A", "BLOCK"
    elif field.startswith("CLOSE:") and field.endswith(".US") and field != "CLOSE:QQQ.US":
        targets, level, effect = set(PERIODS), "A", "BLOCK"
    status = row["status"]
    if proof is None and status not in PENDING:
        status = "REVIEW_REQUIRED"
    require(status in VERIFIED | PENDING, "READY_STATUS")
    reason = "核对本轮原件和查变回执" if proof else "待核本轮同版依据"
    if row["status"] in VERIFIED and not proof:
        reason = "原流程已核，尚缺本轮版本凭据"
    item = dict(id=field[:125] + "@" + (task.get("required_date") or "-") + "." + digest(task_key(task))[:12],
                field=field, phase=phase, status=status, reason=reason,
                next="按本项原渠道核对" if not proof else "原件变化后重核", recheck="按本轮截点与资料更新日复核",
                effects={k: dict(priority=level if k in targets else "C", effect=effect if k in targets else "NONE",
                                 reason=reason if k in targets else "不作为本项前提") for k in OUTPUTS})
    if proof:
        item.update(receipt_id=row["evidence_index_ref"]["receipt_id"], ref=proof["raw_sha256"],
                    event_at=proof["published_at"])
    return item


def _calendar_check(scope, window, row):
    """境内估值资格依据本份额规则和已签日历重算，不采信单独的完成标记。"""
    if scope.fund_code == "017437" or row["status"] not in VERIFIED:
        return None
    evidence = row.get("observations") or {}
    if evidence.get("profile") != "现有沪深官方日历规则":
        return None
    days, version = calendar()
    base, target = (date.fromisoformat(window[k]) for k in ("base_nav_date", "target_nav_date"))
    if (version == window["calendar_version"] == evidence.get("calendar_version") and base in days
            and target in days and days.index(target) == days.index(base) + 1
            and base <= datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date() < target):
        return dict(version=version, fund_code=scope.fund_code, base=str(base), target=str(target))
    return None


def research_plan(directory, scope, window, store):
    pairs = current_rows(directory, scope, window)
    return _research_plan_from_pairs(directory, scope, window, store, pairs)


def _research_plan_from_pairs(directory, scope, window, store, pairs):
    """正式入口只传原始清单。隔离演练用自己的授权库和逐行核过的同批映射。"""
    verified, items, slots = [], [], []
    quotes = {}
    chip_symbols = None
    notice = valuation = None
    for task, row in pairs:
        if task["field"] == "VALUATION_CALENDAR" and not row.get("evidence_index_ref"):
            valuation = _calendar_check(scope, window, row)
            if valuation:
                continue
        if task["field"] == "NOTICES" and row["status"] in VERIFIED and not row.get("evidence_index_ref"):
            from app.services.fund_ready_notices import INDEPENDENT_FROM, coverage

            current = datetime.fromisoformat(scope.keys()["cutoff"]) >= INDEPENDENT_FROM
            notice = coverage(scope, row, directory=directory if current else None)
            if notice:
                # 目录覆盖是一项程序检查，不把旧清单摘要当作新的原文或公告影响结论。
                continue
        receipt = row.get("evidence_index_ref")
        proof = None
        if receipt:
            require(row["status"] in VERIFIED and store.verify(scope, receipt["receipt_id"]) == receipt,
                    "READY_RECEIPT")
            _, proof = inspect_use(store.conn, scope, receipt["receipt_id"])
            fact = repo.read_node(store.conn, receipt["fact_version_id"], "FACT")["data"]
            require(fact["field"] == task["field"] and task.get("required_date") == fact["period"],
                    "READY_PERIOD")
            verified.append(row)
            if scope.fund_code == "008888" and task["field"].startswith("CLOSE:"):
                quotes[receipt["receipt_id"]] = row, proof
            if scope.fund_code != "017437":
                field = task["field"]
                if scope.fund_code in {"008888", "002112"} and fact["kind"] == "QUOTE":
                    if scope.fund_code == "002112":
                        from app.services.fund_002112_quotes import FIRST_CUTOFF, SYMBOLS

                        require(scope.keys()["cutoff"] >= stamp(FIRST_CUTOFF) and fact["basis"] == "PRICE"
                                and fact["entity"] == "company:" + field.removeprefix("CLOSE:"), "READY_QUOTE")
                        symbols = SYMBOLS
                    else:
                        from app.services.fund_008888_quotes import symbols_at

                        if chip_symbols is None:
                            chip_symbols = symbols_at(datetime.fromisoformat(scope.keys()["cutoff"]).astimezone(ZONE))
                        symbols = chip_symbols
                    symbol = field.removeprefix("CLOSE:")
                    require(symbol in symbols and fact["market"] == "CN", "READY_FIELD")
                    slots.append((field, ("exchange_quotes", symbol), receipt["receipt_id"]))
                else:
                    require(field in {"CLOSE:000300.SH", "CLOSE:000905.SH", "CLOSE:980017.SZ", "CLOSE:000171.SH"},
                            "READY_FIELD")
                    slots.append((field, ("index_points", field.split(":")[1]), receipt["receipt_id"]))
        items.append(impact_item(task, row, proof))
    if not verified:
        return None
    if scope.fund_code == "017437":
        from app.services.fund_ready_overseas import overseas_slots

        slots = overseas_slots(verified)
    layout = FactLayout(tuple(slots), tuple(items))

    def assemble(bound, records):
        facts, matrix = layout(bound, records)
        if notice:
            facts.update(notices_checked=True, notice_coverage=notice)
        if valuation:
            facts["domestic_valuation"] = valuation
        if bound.fund_code == "017437":
            from app.services.fund_ready_overseas import map_valuations

            facts = map_valuations(facts)
        else:
            cutoff = datetime.fromisoformat(bound.cutoff).astimezone(ZONE).date()
            sessions = [d.isoformat() for d in calendar()[0] if d < cutoff]
            require(len(sessions) >= 2, "READY_CALENDAR")
            facts["calendar"] = dict(sessions=sessions[-2:], last_completed=sessions[-1])
            if bound.fund_code == "002112":
                # 前收是本条日线给出的比较价，不另外冒充上一日的独立收盘回执。
                facts["indices"] = {}
                for symbol, item in facts.get("index_points", {}).items():
                    require(item["trade_date"] == sessions[-1].replace("-", ""), "READY_INDEX_DATE")
                    facts["indices"][symbol] = dict(code=symbol, basis="INDEX_CLOSE", ref=item["ref"],
                                                    published_at=item["published_at"],
                                                    points=[dict(date=sessions[-1], value=item["close"])])
        return facts, matrix

    receipts = tuple(sorted({r["evidence_index_ref"]["receipt_id"] for r in verified}))
    require(len(receipts) == len(verified) == len(slots), "READY_DUPLICATE_RECEIPT")
    from app.services.prediction_review_v2 import policy_v2

    plan = FreezePlan(store, scope, receipts, "FUND_PREDICTION_V2", digest(policy_v2()), VERSION, ())
    if scope.fund_code == "008888":
        from app.services.fund_008888_freeze_market import prepare

        return ResearchPlan(plan, assemble, prepare(directory, scope, window, quotes))
    return ResearchPlan(plan, assemble)
