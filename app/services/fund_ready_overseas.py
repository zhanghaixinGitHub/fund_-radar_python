"""017437 逐项预约、核同版及回读。主流程仍控制任务、事务、时限和正式发布。"""

from datetime import datetime, timedelta

from app.repositories import fund_evidence_index as repo
from app.services import fund_daily_evidence as evidence
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import ZONE, calendar, canonical, digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_market_clock import NEW_YORK, latest_us_close
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_ready_overseas_access import DOMAIN, OverseasAccess
from app.services.fund_ready_overseas_sources import (
    CLOSE,
    CODE,
    LIMIT,
    PARSERS,
    RULE,
    RULE_DATE,
    RULE_HASH,
    SOURCES,
    _key,
    event_time,
    identity,
    register_response,
    require,
)

__all__ = ["DOMAIN", "PARSERS", "OverseasAccess", "OverseasReview", "overseas_slots", "overseas_tasks",
           "map_valuations", "register_response"]

NEXT = {
    "CLOSE": "核准个股、指数和对照 ETF 各自的日线用途，核对实际停市、原始收盘和同版公开时刻。",
    "FX": "按授权核对同日美元兑人民币中间价及单位，现汇和手工目录只作对照。",
    "US_REAL_YIELD": "核美国财政部十年期实际利率原始响应及该版更新时间。",
    "OVERSEAS_NAV": "核华宝 017437 C 份额原件的净值、估值日期和同版公开时刻。",
    "US_VALUATION_RULE": "按版本核对本 C 份额招募说明书的估值日和中间价条款，查有无后续修订。",
    "US_DISCLOSED_REPORT": "核华宝本 C 对应定报的公告编号、报告期、十个证券代码和逐股净值权重。",
    "US_EXCHANGE": "核交易所实际停市和提前收市状态，须覆盖纽约当日及最近两个已收盘交易日。",
    "VALUATION_CALENDAR": "分别核 C 类正式估值日、适用合同及美股交易日映射，开放日或净值日期不能单独证明映射。",
}


def _pending(field, reason):
    category = field.split(":")[0]
    status = ("ACCESS_REQUIRED" if reason in {"NO_PERMISSION", "EXPIRED", "DENIED"} else
              "MISMATCH" if reason in {"AMBIGUOUS", "VERSION_CHANGED", "REVISION_PENDING"} else
              "TEMPORARY_FAILURE" if reason in {"RATE_LIMITED", "NETWORK_ERROR"} else "REVIEW_REQUIRED")
    origin = identity(field)[0] if category != "VALUATION_CALENDAR" else "FSFUND"
    return dict(status=status, attempted_source=origin, next_source=NEXT[category],
                summary="未核实本轮适用版本，保留原待办。", observations=dict(reason=reason,
                    source_checks=[dict(source=origin, action="lookup", reason=reason)]))


def _pair(cutoff):
    current = latest_us_close(cutoff)
    prior = latest_us_close(current - timedelta(seconds=1))
    return str(prior.date()), str(current.date())


def _last_fx(cutoff):
    days, _ = calendar()
    today = cutoff.astimezone(ZONE).date()
    require(days[0] < today <= days[-1] + timedelta(days=1), "OVERSEAS_CN_CALENDAR")
    return str(max(d for d in days if d < today))


def overseas_tasks(scope, portfolio, *, include_rule=True):
    """仅从本轮有披露日期的报告展开查证线索，计划日历不证明当天真实交易。"""
    require(scope.fund_code == CODE, "OVERSEAS_SCOPE")
    cutoff = datetime.fromisoformat(scope.keys()["cutoff"]).astimezone(ZONE)
    if "watch" in portfolio:
        report = portfolio["reports"][CODE]
        require(report["sourceUrl"] and report["id"], "OVERSEAS_REPORT")
        symbols = [row["security"] for row in portfolio["watch"]]
        public = {"published_date": report["publishedDate"]}
    else:
        report = portfolio
        require(report["fund_code"] == CODE and report["source_ref"], "OVERSEAS_REPORT")
        public = dict(published_date=report["publishedDate"], published_at=report["published_at"])
        require(datetime.fromisoformat(report["published_at"]).astimezone(ZONE).date().isoformat()
                == report["publishedDate"], "OVERSEAS_REPORT")
        symbols = [row["code"] for row in report["companies"]]
    require(index.day(report["endDate"]) <= index.day(report["publishedDate"]) and public_by_cutoff(public, cutoff)
            and symbols and len(symbols) == len(set(symbols)) <= 10
            and all(CLOSE.fullmatch("CLOSE:" + s) and s not in {"NDX.US", "QQQ.US"} for s in symbols),
            "OVERSEAS_REPORT")
    pair = _pair(cutoff)
    entries = [(field, day) for day in pair for field in [
        "CLOSE:NDX.US", *("CLOSE:" + s for s in sorted(symbols)), "FX", "VALUATION_CALENDAR"]]
    entries += [("CLOSE:QQQ.US", pair[-1]), ("US_REAL_YIELD", pair[-1]), ("FX", _last_fx(cutoff))]
    if include_rule:
        entries[:0] = [("US_DISCLOSED_REPORT", report["endDate"]),
                       ("US_EXCHANGE", str(cutoff.astimezone(NEW_YORK).date()))]
        if str(cutoff.date()) > RULE_DATE:
            entries.insert(0, ("US_VALUATION_RULE", RULE_DATE))
    return tuple(dict(fund_code=CODE, field=field, required_date=period, information_cutoff=scope.cutoff)
                 for field, period in dict.fromkeys(entries))


def overseas_slots(rows):
    """已有回执的映射。FactLayout 仍会按独立读回的事实验证字段和版本。"""
    slots, seen, sizes = [], set(), {}
    for row in rows:
        if row["status"] not in {"REUSED_VERIFIED", "NEW_VERIFIED"}:
            continue
        field = row["field"]
        require(row["fund_code"] == CODE and OverseasReview.supports(CODE, field), "OVERSEAS_FIELD")
        receipt = index.hashed(row["evidence_index_ref"]["receipt_id"])
        period = index.day(row.get("required_date") or row["observations"]["date"])
        if field in {"US_REAL_YIELD", "OVERSEAS_NAV", "US_VALUATION_RULE", "US_DISCLOSED_REPORT", "US_EXCHANGE"}:
            path = {"US_REAL_YIELD": ("macro", "real_yield_pct"), "OVERSEAS_NAV": ("nav",),
                    "US_DISCLOSED_REPORT": ("report",), "US_EXCHANGE": ("exchange",),
                    "US_VALUATION_RULE": ("valuation_rule",)}[field]
            key = field
        else:
            collection = {"FX": "official_fx", "VALUATION_CALENDAR": "valuation_dates"}.get(field, "closes")
            path = (collection, sizes.get(collection, 0))
            sizes[collection] = path[1] + 1
            key = (field, period)
        require(key not in seen, "OVERSEAS_DUPLICATE")
        seen.add(key)
        slots.append((field, path, receipt))
    return tuple(slots)


def map_valuations(facts):
    """由 FactLayout 逐份核过的日期、规则和真实行情组成。F03 仍会另核实际交易所状态及合同版本。"""
    require(facts["fund_code"] == CODE and "valuations" not in facts, "OVERSEAS_MAPPING")
    if exchange := facts.get("exchange"):
        exceptions = [dict(row, source_ref=exchange["source_ref"], published_at=exchange["published_at"])
                      for row in exchange["exceptions"]]
        facts = dict(facts, exchange=dict(exchange, exceptions=exceptions))
    rule = facts.get("valuation_rule")
    verified = []
    if rule:
        require(rule["source_ref"] == rule["version"] == RULE_HASH and rule["fund_code"] == CODE
                and rule["share_class"] == "C" and rule["basis"] == "RELEVANT_EXCHANGE_OR_MANDATORY_DISCLOSURE",
                "OVERSEAS_MAPPING_RULE")
        for item in facts.get("valuation_dates", ()):
            day = index.day(item["valuation_date"])
            corresponding = [r for r in facts.get("closes", ()) if r["symbol"] == "NDX.US"
                             and r["trade_date"] == day and r["session"] == "REGULAR_CLOSE"
                             and r["basis"] == "PRICE_INDEX" and r["status"] == "TRADED"]
            if (len(corresponding) == 1 and item["share_class"] == "C" and item["fund_code"] == CODE
                    and item["basis"] == "C_VALUATION_DATE" and day >= RULE_DATE):
                verified.append(dict(item, trade_date=day, status="VERIFIED", contract_version=rule["version"],
                                     exchange_ref=corresponding[0]["source_ref"]))
    return {**facts, "valuations": sorted(verified, key=lambda row: row["trade_date"])}


def _result(task, source, fact, proof, ref, raw_path, cutoff):
    field, day, values = fact["field"], fact["period"], fact["value"]
    checksum = source["raw_sha256"]
    path, _ = evidence._original_path(dict(raw_path=str(raw_path(source)), raw_sha256=checksum))
    require(0 < source["size"] <= LIMIT)
    raw = evidence._raw_bytes(path, checksum)
    parser = PARSERS[source["resource"] + "_V1", RULE]
    require(len(raw) == source["size"] and parser(raw)[_key(field, day)] == values
            and fact["happened_at"] == index.stamp(event_time(field, day, values)), "OVERSEAS_WRONG_FACT")
    key = field + ":" + day + ":" + checksum
    body = observations = dict(values, date=day)
    kind = "MARKET_DATA"
    if CLOSE.fullmatch(field):
        body = {**values, "symbol": values["provider_symbol"]}
        observations = dict(date=day, quote=dict(values, date=day, source_ref=key))
    elif field == "FX":
        kind = "FX_REFERENCE_DATA"
        body = observations = dict(date=day, USD_CNY=values["rate"])
    elif field == "US_REAL_YIELD":
        body = dict(trade_date=day, updated_at=values["updated_at"], real_10y_pct=values["value"])
    elif field in ("OVERSEAS_NAV", "VALUATION_CALENDAR"):
        kind = "FUND_NAV"
    elif field == "US_VALUATION_RULE":
        kind = "PROSPECTUS"
    elif field in {"US_DISCLOSED_REPORT", "US_EXCHANGE"}:
        kind = "REPORT" if field == "US_DISCLOSED_REPORT" else "EXCHANGE_STATUS"
    when = datetime.fromisoformat(proof["published_at"]).astimezone(ZONE)
    if field == "US_DISCLOSED_REPORT":
        require(str(when.date()) == values["publishedDate"], "OVERSEAS_REPORT_PERIOD")
    if field == "US_EXCHANGE":
        require(str(when.astimezone(NEW_YORK).date()) == day == str(cutoff.astimezone(NEW_YORK).date()),
                "OVERSEAS_EXCHANGE_COVERAGE")
    public = dict(id=key, url=source["url"], kind=kind, raw_path=str(path), raw_sha256=checksum, source_hash=checksum,
                  body=canonical(body), body_hash=digest(canonical(body)), body_scope="VERIFIED_SOURCE_TRANSFORM",
                  published_date=str(when.date()), **{k: proof[k] for k in
                      ("published_at", "available_at", "received_at", "publication_proof")})
    row = dict(status="REUSED_VERIFIED", fund_code=CODE, field=field, required_date=task.get("required_date"),
               summary=f"{field} {day} 已核授权、原件、公开时刻和本轮查变回执。", attempted_source=source["url"],
               evidence_index_ref=ref, evidence_ref=str(path), evidence_sha256=checksum, public_sources=[public],
               observations={**observations, "source": {k: v for k, v in public.items() if k != "body"}})
    evidence.validate_supplement_sources(row, CODE, cutoff, path, raw)
    return row


class OverseasReview:
    def __init__(self, scope, *, store=None, domain=None, recheck=None, raw_path=None, permission=None):
        require(scope.fund_code == CODE, "OVERSEAS_SCOPE")
        self.scope, self.store, self.domain = scope, store, domain or DOMAIN
        self.recheck, self.raw_path = recheck, raw_path
        self.permission = permission
        self._rows = {}

    @staticmethod
    def supports(code, field):
        return code == CODE and (field in SOURCES or field == "VALUATION_CALENDAR" or bool(CLOSE.fullmatch(field)))

    @property
    def rows(self):
        return tuple(self._rows.values())

    def receipts(self, scope):
        require(self.scope.keys() == scope.keys(), "OVERSEAS_SCOPE")
        return tuple(row["evidence_index_ref"]["receipt_id"] for row in self.rows if "evidence_index_ref" in row)

    def consume(self, task, *, scope):
        field = task["field"]
        require(self.supports(task["fund_code"], field) and self.scope.keys() == scope.keys()
                and index.stamp(task["information_cutoff"]) == scope.keys()["cutoff"], "OVERSEAS_SCOPE")
        cutoff = datetime.fromisoformat(scope.keys()["cutoff"]).astimezone(ZONE)
        try:
            result = self._lookup(task, scope, cutoff)
        except (KeyError, TypeError, ValueError, ArithmeticError, FileNotFoundError, TimeoutError) as exc:
            reason = {"F02_NO_DISCLOSED_RELATION": "RELATION_REQUIRED", "F02_PUBLICATION_PROOF": "PUBLICATION_REQUIRED",
                      "F02_INDEPENDENT_RECHECK": "RECHECK_REQUIRED", "F02_STALE_RECHECK": "RECHECK_REQUIRED",
                      "OVERSEAS_PROOF_CHANGED": "VERSION_CHANGED", "OVERSEAS_ORIGINAL_CHANGED": "VERSION_CHANGED",
                      "DAILY_ORIGINAL_DIGEST_MISMATCH": "VERSION_CHANGED"}.get(str(exc), _reason(exc))
            if isinstance(exc, FileNotFoundError):
                reason = "MISSING_ORIGINAL_OR_RECEIPT"
            result = _pending(field, reason)
        row = {**task, **result}
        self._rows[field, task.get("required_date")] = row
        return row

    def _lookup(self, task, scope, cutoff):
        field = task["field"]
        period = task.get("required_date")
        if not period and field != "OVERSEAS_NAV":
            period = _last_fx(cutoff) if field == "FX" else _pair(cutoff)[-1]
        if not period or index.day(period) >= str(cutoff.date()):
            return _pending(field, "PERIOD_REQUIRED")
        if (CLOSE.fullmatch(field) or field == "US_REAL_YIELD") and period not in _pair(cutoff):
            return _pending(field, "NOT_RECENT_COMPLETED_SESSION")
        if field == "VALUATION_CALENDAR":
            rule = self._rows.get(("US_VALUATION_RULE", RULE_DATE), {})
            close = self._rows.get(("CLOSE:NDX.US", period), {})
            if not close:
                close = self._rows.get(("CLOSE:NDX.US", None), {})
            if (period < RULE_DATE or rule.get("evidence_sha256") != RULE_HASH
                    or close.get("observations", {}).get("date") != period):
                return _pending(field, "VERIFIED_CONTRACT_MAPPING_REQUIRED")
            for row in (rule, close):
                ref = row["evidence_index_ref"]
                require(self.store.verify(scope, ref["receipt_id"]) == ref
                        and not repo.changed_inputs(self.store.conn, ref["fact_version_id"]), "OVERSEAS_PROOF_CHANGED")
        if (self.store is None or not callable(self.recheck) or not callable(self.raw_path)
                or (self.permission is not None and not self.permission(field))):
            return _pending(field, "NO_PERMISSION")
        store = self.store
        require(store.conn.in_transaction(), "OVERSEAS_TRANSACTION")
        provider, resource, url, entity, market, basis, kind = identity(field)
        versions = index.candidates(store.conn, domain=self.domain, provider=provider, resource=resource,
                                    entity=entity, market=market, field=field, basis=basis, period=period, kind=kind)
        active = [v for v in versions if not repo.changed_inputs(store.conn, v)]
        if not active:
            return _pending(field, "REVISION_PENDING" if versions else "NO_INDEXED_ORIGINAL")
        if len(active) != 1:
            raise Unavailable("AMBIGUOUS")
        version, = active
        with store.conn.begin_nested():
            fact = repo.read_node(store.conn, version, "FACT")["data"]
            source = repo.read_node(store.conn, fact["source_version_id"], "SOURCE")["data"]
            require(source["url"] == url, "OVERSEAS_WRONG_SOURCE")
            receipt = index.certify(store.conn, scope, version, domain=self.domain, purpose="PREDICTION",
                                    read_raw=store.read_raw, parsers=PARSERS, authorize=store.authorize,
                                    recheck=self.recheck, read_publication=store.read_publication, clock=store.clock())
            ref, proof = index.inspect_use(store.conn, scope, receipt)
            require(ref["fact_version_id"] == version and store.verify(scope, receipt) == ref,
                    "OVERSEAS_WRONG_RECEIPT")
            result = _result(task, source, fact, proof, ref, self.raw_path, cutoff)
            # 只从本轮已核的招募书及披露表登记关系，不把 QQQ、未知行业或线索推成实际持仓。
            relations = []
            if field == "US_VALUATION_RULE":
                relations = [("INDEX", "index:NDX.US"), ("MACRO", "macro:USD_CNY"), ("MACRO", "macro:US_CASH")]
            if field == "US_DISCLOSED_REPORT":
                relations = [("HOLDING", "company:" + r["code"]) for r in fact["value"]["companies"]]
            for relation, related in relations:
                index.add_relation(store.conn, domain=self.domain, subject="fund:" + CODE, related=related,
                                   kind=relation, valid_from=period, disclosed=proof["published_at"], version=version)
            return result
