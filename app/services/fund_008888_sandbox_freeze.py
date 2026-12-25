"""本次演练自己选取材料、创建四期冻结包，严格绑定当次授权，禁止借用已发布结果。"""

from datetime import datetime
from pathlib import Path

from app.services import daily_shared_inputs as shared
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import CODE
from app.services.fund_008888_sandbox_identity import BASE, bound, require
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.fund_prediction_snapshot_compat import materials_input_identity
from app.services.fund_workflow_materials import receipt_path, registered_materials
from app.services.prediction_daily_guidance import review_guidance
from app.services.prediction_review_v2 import policy_v2
from app.services.prediction_trial_v2 import checked_input, current_holdings, prepare_trial, save_once
from app.services.simulation_recovery import check_storage


def source_materials(cutoff):
    """资料库有些版本的原文存在旧目录。只按登记的正文摘要取件，独立缓存，不取旧派发和核验结果。"""
    receipt = read(receipt_path(CODE))
    version = receipt["materials_hash"]
    require(len(version) == 64 and all(c in "0123456789abcdef" for c in version), "MATERIAL_HASH")
    cache = BASE / "008888-originals" / (version + ".json")
    require(cache.resolve() == cache, "MATERIAL_CACHE")
    key = Path(receipt["materials_path"])

    def reader(path):
        # 登记的交接包可能引用共享仓中的分块。只对登记输入切回原仓只读，
        # 新的分析包和本批冻结对象仍写入隔离仓，且不能复用原仓的解包缓存。
        token = shared._disk_root.set(None)
        try:
            with shared.isolated_objects(None):
                return read(cache if path == key and cache.is_file() else path)
        finally:
            shared._disk_root.reset(token)

    handoff = registered_materials(CODE, at=cutoff, reader=reader)
    require(handoff == receipt and handoff["fund_code"] == CODE, "MATERIALS")
    data = reader(key)
    require(data["fund_code"] == CODE and digest(data) == version, "MATERIAL_VERSION")
    if not cache.exists():
        check_storage()
        save(cache, data, share_materials=False)
    require(digest(read(cache)) == version, "MATERIAL_CACHE_VERSION")
    return data


def inventory():
    current = current_holdings()
    profile, = [v for v in current["profiles"] if v["fund_code"] == CODE]
    require(CODE in current["scope"], "POSITION")
    return dict(owner_hash=current["owner_hash"], profiles=[profile], scope=[CODE])


class FreshScope:
    def __init__(self, batch, state, plan):
        self.batch = Path(batch)
        self.state = bound(self.batch, state)
        self.scope = scope_of(self.state)
        require(self.scope == plan.plan.scope and plan.plan.store.root is not None, "PLAN_IDENTITY")
        self.cutoff = datetime.fromisoformat(self.scope.cutoff)
        self.base = self.batch / "analysis" / CODE / digest(self.scope.keys())[:12]
        self.material = self.base / "materials.json"
        self.sources = self.base / "sources"
        self.trial = self.base / "trial"
        self.request = self.base / "request.json"
        require(self.base.resolve() == self.base, "ANALYSIS_PATH")

    def verify(self, directory, *, fund_code, owner_hash, window):
        require(directory == self.sources and directory.resolve() == directory
                and shared._disk_root.get() == self.batch / "objects"
                and fund_code == CODE and self.scope.owner_hash == owner_hash
                and bound(self.batch, self.state)["window"] == window, "FREEZE_BINDING")
        return self.scope.batch_id

    def stage(self):
        # 登记表仅定位同版材料正文。本次独立保存并校验散列，绝不复制任何旧派工、观点或发布。
        data = source_materials(self.cutoff)
        check_storage()
        if not self.material.exists():
            save(self.material, data, share_materials=False)
        require(digest(read(self.material)) == digest(data), "MATERIAL_READBACK")
        request = dict(format="FUND_PREDICTION_V2_DAILY_ANALYSIS_REQUEST", fund_code=CODE,
                       owner_hash=self.scope.owner_hash, batch_id=self.scope.batch_id, window=self.state["window"],
                       materials_path=str(self.material), materials_hash=digest(data),
                       materials_input_hash=materials_input_identity(data), policy_hash=digest(policy_v2()),
                       legacy_material_gaps=self._gaps(), review_guidance=review_guidance())
        save_once(self.request, request)

    def _gaps(self):
        from app.services.fund_workflow_materials import input_gaps

        # 初查也沿用同一批次的凌晨窗口，不回退到旧的一日收盘窗口。
        return input_gaps(self.snapshot(self.cutoff, CODE, self.material, planning=self.state["window"]))

    def materials(self, code, *, at):
        request = read(self.request)
        require(code == CODE and at >= self.cutoff and request["batch_id"] == self.scope.batch_id
                and request["materials_path"] == str(self.material), "MATERIAL_SCOPE")
        return dict(request, gaps=request["legacy_material_gaps"])

    def snapshot(self, at, code, path, **kwargs):
        from app.services.fund_comprehensive_materials import prepare

        require(code == CODE and path == self.material and at >= self.cutoff, "SNAPSHOT")
        # 快照资料截止时刻和本次真实冻结时刻分开。净值版本只查已有首次登记，禁止写入生产库。
        return prepare(self.cutoff, code, path, existing_only=True, **kwargs)


def freeze(batch, state, *, create, guard):
    from app.services.fund_008888_sandbox_sources import research

    guard()
    with research(batch, state) as plan:
        fresh = FreshScope(batch, state, plan)
        summary = fresh.sources / "freeze-summary.json"
        if create and not summary.exists():
            fresh.stage()
            guard()
        return _frozen(fresh, plan, create, guard)


def _frozen(fresh, plan, create, guard):
    from app.commands.fund_prediction_v2_sources import _freeze_sources
    from app.services.daily_shared_freeze import verify_saved
    from app.services.fund_f04_brief import _check_trial

    summary = fresh.sources / "freeze-summary.json"
    with shared.isolated_directory(fresh.batch / "objects"):
        if create and not summary.exists():
            _freeze_sources(fresh.sources, analysis_requests=[fresh.request], holdings_provider=inventory,
                            clock=now(), evidence_plans={CODE: plan}, sandbox=fresh)
        frozen = read(summary)
        row, = frozen["funds"]
        require(frozen["owner_hash"] == fresh.scope.owner_hash and frozen["window"] == fresh.state["window"]
                and frozen["production_publication"] is False, "FROZEN_SCOPE")
        require(frozen["frozen_count"] == frozen["source_ready_count"] == 1 and row["source_ready"]
                and row.get("evidence_manifest"), "FROZEN_INPUT")
        verify_saved(frozen, fresh.sources, code=CODE, owner_hash=fresh.scope.owner_hash)
        _, restored, data = plan.replay(frozen)
        guard()
        if create and not (fresh.trial / "manifest.json").exists():
            check_storage()
            prepare_trial(fresh.trial, fresh.sources / "selection.json", holdings=inventory())
        _check_trial(fresh.trial, fresh.scope, frozen, restored["packets"])
        entry, = read(fresh.trial / "manifest.json")["selection"]
        packet, checked = checked_input(fresh.trial, entry)
        require(data == checked and data["batch_id"] == fresh.scope.batch_id
                and packet["source_ready"] and data["materials_path"] == str(fresh.material)
                and data["information_cutoff"] == fresh.scope.cutoff, "STRICT_READBACK")
        return fresh.trial, packet, checked
