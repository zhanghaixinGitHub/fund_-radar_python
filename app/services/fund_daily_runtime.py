"""每日续办的真实服务适配；配置凭据只在内存，正式归档和只读回查使用既有边界。"""

import json
import subprocess
import sys
from pathlib import Path

import httpx

from app.core.config import get_settings
from app.services.direction_1d_protocol import digest
from app.services.direction_1d_protocol import window as close_window
from app.services.fund_daily_budget import assert_daily_budget
from app.services.fund_daily_prediction import TERMINAL, supplement_run_id
from app.services.fund_exposure_common import now, read
from app.services.fund_materials_store import versioned_save
from app.services.fund_workflow_materials import registered_materials, workflow_root
from app.services.prediction_window_v2 import is_midnight, window

PROJECT = Path(__file__).resolve().parents[2]


class LocalDailyBackend:
    """逐基金补件与正式结果读回；旧运行可查询已登记的同步作业。"""

    def __init__(self, directory, core=Path(r"D:\Project-FullStack\workSpace01\02-java"), *,
                 top_holdings=False, single_fund=None, preparation=None):
        self.preparation = preparation
        self.directory, self.core = Path(directory), core
        self.active_block_file = None
        self.top_holdings = top_holdings
        self.single_fund = single_fund
        self.scope_selection = None
        self.settings = get_settings()
        self.client = httpx.Client(
            timeout=httpx.Timeout(25, connect=5),
            trust_env=False,
            headers={"X-Service-Token": self.settings.ai_service_token.get_secret_value()},
        )
        self.base = "http://127.0.0.1:8000/internal/v1/funds/sync-jobs"

    def close(self):
        if getattr(self, "_owns_preparation", False):
            self.preparation.close()
        self.client.close()
        if hasattr(self, "collector"):
            self.collector.close()

    def one_day_outcomes(self, *, all_archived=False):
        from app.services.fund_daily_outcomes import reconcile
        from app.services.prediction_natural_month import reconcile_due_endpoints

        if getattr(self, "scope_selection", None) and not all_archived:
            # Java 的旧一日到期入口面向全持仓。缩小范围后保留旧待办，避免该接口处理第十一名以后。
            result = {"status": "DEFERRED_OWNER_WIDE", "scope": self.scope}
            versioned_save(self.directory / "one-day-outcomes.json", result)
        else:
            result = reconcile(self, all_archived=all_archived)
        result["natural_month_endpoints"] = reconcile_due_endpoints(self)
        versioned_save(self.directory / "natural-month-endpoints-summary.json", result["natural_month_endpoints"])
        return result

    def prediction_outcomes(self, scope):
        from app.services.prediction_generation import verify_all_outcomes

        summary = verify_all_outcomes(progress_reporter=lambda *args: None, fund_codes=scope)
        result = {
            "status": "PARTIAL_SUCCESS" if any(summary[k] for k in ("pending", "failed", "remaining")) else "SUCCEEDED",
            "summary": summary, "scope": list(scope),
        }
        versioned_save(self.directory / "prediction-outcomes.json", result)
        return result

    def one_day_outcome_status(self):
        if getattr(self, "scope_selection", None):
            return None
        return self.get(
            self.settings.core_service_base_url
            + f"/internal/v1/direction-1d/sync/users/{self.owner}/outcomes/status?dueBefore={now().date()}"
        )

    def repair_handoffs(self, scope):
        from app.services.fund_workflow_materials import refresh_changed_handoff

        rows = []
        for code in scope:
            try:
                rows.append(refresh_changed_handoff(code))
            except Exception as error:
                rows.append(
                    {"fund_code": code, "status": "FAILED", "failure": type(error).__name__ + ":" + str(error)[:180]}
                )
        versioned_save(self.directory / "handoff-recovery.json", rows)
        return rows

    def prepare_monthly(self, scope):
        from app.services.fund_rating_monthly import prepare_monthly

        return prepare_monthly(scope, self.directory)

    def refresh_scheduled_market(self, scope):
        if getattr(self, "preparation", None) is not None:
            return self.preparation.prepare_market(scope, self.directory)

        from datetime import timedelta

        from app.services.simulation_market import read_market, refresh_market, validate_registered_codes

        checked_at = now()
        codes = validate_registered_codes(tuple(scope))
        assert_daily_budget(self.directory, now())
        refresh_market(codes)
        items = []
        for code in codes:
            market = read_market(code, checked_at.date() - timedelta(days=14), checked_at.date())
            nav_dates = sorted(nav.nav_date for nav in market.navs) if market else []
            dividend_at = market.dividends_verified_at if market else None
            items.append({
                "fund_code": code,
                "status": market.refresh_status if market else "NOT_FOUND",
                "source": market.source if market else None,
                "latest_nav_date": nav_dates[-1].isoformat() if nav_dates else None,
                "dividends_verified_at": dividend_at.isoformat() if dividend_at else None,
                "read_back_at": now().isoformat(),
                "nav_dates": [value.isoformat() for value in nav_dates],
                "message": market.refresh_message if market else "未找到基金。",
            })
        result = {
            "checked_at": checked_at.isoformat(),
            "scope": list(codes),
            "status": "SUCCEEDED" if all(item["status"] == "SUCCEEDED" for item in items) else "PARTIAL_SUCCESS",
            "items": items,
        }
        assert_daily_budget(self.directory, now())
        versioned_save(self.directory / "simulation-market-refresh.json", result)
        return result

    def nav_input_hash(self, code):
        if is_midnight(self.window):
            return None
        from app.services.fund_prediction_nav_identity import current_prediction_nav_identity

        return current_prediction_nav_identity(code, self.window["base_nav_date"])

    def refresh_nav(self, code, output, current_window):
        from app.services.fund_daily_nav import refresh_missing_nav

        if not hasattr(self, "nav_refreshes"):
            self.nav_refreshes = {}
        if code not in self.nav_refreshes:
            self.nav_refreshes[code] = refresh_missing_nav(
                code, current_window["base_nav_date"], Path(output) / "base-nav-refresh"
            )
        return self.nav_refreshes[code]

    def _notice_failures_reviewed(self, news, notice):
        """转载失败时，只接受本轮逐件核过的管理人原件和无评分影响的结论。"""
        from urllib.parse import urlsplit

        from app.services.fund_daily_originals import LIMIT, RECEIPTS
        from app.services.original_downloads import lookup_original, read_original_receipt

        if news.get("status") != "PARTIAL_SUCCESS" or not notice:
            return False
        errors = news.get("errors") or []
        observations = notice.get("observations")
        if not isinstance(observations, dict):
            return False
        verified = observations.get("verified_notice_originals")
        if not isinstance(verified, dict) or not errors or {row.get("article_id") for row in errors} != set(verified):
            return False
        for article, review in verified.items():
            if not article or not isinstance(review, dict) or review.get("decision") != "NO_RATING_IMPACT":
                return False
            try:
                request = review["request_hash"]
                kind = review.get("kind", "pdf")
                if kind == "html":
                    # 华夏渠道提示仅以官方网页发布，需以公告地址读回同一份已登记原件。
                    url = review["url"]
                    parsed = urlsplit(url)
                    if (parsed.scheme, parsed.netloc) != ("https", "www.chinaamc.com"):
                        return False
                    found = lookup_original(url, kind, LIMIT)
                    if found is None or found[1]["request_hash"] != request:
                        return False
                    _, original = found
                elif kind == "pdf":
                    _, original = read_original_receipt(request, kind, LIMIT)
                else:
                    return False
                registered = read(self.directory / RECEIPTS / (request + ".json"))
                if not (
                    original["sha256"] == review["sha256"]
                    and all(original[key] == registered[key] for key in ("sha256", "file", "byte_count"))
                ):
                    return False
            except (FileNotFoundError, KeyError, TypeError, ValueError):
                return False
        return True

    def _rating_notice_current(self, code, news, notice, state):
        """本轮已独立查变的同版公告，按当日实际核验范围判断，不改存档日期。"""
        at = now()
        if code != "008888" or not (notice or {}).get("auto_receipt"):
            return news.get("coverage", {}).get("end", "") >= str(at.date())

        from app.services.fund_008888_auto_receipts import FIRST, MARKER
        from app.services.fund_daily_scope import single_run_name
        from app.services.fund_f03_preparation import scope_of
        from app.services.fund_ready_notices import coverage

        # 隔离演练、旧批次和未绑定的目录都不能提供正式评分的查变凭据。
        if (not state or not state.get(MARKER) or str(at.date()) < FIRST
                or self.directory != PROJECT / ".local-runs" / single_run_name(at, code)
                or state.get("scheduled_market_refresh", {}).get("formal") is False
                or not isinstance(news.get("candidate_events"), list)):
            return False
        scope = scope_of(state)
        if (scope.fund_code != code or scope.cutoff[:10] != str(at.date())
                or getattr(self.preparation, "scope", None) != scope):
            return False
        # 与预测共用逐份原文、目录及回执复验。事项是否影响评分仍由 pending_events 独立决定。
        proof = coverage(scope, notice, directory=self.directory)
        return bool(proof and proof.get("catalog_basis") == "CURRENT_RESPONSE_MATCHED_ARCHIVE"
                    and proof["coverage"]["end"] == str(at.date())
                    and read(workflow_root() / "news/funds" / (code + ".json")) == news)

    def advice(self, state, final):
        from datetime import date, datetime, timedelta

        from app.services.fund_daily_advice import generate_advice
        from app.services.fund_rating_pipeline import _period_covered

        target_month = now().date().replace(day=1) - timedelta(days=1)
        ratings = {r.get("fundCode"): r for r in state.get("ratings", {}).get("readback", [])}
        dependencies, dated_predictions = {}, set()
        for fund in final["funds"]:
            code, pending = fund["fund_code"], []
            periods = fund.get("horizons", [])
            if len(periods) == 4 and all(p.get("counts_as_dated_forecast") for p in periods):
                dated_predictions.add(code)
            for period in periods:
                if period.get("data_blocked"):
                    pending.append({"step": "PREDICTION_INPUT", "horizon": period.get("horizon"),
                                    "status": "BLOCKED", "reasons": period.get("source_reasons", [])})
                if not period.get("review_complete", period.get("status") == "SAVED_AND_READ_BACK"):
                    pending.append({"step": "PREDICTION", "horizon": period.get("horizon"), "status": period["status"]})
            rating = ratings.get(code, {})
            as_of = rating.get("asOfDate")
            bundle = getattr(self, "rating_bundles", {}).get(code, {})
            if not as_of or not _period_covered(bundle, date.fromisoformat(as_of), target_month):
                pending.append({"step": "MONTHLY_RATING", "required_month": str(target_month)[:7], "as_of": as_of})
            if rating.get("status") != "SCORED":
                pending.append({"step": "COMPLETE_RATING", "status": rating.get("status", "UNAVAILABLE")})
            dependencies[code] = pending
        execution = None
        estimate = False
        if getattr(self, "preparation", None) is not None:
            execution = self.preparation.execution(state)
            if execution["status"] == "ESTIMATED":
                from app.services.fund_008888_research_estimate import validate
                from app.services.fund_f03_preparation import scope_of

                scope = scope_of(state)
                validate(execution, digest(scope.keys()), scope.fund_code, datetime.fromisoformat(scope.cutoff))
                estimate = True
            elif execution["status"] != "VERIFIED":
                dependencies[execution["code"]].append({"step": "EXECUTION_CONDITIONS", "status": "PENDING"})
        receipt = generate_advice(self, state["scope"], dependencies, **({"alipay_estimate": True} if estimate else {}))
        if execution is not None:
            receipt["f03_execution"] = dict(execution, receipt_hash=digest(execution))
            if estimate and receipt.get("reports_read_back"):
                from app.services.fund_008888_research_estimate import verify_current

                verify_current(self.directory, state, receipt["f03_execution"])
        for item in receipt["items"]:
            item["checklist_current_predictions"] = item["read_back"] and item["fund_code"] in dated_predictions
        return receipt

    def ratings(self, terminal, state=None):
        """资料终态后执行持仓月评；公告和持仓检查没有真实回执时保持待办。"""
        # 再取一次本人持仓，避免同步期间已清仓的基金仍被新发布。
        from datetime import date, timedelta

        from sqlalchemy.orm import Session

        from app.commands.fund_prediction_followthrough import owner_scope
        from app.db.session import get_nav_preview_engine
        from app.services.fund_market_preparation import market_scope
        from app.services.fund_market_workflow import MarketSyncWorkflow
        from app.services.fund_rating_pipeline import _period_covered, current_inputs

        codes = set(owner_scope(self.settings, self.owner))
        if state is not None:
            codes.intersection_update(state["scope"])
        with Session(get_nav_preview_engine()) as session:
            current = current_inputs(session, sorted(codes))
        self.rating_bundles = {
            code: next(m["bundle"] for m in row["input_snapshot"]["members"] if m["fund_code"] == code)
            for code, row in current.items()
        }
        catalog = market_scope()
        if not codes <= {row["fund_code"] for row in catalog}:
            raise ValueError("RATING_HOLDING_NOT_IN_ACTIVE_CATALOG")
        if not codes:
            return {"status": "SUCCEEDED", "scope": [], "reason": "EMPTY_HOLDINGS", "readback": []}
        workflow = MarketSyncWorkflow(scope_provider=lambda: [r for r in catalog if r["fund_code"] in codes])
        try:
            checked_notices = {}
            for child in terminal.get("children", ()):
                items = (child.get("result_summary") or {}).get("items", [])
                if child["job_type"] == "FUND_NEWS":
                    workflow.news_results = {r["fund_code"]: r for r in items if r["fund_code"] in codes}
                elif child["job_type"] == "FUND_MATERIALS":
                    workflow.material_results = {r["fund_code"]: r for r in items if r["fund_code"] in codes}
            if state is not None:
                from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS

                for code in codes:
                    path = self.directory / "supplement-funds" / (code + ".json")
                    receipt = read(path) if path.is_file() else {}
                    if (receipt.get("job_id") != supplement_run_id(state)
                            or receipt.get("fund_code") != code or receipt.get("window") != state["window"]
                            or receipt.get("day") != state["checked_at"][:10]):
                        continue
                    verified_fields = {
                        row["field"]: row for row in receipt["items"]
                        if row.get("required_date") == state["window"]["base_nav_date"]
                        and row.get("status") in VERIFIED_SOURCE_RESULTS and row.get("evidence_ref")
                    }
                    if "MATERIALS" in verified_fields:
                        workflow.material_results[code] = {"status": "SUCCEEDED", "gaps": []}
                    if "NOTICES" in verified_fields:
                        checked_notices[code] = verified_fields["NOTICES"]
            from app.services.fund_market_review import pending_events

            # 同步中心的精简摘要不含事项正文；必须读取原公告台账，不能把字段缺失当作无事项。
            for code in codes:
                path = workflow_root() / "news/funds" / (code + ".json")
                news = read(path) if path.exists() else {}
                item = workflow.news_results.setdefault(code, {"status": "FAILED"})
                # 原子任务失败后可能已由本轮逐篇核验补办成功；以今日真实台账为准，
                # 旧子任务的失败回执保留，但不能继续遮蔽已完成的补办。
                item["status"] = (
                    "SUCCEEDED"
                    if (news.get("status") == "SUCCEEDED"
                        or self._notice_failures_reviewed(news, checked_notices.get(code)))
                    and news.get("catalog_complete")
                    and self._rating_notice_current(code, news, checked_notices.get(code), state)
                    and (state is None or code in checked_notices)
                    else "FAILED"
                )
                item["candidate_events"] = pending_events(news.get("candidate_events", []))
            assert_daily_budget(self.directory, now())
            result = workflow.ratings(lambda *args: None)
            # 正式查询独立读回；不得把更新器返回值当作列表已显示。
            result["scope"] = sorted(codes)
            result["readback"] = [
                self.get(f"http://127.0.0.1:8000/internal/v1/funds/{code}/rating") for code in sorted(codes)
            ]
            # 更新器可能刚发布了新期，建议门控必须配对新输入，不能拿发布前的包核新日期。
            with Session(get_nav_preview_engine()) as session:
                current = current_inputs(session, sorted(codes))
            self.rating_bundles = {
                code: next(m["bundle"] for m in row["input_snapshot"]["members"] if m["fund_code"] == code)
                for code, row in current.items()
            }
            checklist_day = now().date()
            month_end = checklist_day.replace(day=1) - timedelta(days=1)
            result["checklist_day"] = checklist_day.isoformat()
            result["checklist_month_covered"] = [
                row["fundCode"] for row in result["readback"]
                if row.get("asOfDate") and row["fundCode"] in self.rating_bundles
                and _period_covered(
                    self.rating_bundles[row["fundCode"]], date.fromisoformat(row["asOfDate"]), month_end,
                )
            ]
            return result
        finally:
            workflow.close()

    def get(self, url):
        response = self.client.get(url)
        response.raise_for_status()
        return response.json()

    def context(self):
        from app.commands.fund_prediction_followthrough import owner_scope
        from app.services.fund_daily_scope import (
            SINGLE_HOLDING,
            SINGLE_RUN_NAME,
            existing_scope,
            select_single_holding,
            select_top_holdings,
            selected_codes,
        )

        self.owner = json.loads((PROJECT / ".local-runs/automation-owner/account.json").read_text(encoding="utf-8"))[
            "owner_user_id"
        ]
        for url in (
            "http://127.0.0.1:8000/internal/v1/health",
            self.settings.core_service_base_url + "/actuator/health",
        ):
            self.get(url)
        scope = owner_scope(self.settings, self.owner)
        state_path = self.directory / "run.json"
        scoped_run = SINGLE_RUN_NAME.fullmatch(self.directory.name)
        fund_code = scoped_run[1] if scoped_run else None
        requested = getattr(self, "single_fund", None)
        if requested and fund_code and requested != fund_code:
            raise ValueError("DAILY_SINGLE_HOLDING_DIRECTORY_MISMATCH")
        if state_path.is_file():
            state = read(state_path)
            self.scope_selection = state.get("scope_selection")
            requested_code = requested or fund_code
            if requested_code and (not self.scope_selection or self.scope_selection.get("policy") != SINGLE_HOLDING
                                   or self.scope_selection.get("fund_code") != requested_code):
                raise ValueError("DAILY_SINGLE_HOLDING_DIRECTORY_MISMATCH")
            if self.scope_selection:
                scope = existing_scope(state, self.owner, scope)
            elif self.top_holdings:
                raise ValueError("DAILY_TOP_HOLDINGS_REQUIRES_NEW_RUN")
        elif fund_code:
            if requested != fund_code:
                raise ValueError("DAILY_SINGLE_HOLDING_INITIALIZATION_REQUIRED")
            self.scope_selection = select_single_holding(fund_code, scope)
            scope = selected_codes(self.scope_selection)
        elif requested:
            self.scope_selection = select_single_holding(requested, scope)
            scope = selected_codes(self.scope_selection)
        elif self.top_holdings:
            self.scope_selection = select_top_holdings(self.owner, scope)
            scope = selected_codes(self.scope_selection)
        self.scope = scope
        # 一个运行分页读取一次正式档案；新保存后只刷新受影响基金，避免逐周期N+1。
        from app.commands.fund_prediction_followthrough import saved_records
        from app.services.fund_daily_prediction_v2 import adoption

        clock = now()
        self.window = window(clock) if adoption() is not None else close_window(clock)
        records = saved_records(self.owner, scope, self.window["target_nav_date"], self.core / ".env")
        self.records = self.rerun_records(records)
        return clock.isoformat(), self.owner, scope, self.window

    def rerun_records(self, records):
        from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

        marker_path = self.directory / INDEPENDENT_RERUN_TICKET
        if not marker_path.is_file():
            return records
        marker = read(marker_path)
        if (marker.get("mode") != "AUTHORIZED_INDEPENDENT_RERUN"
                or Path(marker.get("run_dir", "")).resolve() != self.directory.resolve()):
            raise ValueError("DAILY_RERUN_BUDGET_BINDING_INVALID")
        source = Path(marker["source_run_dir"])
        receipt_path = source / "fund-business" / marker["fund_code"] / "business-status.json"
        original_receipt = read(receipt_path) if receipt_path.is_file() else {}
        original_releases = {
            str(record_id).split(":", 1)[0]
            for row in original_receipt.get("periods", []) for record_id in row.get("record_ids", [])
        }
        return [
            row for row in records
            if str(row.get("release_id") or row.get("releaseId") or row.get("id", "")).split(":", 1)[0]
            not in original_releases
        ]

    def guard(self, output, blocked_file):
        self.blocked_file = blocked_file
        self.active_block_file = self.current_blocks(blocked_file) if blocked_file else None
        command = [
            sys.executable,
            "-X",
            "utf8",
            "-B",
            "-m",
            "app.commands.fund_prediction_followthrough",
            "--output",
            str(output),
            "--core-env",
            str(self.core / ".env"),
        ]
        if self.active_block_file:
            command += ["--blocked-file", str(self.active_block_file)]
        if getattr(self, "scope_selection", None):
            for code in self.scope:
                command += ["--fund-code", code]
            if not self.scope:
                return {"status": "EMPTY_HOLDINGS", "scope": [], "owner_user_id": self.owner, "window": self.window}
        # 收尾会逐份核对本人多个周期的原结果、正文和完整输入快照。现场52份
        # 结果已因120秒旧上限被提前中断；仍有界等待五分钟，不跳过任何读回，
        # 超限继续保留失败，绝不将旧守卫或已导入记录当作完成。
        result = subprocess.run(command, cwd=PROJECT, capture_output=True, text=True, encoding="utf-8", timeout=300)
        if result.returncode not in {0, 2} or not output.exists():
            raise RuntimeError("FOLLOWTHROUGH_EXECUTION_FAILED:" + result.stderr[-500:])
        return read(output)

    def current_blocks(self, path):
        """外部失败只绑定首次登记时的真实资料版本；资料变更后自动重新打开行动。

        原回执和失败原件始终保留；本方法只生成过滤视图，不改写历史外部阻断。
        字节、日期、基金、尝试时间等证据仍由完成守卫独立验证。
        """
        rows = json.loads(Path(path).read_text(encoding="utf-8"))
        ledger_path = self.directory / "external-input-bindings.json"
        bindings = read(ledger_path) if ledger_path.exists() else {}
        active, changed = [], []
        for row in rows:
            code = row["fund_code"]
            canonical = workflow_root() / "materials" / (code + ".json")
            handoff = workflow_root() / "comprehensive-inputs" / (code + ".json")
            material = read(canonical) if canonical.exists() else {}
            approval = read(handoff) if handoff.exists() else {}
            from app.services.fund_prediction_snapshot_compat import materials_input_identity

            approved = read(Path(approval["materials_path"])) if approval.get("materials_path") else None
            if approved is not None and digest(approved) != approval.get("materials_hash"):
                raise ValueError("EXTERNAL_BLOCK_INPUT_MATERIALS_CHANGED")
            context_hash = digest(
                {
                    "source": material.get("source_hash"),
                    "materials": materials_input_identity(approved) if approved is not None else None,
                    "workflow": approval.get("workflow_source_hash"),
                }
            )
            key = digest(row)
            # 本地验收早期版本按完整审计包摘要绑定；只有旧摘要与当前原包逐字一致
            # 才迁入明确的输入身份版本，不能借升级重新批准已变化的外部失败。
            legacy_hash = digest(
                {
                    "source": material.get("source_hash"),
                    "materials": approval.get("materials_hash"),
                    "workflow": approval.get("workflow_source_hash"),
                }
            )
            if (
                key in bindings
                and not bindings[key].get("identity_version")
                and bindings[key]["input_hash"] == legacy_hash
            ):
                bindings[key] = {"fund_code": code, "input_hash": context_hash, "identity_version": 2}
            if key not in bindings:
                bindings[key] = {"fund_code": code, "input_hash": context_hash, "identity_version": 2}
            if bindings[key]["input_hash"] == context_hash:
                active.append(row)
            else:
                changed.append({"fund_code": code, "horizon": row["horizon"], "reason": "INPUT_CHANGED_RETRY_REQUIRED"})
        versioned_save(ledger_path, bindings)
        versioned_save(self.directory / "reopened-external-actions.json", changed)
        filtered = self.directory / "external-block-views" / (digest(active) + ".json")
        filtered.parent.mkdir(parents=True, exist_ok=True)
        if not filtered.exists():
            with filtered.open("x", encoding="utf-8") as stream:
                json.dump(active, stream, ensure_ascii=False)
        return filtered

    def batch_status(self, batch):
        job = self.get(self.base + "/" + batch["job_id"])
        # 子任务ID来自实际状态树，不按固定12阶段或旧jobId猜测。
        from app.services.fund_exposure_common import ROOT

        state = read(ROOT.parent / "sync-center/jobs.json")
        ids = state["children"].get(job["job_id"], [])
        options = state.get("prediction_scopes", {}).get(job["job_id"], {})
        if not options.get("materials_only"):
            if batch.get("reused"):
                return {
                    "job": job,
                    "children": [],
                    "terminal": False,
                    "existing_job_finished": job["status"] in TERMINAL,
                    "waiting_original_job": True,
                }
            raise ValueError("ORIGINAL_JOB_NOT_MATERIALS_ONLY")
        children = [self.get(self.base + "/" + child) for child in ids]
        terminal = job["status"] in TERMINAL and bool(children) and all(c["status"] in TERMINAL for c in children)
        result = {
            "job": job,
            "children": children,
            "terminal": terminal,
            "prediction_outcomes": (job.get("result_summary") or {}).get("predictionOutcomes"),
        }
        outcome = result["prediction_outcomes"]
        required = {"total", "checked", "completed", "created", "pending", "failed", "remaining"}
        if outcome:
            child = next((c for c in children if c["job_id"] == outcome.get("jobId")), None)
            if (
                not child
                or child["job_type"] != "PREDICTION_OUTCOMES"
                or child["status"] != outcome.get("status")
                or not required <= set(outcome.get("summary") or {})
            ):
                result.update(prediction_outcomes=None, outcome_validation_error="OUTCOME_SUBTASK_RECEIPT_INCOMPLETE")
            elif terminal and outcome.get("summary", {}).get("pending"):
                # 常驻进程不为加载修复而重启。每日新进程复用原快照日历续核等待项，
                # 原jobId和七项计数保持原回执，续办结果单独保存并明确报告。
                from app.services.fund_prediction_outcome_recovery import recover

                try:
                    result["prediction_outcomes_recovery"] = recover(
                        self.directory / "prediction-outcomes-recovery.json", outcome, child
                    )
                except Exception as error:
                    # 旧结果核对与新的独立预测隔离，保留具体失败，绝不默认零条成功。
                    result["prediction_outcomes_recovery"] = {
                        "status": "FAILED",
                        "failure": type(error).__name__ + ":" + str(error)[:400],
                    }
                    versioned_save(
                        self.directory / "prediction-outcomes-recovery-failure.json",
                        result["prediction_outcomes_recovery"],
                    )
        for child in children:
            if child.get("error_code"):
                path = self.directory / "first-failures" / (child["job_id"] + ".json")
                if not path.exists():
                    versioned_save(path, child)
        return result

    def recover_materials(self, code, output, current_window, *, missing_fields=None):
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            from app.services.fund_prediction_recovery import recover

            # 第二版改变的是审阅与发布规则，不能绕过原件补充。恢复器只生成
            # 未批准候选；取得新资料后仍须真实审阅，不能沿用旧批准直接发布。
            if not hasattr(self, "collector"):
                from app.services.market_company_materials import MarketCompanyCollector

                self.collector = MarketCompanyCollector(workflow_root())
            recovered = recover(code, output, current_window, collector=self.collector, missing_fields=missing_fields)
            if recovered.get("materials_path"):
                from app.services.fund_workflow_materials import inspect_materials

                # 获取新行情后旧交接摘要必然失效。登记本次未批准候选，令
                # 第二版能冻结真实新期资料；inspect只核原件和缺口，不批准方向。
                inspected = inspect_materials(code, recovered["materials_path"])
                recovered = {**recovered, "material_inspection": inspected}
            return {
                **recovered,
                "analysis_version": "COMPREHENSIVE_REVIEW_V2",
                "next_action": (
                    "读取本次 supplement.json 和候选原文；按第二版完成 prepare/evaluate 后发布，不能只核验旧结果。"
                ),
            }

        from app.services.fund_prediction_recovery import recover

        # 同一输入版本已复核且守卫无资料行动时，无须重复采集或改写批准时间。
        if missing_fields is None:
            report = read(self.directory / "followthrough.json")
            fund = next((f for f in report["funds"] if f["fund_code"] == code), None)
            if fund and not fund["actions"]:
                return {"status": "CURRENT_MATERIALS_VERIFIED"}
        if not hasattr(self, "collector"):
            from app.services.market_company_materials import MarketCompanyCollector

            self.collector = MarketCompanyCollector(workflow_root())
        return recover(code, output, current_window, collector=self.collector, missing_fields=missing_fields)

    def save_profiles(self, scope):
        from app.db.session import get_engine
        from app.repositories.direction_1d import profiles
        from app.services.fund_daily_profiles import save_profiles

        with get_engine().connect() as connection:
            rows = profiles(connection, scope) if scope else []
        if {row["fund_code"] for row in rows} != set(scope):
            raise ValueError("DAILY_HOLDING_PROFILE_MISSING")
        return save_profiles(self.directory, rows, window=self.window)

    def connect_research(self, state):
        from app.services.fund_ready_runtime import connect

        if getattr(self, "preparation", None) is None:
            self.preparation = connect(self, state)
            self._owns_preparation = self.preparation is not None
        return self.preparation

    def supplements(self, state, profiles):
        from app.services.fund_daily_supplements import DailySupplements

        self.connect_research(state)
        return DailySupplements(self.directory, state, profiles, preparation=getattr(self, "preparation", None))

    def approve(self, code, review):
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            raise ValueError("V2_STRICT_REVIEWED_TRIAL_REFERENCE_REQUIRED")

        from app.services.fund_market_review import approve_comprehensive, record_prediction_event_review
        from app.services.fund_news_identity import record_applicability_review

        # 所有文字证据由当前聊天提交，逐字匹配仍由原入口负责；不能从关键词自动批准。
        identities = review.get("notice_identity_reviews", [])
        for row in identities:
            record_applicability_review(
                code,
                row["entry"],
                row["source"],
                row["catalog_source"],
                row["scope"],
                row["note"],
                row["quotes"],
                root=workflow_root() / "news",
                identity_proof=row.get("identity_proof"),
                manager_anchor=row.get("manager_anchor"),
                product_name=row.get("product_name"),
            )
        if identities:
            from app.services.fund_market_news import refresh_material_news_link
            from app.services.fund_market_preparation import MarketFundPreparation

            preparation = MarketFundPreparation()
            try:
                result = preparation.sync_news(code)
            finally:
                preparation.close()
            if result["status"] != "SUCCEEDED":
                raise ValueError("NOTICE_RECOVERY_STILL_INCOMPLETE")
            refresh_material_news_link(code)
        for row in review.get("prediction_event_reviews", []):
            record_prediction_event_review(code, row["article_id"], row["source_hash"], row["note"], row["quotes"])
        if review.get("materials_path"):
            # 新原件已取得时，显式选择的旧资料路径也必须包含该原件。
            # 防止“恢复器发现新半年报、用途审阅却批准旧季报包”的衔接遗漏；
            # 这里只核本基金本轮原文摘要，不自动批准、不替用户形成方向。
            folder = self.directory / "funds" / code / "companies"
            discoveries = [read(p) for p in folder.glob("*.JP/jp-financials/latest.json")]
            required = {r["raw_sha256"] for r in discoveries if r.get("status") == "ORIGINAL_PARSED_READING_REQUIRED"}
            if required:
                selected = read(Path(review["materials_path"]))
                available = {d.get("raw_sha256") for d in selected.get("documents", [])}
                if not required <= available:
                    raise ValueError("CURRENT_JP_FINANCIAL_ORIGINAL_NOT_IN_REVIEWED_MATERIALS")
            return approve_comprehensive(
                code,
                review["note"],
                materials_path=Path(review["materials_path"]),
                resolutions=review.get("resolutions", []),
            )
        return {"fund_code": code, "notice_reviews_applied": len(identities)}

    def periods(self, code, current_window):
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            from app.services.fund_prediction_snapshot_compat import materials_input_identity

            handoff = registered_materials(code, at=now())
            material = read(Path(handoff["materials_path"])) if handoff else None
            if not hasattr(self, "materials_input_hashes"):
                self.materials_input_hashes = {}
            identity = materials_input_identity(material) if material else None
            self.materials_input_hashes[code] = identity
            # 这里只允许进入审阅队列；旧版缺口清单不代替第二版逐周期判断。
            ready = bool(handoff)
            checked = v2.verify_outputs(
                code, current_window, self.records, materials_input_hash=identity, materials_ready=ready,
                nav_input_hash=self.nav_input_hash(code),
            )
            return [
                {**row, "status": "READY" if row["status"] == "ACTION_REQUIRED" and ready else row["status"]}
                for row in checked["horizons"]
            ]

        from app.commands.fund_prediction_followthrough import horizon_dates
        from app.services.fund_information_snapshot import prepare
        from app.services.fund_materials import snapshot
        from app.services.fund_prediction_followthrough import HORIZONS, recovery_actions, verify_outputs

        handoff = registered_materials(code, at=now())
        material = read(Path(handoff["materials_path"])) if handoff else None
        from app.services.fund_prediction_snapshot_compat import materials_input_identity

        if not hasattr(self, "materials_input_hashes"):
            self.materials_input_hashes = {}
        self.materials_input_hashes[code] = materials_input_identity(material) if material else None
        news = read(workflow_root() / "news/funds" / (code + ".json"))
        reports = [r for r in (snapshot(code) or {}).get("reports", []) if r["publishedDate"] <= str(now().date())]
        latest = max(reports, key=lambda r: (r["endDate"], r["publishedDate"])) if reports else None
        actions = recovery_actions(
            code,
            latest,
            material,
            news,
            handoff,
            current_window["base_nav_date"],
            str(now().date()),
            target_reports={
                target: max(
                    (snapshot(target) or {}).get("reports", []),
                    key=lambda r: (r["endDate"], r["publishedDate"]),
                    default=None,
                )
                for target in (material or {}).get("exposure_chain", [code])[1:]
            },
        )
        dates = {}
        if handoff and handoff.get("reviewed") and not handoff.get("gaps"):
            dates, calendar_actions, _ = horizon_dates(prepare(now(), code, handoff["materials_path"]), code, now())
            actions += calendar_actions
        exceptions = (
            json.loads(Path(self.active_block_file).read_text(encoding="utf-8")) if self.active_block_file else []
        )
        checked = verify_outputs(code, current_window, dates, [], actions, exceptions)
        if not hasattr(self, "period_dates"):
            self.period_dates = {}
        self.period_dates[code] = dates
        return [
            {
                "horizon": h,
                "status": "EXTERNAL_BLOCKED"
                if row["status"] == "EXTERNAL_BLOCKED"
                else "ACTION_REQUIRED"
                if any(not a.get("horizon") or a["horizon"] == h for a in actions)
                else "READY",
                "reason": row.get("reason"),
                "actions": [a for a in actions if not a.get("horizon") or a["horizon"] == h],
            }
            for h, row in zip(HORIZONS, checked["horizons"], strict=True)
        ]

    def read_back(self, code, horizon, current_window):
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            result = v2.verify_outputs(
                code, current_window, self.records, materials_input_hash=self.materials_input_hashes.get(code),
                nav_input_hash=self.nav_input_hash(code),
            )
            return any(
                row["horizon"] == horizon
                and row["status"] in {"SAVED_AND_READ_BACK", "CONDITIONAL_SAVED", "ESTIMATED_SAVED",
                                      "REVIEWED_ABSTAIN"}
                for row in result["horizons"]
            )

        records = self.records
        expected = getattr(self, "period_dates", {}).get(code, {}).get(horizon) or {}
        end_date = current_window["target_nav_date"] if horizon == "T1" else expected.get("endDate")
        return bool(end_date) and any(
            r["fund_code"] == code
            and r["horizon"] == horizon
            and r["base_date"] == current_window["base_nav_date"]
            and r["end_date"] == end_date
            and r["owner_verified"]
            and r.get("snapshot_verified") is True
            and r.get("materials_input_hash") == self.materials_input_hashes.get(code)
            for r in records
        )

    def freeze(self, code, horizon, folder):
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            handoff = registered_materials(code, at=now())
            if not handoff:
                raise ValueError("V2_CURRENT_MATERIALS_REQUIRED")
            # 零点窗口按已见证据版本重审。旧窗口仍把正式基准净值版本纳入身份。
            nav_hash = self.nav_input_hash(code)
            assert_daily_budget(self.directory, now())
            packet = v2.freeze_request(folder, self.owner, code, horizon, self.window, handoff, nav_input_hash=nav_hash)
            from app.services.fund_daily_review import prepare_daily_review

            assert_daily_budget(self.directory, now())
            if getattr(self, "preparation", None) is not None:
                if hasattr(self.preparation, "prepare_review"):
                    return self.preparation.prepare_review(code, packet)
                return prepare_daily_review(self.directory, packet, research=self.preparation.review_plan(code),
                                            shadow=getattr(self.preparation, "shadow", None))
            return prepare_daily_review(self.directory, packet)

        from app.services import comprehensive_multi_prediction as multi
        from app.services.fund_codex_analysis import freeze_packet

        handoff = registered_materials(code, at=now())
        if not handoff or not handoff.get("reviewed") or handoff.get("gaps"):
            raise ValueError("CURRENT_MATERIALS_REVIEW_REQUIRED")
        path = folder / "input.json"
        if path.exists():
            packet = read(path)
            data = packet["input"] if horizon == "T1" else packet["input"]["data"]
            if data["fund_code"] != code or data["window"]["target_nav_date"] != self.window["target_nav_date"]:
                raise ValueError("FROZEN_IDENTITY_OR_WINDOW_CHANGED")
            if data.get("materials_path") == handoff["materials_path"]:
                return {"path": str(path), "directory": str(folder), "input_hash": packet["input_hash"]}
            # 新资料追加新冻结版本；旧原文、旧输入与旧失败审阅保持原样。
            folder = folder / "versions" / handoff["materials_hash"]
            path = folder / "input.json"
            if path.exists():
                packet = read(path)
                return {"path": str(path), "directory": str(folder), "input_hash": packet["input_hash"]}
        assert_daily_budget(self.directory, now())
        result = (
            freeze_packet(folder, code, Path(handoff["materials_path"]))
            if horizon == "T1"
            else multi.freeze_packet(folder, code, horizon, Path(handoff["materials_path"]))
        )
        return {"path": str(path), "directory": str(folder), **result}

    def import_and_archive(self, code, horizon, folder, owner, current_window):
        from app.commands.fund_prediction_followthrough import owner_scope
        from app.services import fund_daily_prediction_v2 as v2

        if v2.adoption() is not None:
            if code not in owner_scope(self.settings, owner):
                raise ValueError("OWNER_REMOVED_BEFORE_SAVE")
            assert_daily_budget(self.directory, now())
            receipt = v2.import_reviewed_trial(
                folder, owner, code, horizon, current_window, self.materials_input_hashes.get(code),
                daily_directory=self.directory,
            )
            self.records = [r for r in self.records if r["fund_code"] != code] + v2.saved_records(
                owner, [code], current_window["target_nav_date"]
            )
            return receipt

        from app.services import comprehensive_multi_prediction as multi
        from app.services.fund_codex_analysis import import_review
        from app.services.fund_daily_owner_archive import archive_multi

        if code not in owner_scope(self.settings, owner):
            raise ValueError("OWNER_REMOVED_BEFORE_SAVE")
        assert_daily_budget(self.directory, now())
        receipt_path = folder / "import-receipt.json"
        if receipt_path.exists():
            receipt = read(receipt_path)
        else:
            receipt = (
                import_review(folder / "input.json", folder / "review.json")
                if horizon == "T1"
                else multi.import_review(folder / "input.json", folder / "review.json")
            )
            assert_daily_budget(self.directory, now())
            versioned_save(receipt_path, receipt)
        assert_daily_budget(self.directory, now())
        if horizon == "T1":
            archived = self.archive_one_day(code, owner, current_window["target_nav_date"], folder)
        else:
            archived = archive_multi(
                self.core, self.settings, owner, code, receipt["prediction_id"], current_window["target_nav_date"]
            )
        assert_daily_budget(self.directory, now())
        versioned_save(folder / "owner-archive.json", archived)
        from app.commands.fund_prediction_followthrough import saved_records

        self.records = [r for r in self.records if r["fund_code"] != code] + saved_records(
            owner, [code], current_window["target_nav_date"], self.core / ".env"
        )
        return receipt

    def archive_one_day(self, code, owner, target, folder):
        """沿本人既有幂等入口归档；时钟新鲜度拒绝只重试一次，不放宽校验。

        本轮实际出现过 CLOCK_SKEW：繁忙时状态响应到达Java已超出其原容差。
        重新请求取得服务端当前状态即可恢复。其他400、权限和身份拒绝不重试，
        首个拒绝单独保留，重试仍绑定同一本人、基金和目标，不创建另一预测。
        """
        for attempt in range(2):
            response = self.client.post(
                self.settings.core_service_base_url + "/internal/v1/direction-1d/sync/" + code,
                json={"targetNavDate": target, "ownerUserId": owner},
            )
            try:
                body = response.json()
            except ValueError:
                body = None
            clock_rejected = (
                response.status_code == 400
                and isinstance(body, dict)
                and any(body.get(key) == "CLOCK_SKEW" for key in ("code", "message", "reason", "error"))
            )
            if clock_rejected and attempt == 0:
                # 不保存未经筛选的完整服务响应，避免异常字段携带凭据或个人信息。
                versioned_save(
                    folder / "owner-archive-first-failure.json",
                    {
                        "at": now().isoformat(),
                        "fund_code": code,
                        "target_date": target,
                        "owner_user_id": owner,
                        "status": 400,
                        "reason": "CLOCK_SKEW",
                    },
                )
                continue
            response.raise_for_status()
            return body
        raise RuntimeError("OWNER_ARCHIVE_RETRY_EXHAUSTED")
