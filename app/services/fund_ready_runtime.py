"""仅由既有单基金运行调用。预检与真实入口共用读取器，不在导入或服务启动时执行。"""

import os
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from app.db.session import get_nav_sample_storage_engine
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET, assert_daily_budget
from app.services.fund_daily_scope import SINGLE_RUN_NAME, single_run_name
from app.services.fund_evidence_index import PILOT, stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_impact import VERIFIED, require
from app.services.fund_f03_preparation import Preparation, scope_of
from app.services.fund_f04_archive import Archive
from app.services.fund_f04_brief import ShadowReview
from app.services.fund_ready_research import research_plan
from app.services.fund_ready_schema import REV, inspect_schema

FIRST_DAY = date(2026, 12, 18)
LOCAL = PROJECT / ".local-runs"
BINDING = "READY_V1"


def connect(backend, state):
    """仅在原入口完成持仓核对以后绑定。旧批次和任意试验目录不自动接正式库。"""
    directory = Path(backend.directory).absolute()
    selected = state.get("scope_selection") or {}
    code = selected.get("fund_code")
    if (selected.get("policy") != "SINGLE_HOLDING" or code not in PILOT or not state.get("scope")
            or directory.parent != LOCAL or not (SINGLE_RUN_NAME.fullmatch(directory.name)
            or (directory / INDEPENDENT_RERUN_TICKET).is_file())):
        return None
    at = datetime.fromisoformat(state["checked_at"]).astimezone(ZONE)
    if at.date() < FIRST_DAY:
        return None
    bound = state.get("research_runtime")
    if os.getenv("FUND_DAILY_RESEARCH_WRITES") == "0":
        require(not bound and "f03_preparation" not in state, "READY_DISABLED_ON_RESUME")
        return None
    # 存储回切只作用于新批次。已绑定的研究核验和本批次的原存法都要保留。
    if bound:
        require(bound.get("full_inputs", False) == (os.getenv("FUND_DAILY_SHARED_WRITES") == "0"),
                "READY_INPUT_STORAGE_CHANGED")
    check_object_path(LOCAL, directory, directory / "run.json")
    assert_daily_budget(directory, now())
    if SINGLE_RUN_NAME.fullmatch(directory.name):
        require(directory.name == single_run_name(at, code), "READY_DIRECTORY")
    require(backend.owner == state["owner_user_id"] and backend.scope == state["scope"] == [code]
            and backend.window == state["window"] and backend.scope_selection == selected, "READY_CONTEXT")
    scope = scope_of(state)
    require(scope.keys()["cutoff"] <= stamp(now()), "READY_FUTURE")
    service = ReadyPreparation(directory)
    try:
        service.open(scope)
        return service
    except BaseException:
        service.close()
        raise


class TransactionalSources:
    """一条查变使用一次短事务。未通过的回执及中途异常均不提交。"""

    def __init__(self, conn, consumer, scope, budget):
        self.conn, self.consumer, self.scope, self.budget = conn, consumer, scope, budget

    def supports(self, code, field):
        return self.consumer.supports(code, field)

    def consume(self, task, *, scope):
        self.budget()
        require(scope.keys() == self.scope.keys() and task["fund_code"] == scope.fund_code, "READY_SCOPE")
        with self.conn.begin() as tx:
            result = self.consumer.consume(task, scope=scope)
            self.budget()
            if result["status"] not in VERIFIED:
                tx.rollback()
            else:
                require(result.get("evidence_index_ref", {}).get("receipt_id"), "READY_RECEIPT")
        return result


class ReadyPreparation(Preparation):
    def __init__(self, directory, *, clock=now):
        from app.services.fund_ready_account import AccountReaders

        self.directory = Path(directory)
        self.conn = self.window = self.adapters = None
        self.compare_input = os.getenv("FUND_DAILY_F04_COMPARE") != "0"
        readers = self.readers = AccountReaders(self.directory, clock=clock)
        shadow = ShadowReview(Archive(LOCAL / "fund-research-profiles"), positions=readers.positions,
                              references=readers.references)
        super().__init__(rating_options=readers.rating_options, account_reader=readers.account_reader,
                         source_factory=self._sources, research_factory=self._research, clock=clock, shadow=shadow)

    def guard(self):
        assert_daily_budget(self.directory, self.clock())

    def open(self, scope):
        from app.services.fund_ready_sources import ReadySources

        self.guard()
        require(self.readers.positions(scope)["positive"], "READY_HOLDING")
        self.conn = get_nav_sample_storage_engine().connect()
        with self.conn.begin():
            require(inspect_schema(self.conn)["revision"] == REV, "READY_SCHEMA")
            self.adapters = ReadySources(self.conn, budget=self.guard, clock=self.clock)
            self.consumer = self.adapters.source_factory(scope)
            self.opened_scope = scope.keys()

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _sources(self, scope):
        require(scope.keys() == self.opened_scope, "READY_SCOPE")
        return TransactionalSources(self.conn, self.consumer, scope, self.guard)

    def bind(self, state):
        self.guard()
        scope = scope_of(state)
        identity = dict(version=BINDING, schema=REV, binding=digest([scope.keys(), state["window"]]))
        if os.getenv("FUND_DAILY_SHARED_WRITES") == "0":
            identity["full_inputs"] = True
        # 独立关闭新批次对照，不改变原件核查、共享存法和已启动批次的模式。
        if "research_runtime" in state:
            self.compare_input = not state["research_runtime"].get("comparison_off", False)
        if not self.compare_input:
            identity["comparison_off"] = True
        require(scope.keys() == self.opened_scope and state.get("research_runtime", identity) == identity,
                "READY_BINDING")
        if self.window is not None:
            require(self.window == state["window"], "READY_WINDOW")
        # 三年逐日覆盖只在进程内计算，运行状态按版本和缺项计数保存。
        staged = dict(state)
        super().bind(staged)
        self._options = staged["f03_rating"]
        options = self._options[scope.fund_code]
        raw_hash = digest(options.get("dossier_ref"))
        prior = state.get("f03_preparation", {}).get("dossier_version")
        require(prior is None or prior == raw_hash, "READY_DOSSIER_CHANGED")
        state["f03_preparation"] = dict(staged["f03_preparation"], dossier_version=raw_hash,
                                        coverage_version=digest(options))
        self.window = state["window"]
        state["research_runtime"] = identity

    def bound_rating_options(self, state, code):
        # 正式入口不在 run.json 复制三年的原始输入。补件和独立回读必须核对同一轮内存版本。
        options = super().bound_rating_options(dict(state, f03_rating=self._options), code)
        require(state["f03_preparation"]["coverage_version"] == digest(options), "READY_RATING_CHANGED")
        return options

    def rating_input(self, state, code):
        options = self.bound_rating_options(state, code)
        return super().rating_input(dict(state, f03_rating={code: options}), code)

    def maintain_sources(self, refresh):
        from app.services.fund_stage4_runtime import checked, maintain

        result = maintain(self, refresh)
        checked(self.scope, {**refresh, "maintenance": result}, directory=self.directory)
        return result

    def additional_tasks(self, profiles):
        if self.scope.fund_code != "017437":
            from app.services.fund_ready_sources_receipts import required_session

            day = required_session(self.scope.cutoff)
            symbols = ("000300.SH", "000905.SH") + (
                ("000171.SH", "CBA00203") if self.scope.fund_code == "002112" else ("980017.SZ",))
            if self.scope.fund_code == "008888" and (profiles.get("008888") or {}).get("target_funds"):
                symbols += self.adapters.chip.task_symbols(self.scope, profiles["008888"])
            if self.scope.fund_code == "002112" and profiles.get("002112"):
                from app.services.fund_002112_quotes import FIRST_CUTOFF

                if stamp(self.scope.cutoff) >= stamp(FIRST_CUTOFF):
                    symbols += self.adapters.debon.task_symbols(self.scope, profiles["002112"])
            return tuple(dict(fund_code=self.scope.fund_code, field="CLOSE:" + symbol,
                              required_date=day, information_cutoff=self.scope.cutoff) for symbol in symbols)
        from app.services.fund_ready_overseas import overseas_tasks

        profile = profiles["017437"]
        require(stamp(profile["market_cutoff"]) == self.scope.keys()["cutoff"], "READY_PORTFOLIO")
        return overseas_tasks(self.scope, profile["market_portfolio"])

    def _research(self, scope):
        return research_plan(self.directory, scope, self.window, self.adapters.store)

    @contextmanager
    def review(self, code):
        self.guard()
        require(self.scope and self.scope.fund_code == code, "READY_REVIEW_SCOPE")
        self.conn.begin()
        try:
            plan = self._research(self.scope)
            if plan is not None:
                require(plan.plan.scope.keys() == self.opened_scope, "READY_REVIEW_SCOPE")
            yield plan
            self.guard()
        finally:
            # 对照、展开和审阅阶段只读。异常不得冲掉已核对的 F02 冻结，也不得提交半份。
            self.conn.rollback()

    def _confirmed(self):
        self.guard()
        self.conn.commit()

    def prepare_review(self, code, packet):
        from app.services.fund_daily_review import prepare_daily_review

        with self.review(code) as plan:
            if plan is None:
                return {**packet, "preparation_status": "WAITING_SOURCE_REPAIR",
                        "source_summary": {"frozen_count": 0, "reason": "NO_CURRENT_VERIFIED_RECEIPTS"}}
            return prepare_daily_review(self.directory, packet, research=plan, shadow=self.shadow,
                                        on_frozen=self._confirmed, compare_input=self.compare_input)

    def lookup(self, code, packet_path, *, number=None, reason=None, offset=0, length=480, model_preview=False,
               packet_hash=None):
        from app.services.fund_evidence_index import hashed

        require(code in PILOT and type(model_preview) is bool and not (model_preview and number is not None)
                and (number is None) == (reason is None), "READY_REVIEW_SCOPE")
        path = Path(packet_path).absolute()
        base = self.directory / "analysis" / code
        require(path.name == "comparison.json" and path.parent.parent == base and path.resolve() == path,
                "READY_REVIEW_PATH")
        hashed(path.parent.name)
        check_object_path(self.directory, base, path.parent, path)
        from app.services.fund_f04_brief import LIMIT

        require(path.stat().st_size <= LIMIT + 256, "READY_REVIEW_SIZE")
        with self.review(code) as plan:
            require(plan is not None, "READY_REVIEW_MISSING")
            sources, trial = path.parent / "sources", path.parent / "trial"
            check_object_path(path.parent, sources, trial, sources / "freeze-summary.json", trial / "manifest.json")
            frozen = read(sources / "freeze-summary.json")
            packet = read(path)
            if packet_hash is not None:
                require(hashed(packet_hash) == digest(packet), "READY_PACKET_CHANGED")
            if number is None:
                checked = self.shadow.compare(plan, frozen, packet, trial=trial)
                if model_preview:
                    from app.services.fund_f04_archive import size
                    from app.services.fund_stage5_preview import preview

                    proof = path.with_name("comparison-check.json")
                    check_object_path(path.parent, proof)
                    require(proof.stat().st_size <= 16384, "READY_PROOF_SIZE")
                    audit = read(proof)
                    view = preview(packet, trial_checked=True)
                    require(audit["version"] == "T17_V2" and audit["packet_hash"] == digest(packet)
                            and audit["equivalence"] == checked["equivalence"] and audit["trial_checked"] is True
                            and audit["preview_hash"] == digest(view) and audit["preview_bytes"] == size(view) <= LIMIT
                            and audit["decision"] == view["decision"], "READY_PREVIEW_CHANGED")
                    return view
                return packet
            return self.shadow.expand(plan, frozen, packet, number, reason, offset=offset, length=length,
                                      trial=trial)
