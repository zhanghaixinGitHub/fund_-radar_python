"""F03 由现有运行入口显式注入。无进程、调度或独立发布者。"""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from app.repositories import fund_evidence_index as repo
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_budget import assert_daily_budget
from app.services.fund_daily_prediction import supplement_run_id
from app.services.fund_evidence_index import PRIVATE, Scope, stamp
from app.services.fund_evidence_quotes import business_symbol
from app.services.fund_evidence_workflow import FreezePlan
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_impact import VERSION, evaluate, public_facts, require
from app.services.fund_materials_store import versioned_save
from app.services.prediction_daily_guidance import scheduled_information_cutoff


def scope_of(state):
    code, = state["scope"]
    selection = state.get("scope_selection") or {}
    require(state.get("owner_user_id") and selection.get("policy") == "SINGLE_HOLDING"
            and selection.get("fund_code") == code and state["scope_hash"] == digest([code]), "POSITIVE_SCOPE")
    cutoff = scheduled_information_cutoff(state["window"], code)
    require(datetime.fromisoformat(stamp(state["checked_at"])).astimezone(ZONE).date() == cutoff.date(), "BATCH_DAY")
    scope = Scope(digest(state["owner_user_id"]), code, supplement_run_id(state), cutoff.isoformat())
    scope.keys()
    return scope


def bind(backend, state):
    service = getattr(backend, "preparation", None)
    if service is None and hasattr(backend, "connect_research"):
        service = backend.connect_research(state)
    if service is None:
        require("f03_preparation" not in state and "research_runtime" not in state, "PREPARATION_NOT_CONFIGURED")
        return
    service.bind(state)


def _verified(plan):
    """由只读、固定版本的授权回执重构输入，禁止从旧清单的摘要倒推原件。"""
    store, scope = plan.store, plan.scope
    material = {}
    for receipt in plan.receipts:
        ref = store.verify(scope, receipt)
        _, proof = repo.read_use(store.conn, receipt, scope.keys())
        fact = repo.read_node(store.conn, ref["fact_version_id"], "FACT")["data"]
        require(fact["kind"] not in PRIVATE and proof["purpose"] == "PREDICTION"
                and not repo.changed_inputs(store.conn, ref["fact_version_id"]), "FACT_ACCESS")
        require(proof["checked_at"] <= stamp(store.clock()) < proof["expires_at"], "CURRENT_PERMISSION")
        material[receipt] = dict(ref=ref, fact=fact, raw_sha256=proof["raw_sha256"],
                                 published_at=proof["published_at"])
    require(material and len(material) == len(plan.receipts), "RECEIPTS")
    return material


@dataclass(frozen=True)
class FactLayout:
    """每行是服务端预先指定的字段、在专项输入中的位置、对应回执。值只能从核过的事实中提取。"""

    slots: tuple
    items: tuple

    def __call__(self, scope, material):
        facts = dict(fund_code=scope.fund_code, information_cutoff=scope.cutoff)
        bound = set()
        for field, path, receipt in self.slots:
            require(receipt in material and path and path[0] not in {"fund_code", "information_cutoff",
                    "owner_scope", "account", "advice_as_of", "execution", "overlap"}, "LAYOUT")
            version = material[receipt]
            fact = version["fact"]
            require(fact["field"] == field and digest(fact["value"]) == fact["value_hash"], "LAYOUT_FIELD")
            value = deepcopy(fact["value"])
            if isinstance(value, dict):
                key = "source_ref" if scope.fund_code == "017437" else "ref"
                require(value.get(key, version["raw_sha256"]) == version["raw_sha256"], "LAYOUT_REF")
                require(stamp(value.get("published_at", version["published_at"])) == stamp(version["published_at"]),
                        "LAYOUT_TIME")
                value.update({key: version["raw_sha256"], "published_at": version["published_at"]})
            target = facts
            for index, key in enumerate(path):
                last = index == len(path) - 1
                part = value if last else ([] if type(path[index + 1]) is int else {})
                if isinstance(target, list):
                    require(type(key) is int and 0 <= key <= len(target), "LAYOUT_INDEX")
                    if key == len(target):
                        target.append(part)
                    else:
                        require(not last, "LAYOUT_DUPLICATE")
                else:
                    require(isinstance(target, dict) and isinstance(key, str) and key
                            and not (last and key in target), "LAYOUT_DUPLICATE")
                    target.setdefault(key, part)
                target = target[key]
            bound.add(receipt)
        require(bound == material.keys(), "LAYOUT_UNBOUND")
        return facts, deepcopy(list(self.items))


@dataclass(frozen=True)
class ResearchPlan:
    """assemble 是服务端分领域解析器，只消费那些由 F02 读回的具体事实。"""

    plan: FreezePlan
    assemble: Callable
    prepare_market: Callable | None = None

    def build(self):
        verified = _verified(self.plan)
        scope = self.plan.scope
        code = scope.fund_code
        facts, items = self.assemble(scope, verified)
        require(isinstance(items, list) and items, "IMPACT_REQUIRED")
        facts = public_facts(code, facts)
        traced = {}
        for key, row in verified.items():
            for alias in (row["ref"]["fact_version_id"], row["ref"]["source_version_id"], key, row["raw_sha256"]):
                traced.setdefault(alias, set()).add(stamp(row["published_at"]))

        def verify_times(obj):
            if isinstance(obj, list):
                for child in obj:
                    verify_times(child)
            if isinstance(obj, dict):
                if "published_at" in obj:
                    ref = obj.get("ref") or obj.get("source_ref")
                    require(ref in traced and traced[ref] == {stamp(obj["published_at"])}, "PUBLICATION_BINDING")
                for child in obj.values():
                    verify_times(child)

        verify_times(facts)
        for item in items:
            if item.get("receipt_id"):
                record = verified[item["receipt_id"]]
                require(item["field"] == record["fact"]["field"] and item["ref"] in {
                    record["raw_sha256"], record["ref"]["fact_version_id"], record["ref"]["source_version_id"]
                }, "ITEM_BINDING")
        require({item.get("receipt_id") for item in items} - {None} == verified.keys(), "UNMAPPED_RECEIPT")
        result = evaluate(code, datetime.fromisoformat(scope.cutoff), facts, items)
        require(set(result["specialty"]["evidence_refs"]) <= traced.keys(), "UNBOUND_REFERENCE")
        info = dict(version=VERSION, fund_code=code, cutoff=scope.cutoff, batch_id=scope.batch_id, items=items,
                    facts=facts, analysis_hash=digest(result), binding=digest(scope.keys()))
        return info, verified

    def identity(self):
        payload, refs = self.build()
        return digest([payload, sorted(refs), self.plan.model_version, self.plan.rule_version,
                       self.plan.calculation_version, self.plan.results, self.plan.pending])

    def enrich(self, data):
        payload, records = self.build()
        require(data["fund_code"] == payload["fund_code"]
                and stamp(data["information_cutoff"]) == stamp(payload["cutoff"])
                and data.get("batch_id", payload["batch_id"]) == payload["batch_id"], "FREEZE_SCOPE")
        if self.prepare_market is not None:
            data = self.prepare_market(data, records)
        facts = {}
        market = dict(data.get("market", {}))
        for row in records.values():
            fact = row["fact"]
            if fact["kind"] == "INDEX" and fact["market"] == "CN" and fact["basis"] == "PRICE":
                # 仅把已验的日线补进旧包的空位。旧值、日期或凭据冲突均不能覆盖。
                value = fact["value"]
                symbol = business_symbol(value["ts_code"])
                require(fact["field"] == "CLOSE:" + symbol and fact["period"].replace("-", "") == value["trade_date"],
                        "INDEX_DATE")
                quote = {"date": fact["period"], "source_ref": "reference-quote:" + symbol + ":" + row["raw_sha256"]}
                for name, key in (("close", "close"), ("previous_close", "pre_close"), ("change_pct", "pct_chg"),
                                  ("turnover_thousand_cny", "amount")):
                    number = Decimal(value[key])
                    quote[name] = int(number) if number == number.to_integral_value() else float(number)
                    require(Decimal(str(quote[name])) == number, "INDEX_PRECISION")
                prior = market.get(symbol, {})
                require(isinstance(prior, dict) and all(prior.get(k, v) == v for k, v in quote.items()),
                        "INDEX_CONFLICT")
                market[symbol] = {**quote, **prior}
                continue
            facts[row["ref"]["fact_version_id"]] = dict(ref=row["ref"], value=fact["value"],
                                                          raw_sha256=row["raw_sha256"])
        result = dict(data, batch_id=payload["batch_id"], f03_research=payload, evidence_facts=facts)
        if market:
            result["market"] = market
        return result

    def check_periods(self, packets):
        data = packets["T1"]["input"]
        require(self.enrich(data) == data, "INPUT_CHANGED")
        for period, packet in packets.items():
            other = packet["input"] if period == "T1" else packet["input"]["data"]
            require(other == data, "PERIOD_INPUT_CHANGED")
        return data

    def freeze(self, **kwargs):
        data = self.check_periods(kwargs["packets"])
        missing = [row["id"] for row in data["f03_research"]["items"]
                   if row["status"] not in {"REUSED_VERIFIED", "NEW_VERIFIED"}]
        return replace(self.plan, pending=(*self.plan.pending, *missing)).freeze(**kwargs)

    def replay(self, frozen):
        row, = frozen["funds"]
        require(row.get("fund_code") == self.plan.scope.fund_code and row.get("evidence_manifest"), "FROZEN_INDEX")
        restored = self.plan.store.replay(self.plan.scope, row["evidence_manifest"])
        require(not restored["changed_inputs"], "INPUT_CHANGED")
        require(all(restored[k] == getattr(self.plan, k) for k in (
            "model_version", "rule_version", "calculation_version"))
            and restored["results"] == sorted(set(self.plan.results))
            and [r["receipt_id"] for r in restored["references"]] == sorted(self.plan.receipts)
            and set(self.plan.pending) <= set(restored["pending"]), "PLAN_CHANGED")
        if "source_hash" in row:
            require(row["source_hash"] == digest(restored["packets"]["T1"]), "FROZEN_SOURCE")
        data = self.check_periods(restored["packets"])
        require(all(item["id"] in restored["pending"] for item in data["f03_research"]["items"]
                    if item["status"] not in {"NEW_VERIFIED", "REUSED_VERIFIED"}), "PENDING_CHANGED")
        return row["evidence_manifest"], restored, data

    def confirm(self, frozen):
        _, _, data = self.replay(frozen)
        return digest(data["f03_research"])


class Preparation:
    """每日入口同一实例，按服务端提供的账户权限、官方日历和版本读取器工作。"""

    def __init__(self, *, source_factory=None, research_factory=None, rating_options=None, clock=now, market=None,
                 account_reader=None, shadow=None):
        self.shadow = shadow
        self.source_factory = source_factory
        self.research_factory = research_factory
        self.rating_options = rating_options
        self.clock = clock
        self.market = market
        self.account_reader = account_reader
        self.scope = self.sources = self.research = None
        self.nav_dates = ()

    def bind(self, state):
        from app.services.fund_f03_rating import plan_rating

        scope = scope_of(state)
        code = scope.fund_code
        binding = digest([scope.keys(), state["window"]])
        if "f03_preparation" in state:
            old = state["f03_preparation"]
            require(old["binding"] == binding and old["version"] == VERSION, "PREPARATION_SCOPE")
        if self.scope:
            require(self.scope.keys() == scope.keys(), "PREPARATION_SCOPE")
        else:
            self.scope = scope
            self.sources = self.source_factory(scope) if self.source_factory else None
        if self.sources:
            require(self.sources.scope.keys() == scope.keys(), "SOURCE_SCOPE")
        options = self.rating_options(scope) if self.rating_options else state.get("f03_rating", {}).get(code, {})
        if options:
            state["f03_rating"] = {code: options}
        plan = plan_rating(code, scope.cutoff[:10], **{k: v for k, v in options.items() if k != "dossier_ref"})
        self.nav_dates = tuple(plan["missing_dates"].get("nav", ()))
        state["f03_preparation"] = dict(version=VERSION, binding=binding, rating_month=plan["rating_month"],
                                        dependencies=plan["dependencies"], missing=plan["missing"],
                                        missing_date_counts={k: len(v) for k, v in plan["missing_dates"].items()})

    def rating_input(self, state, code):
        from app.services.fund_f03_rating import rating_input

        require(scope_of(state).keys() == self.scope.keys() and code == self.scope.fund_code, "RATING_SCOPE")
        return rating_input(state, code)

    def bound_rating_options(self, state, code):
        require(scope_of(state).keys() == self.scope.keys() and code == self.scope.fund_code, "RATING_SCOPE")
        return state["f03_rating"][code]

    def prepare_market(self, codes, directory):
        from app.services.fund_f03_nav import prepare_market

        require(self.scope and list(codes) == [self.scope.fund_code], "MARKET_SCOPE")

        def guard():
            assert_daily_budget(directory, self.clock())

        guard()
        refresh = (self.market or prepare_market)(
            codes, directory=directory, cutoff=self.scope.cutoff, check_budget=guard,
            required_dates={self.scope.fund_code: list(self.nav_dates)})
        require(refresh["scope"] == list(codes) and stamp(refresh["information_cutoff"]) == self.scope.keys()["cutoff"]
                and [r["fund_code"] for r in refresh["items"]] == list(codes), "MARKET_BINDING")
        if hasattr(self, "maintain_sources"):
            refresh["maintenance"] = self.maintain_sources(refresh)
        path = directory / "simulation-market-refresh.json"
        guard()
        versioned_save(path, refresh)
        require(read(path) == refresh, "MARKET_READBACK")
        return refresh

    def review_plan(self, code):
        require(self.scope and self.scope.fund_code == code and self.research_factory, "RESEARCH_NOT_CONFIGURED")
        plan = self.research_factory(self.scope)
        require(isinstance(plan, ResearchPlan) and plan.plan.scope.keys() == self.scope.keys(), "RESEARCH_SCOPE")
        return plan

    def execution(self, state):
        """本人执行条件另走账户版本读取器，只把核验结果和摘要写入建议回执。"""
        from app.services.fund_daily_analysis import PERIODS
        from app.services.fund_daily_quality import CROSS_MARKET_FIELDS
        from app.services.fund_f03_domestic import overlap
        from app.services.fund_f03_us import _execution

        scope = scope_of(state)
        require(scope.keys() == self.scope.keys(), "EXECUTION_SCOPE")
        result = dict(binding=digest(scope.keys()), status="PENDING", code=scope.fund_code)
        if not self.account_reader:
            return result
        account = self.account_reader(scope)
        require(account["binding"] == digest(scope.keys()) and account["owner_scope"] == scope.owner_hash
                and account["business_version"], "ACCOUNT_VERSION")
        cutoff = datetime.fromisoformat(scope.cutoff)
        through = datetime.fromisoformat(account["advice_as_of"])
        require(cutoff <= through <= self.clock(), "EXECUTION_TIME")
        if account.get("research_estimate") is not None:
            from app.services.fund_008888_research_estimate import CONFIRMED_PLATFORM, MISSING, validate

            require(scope.fund_code == "008888" and account.get("pending") == ["advice_conditions"]
                    and "trade_conditions" not in account, "ESTIMATE_SCOPE")
            estimate = account["research_estimate"]
            result.update(status="ESTIMATED", advice_only=True, execution_approved=False,
                          platform=CONFIRMED_PLATFORM, missing=list(MISSING), estimate=estimate,
                          conditions=digest(estimate), checked_at=through.isoformat(),
                          version=digest(account["business_version"]),
                          overlap=overlap(account["positions"], owner_hash=scope.owner_hash, as_of=through))
            validate(result, digest(scope.keys()), scope.fund_code, cutoff)
            return result
        if account.get("pending"):
            return dict(result, missing=account["pending"])
        if scope.fund_code == "017437":
            checks = {}
            for horizon in PERIODS:
                checks[horizon] = {}
                for field in CROSS_MARKET_FIELDS:
                    row = _execution(account, horizon, field, through, cutoff)
                    checks[horizon][field] = digest(row)
            result["cross_market"] = checks
        else:
            if scope.fund_code == "008888":
                result["overlap"] = overlap(account["positions"], owner_hash=scope.owner_hash, as_of=through)
            require(account["trade_conditions"]["fund_code"] == scope.fund_code
                    and account["trade_conditions"]["verified"] is True
                    and account["trade_conditions"]["source_ref"], "TRADE_CONDITIONS")
            result["conditions"] = digest(account["trade_conditions"])
        return dict(result, status="VERIFIED", checked_at=through.isoformat(),
                    version=digest(account["business_version"]))
