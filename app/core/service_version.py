"""正式写入前核对工作区与常驻服务。服务端只返回启动时封存的版本。"""

import inspect
import json
import re
import shutil
import subprocess
from hashlib import file_digest, sha256
from importlib import import_module
from pathlib import Path
from types import CodeType
from zipfile import ZipFile

import httpx

from app.core.config import get_settings

APP = Path(__file__).resolve().parents[1]
WORKSPACE = APP.parents[1]
VERSION = "DAILY_SERVICE_V1"
URL = "http://127.0.0.1:8000/internal/v1/runtime-version"

# 摘要覆盖各模块全文。启动时额外核对内存里的关键函数，防止旧缓存或导入期间换版。
MODULES = {
    "main": ("market_runtime_version",),
    "core.service_version": ("python_version",),
    "api.routes.health": ("get_runtime_version",),
    "api.routes.prediction_review_v2": ("read_current_forecast",),
    "api.routes.fund_rating": ("rating",),
    "api.routes.simulation_market": ("market",),
    "services.prediction_review_v2_publication": ("_publish", "current_forecast", "public_view"),
    "services.prediction_review_v2": ("policy_v2",),
    "services.prediction_review_v2_requests": ("complete_from_release",),
    "services.prediction_release_evidence": ("ReleaseEvidence.write_archive", "ReleaseEvidence.read_archive"),
    "services.fund_prediction_snapshot_compat": ("materials_input_identity",),
    "services.prediction_daily_guidance": ("scheduled_information_cutoff",),
    "services.prediction_trial_v2": ("evaluate_trial",),
    "services.prediction_window_v2": ("window", "public_dates"),
    "services.fund_daily_analysis": ("before_adoption",),
    "services.fund_prediction_nav_identity": ("current_prediction_nav_identity",),
    "services.fund_rating": ("read",),
    "services.market_revisions": ("read_revisions",),
    "services.simulation_market": ("read_market", "_refresh_one"),
    "schemas.simulation_market": (),
    "services.simulation_dividend_coverage": ("for_market", "add_revisions"),
    "services.simulation_dividend_eid": ("for_market", "signed_revision"),
    "services.fund_008888_eid": ("fetch_nav", "check_dividends"),
    "integrations.fund_008888_eid_div": ("collect",),
    "integrations.fund_008888_eid_nav": ("parse",),
    "services.official_fund_nav": ("sync_official_nav",),
    "services.tushare_fund_sync": ("TushareFundSyncService.read_market_page",),
    "services.tushare_market_reference_sync": ("MarketReferenceSyncService.sync_all",),
    "integrations.tushare_access": ("require_free", "reserve_free"),
    "integrations.tushare": ("TushareFundClient._query",),
    "integrations.tushare_market_reference": ("TushareMarketReferenceClient._query",),
}
JAVA_TYPES = (
    "advice/InternalHoldingAdviceController", "advice/HoldingAdviceInputs",
    "advice/HoldingAdvicePolicy", "advice/HoldingAdviceService",
    "prediction/MultiPredictionService", "prediction/MultiPredictionClient",
    "simulation/SimulationAccounting", "simulation/SimulationRepository",
    "simulation/SimulationTypes", "simulation/SimulationService", "simulation/SimulationValuationService",
    "fund/service/FundRatingQueryService",
)


def _check_loaded(name, path, raw, functions):
    module = import_module("app." + name)
    if Path(module.__file__).resolve() != path:
        raise RuntimeError("RUNTIME_MODULE_PATH")
    source = compile(raw, str(path), "exec", dont_inherit=True)
    for function in functions:
        loaded, expected = module, source
        for attr in function.split("."):
            loaded = getattr(loaded, attr)
            expected, = (c for c in expected.co_consts if isinstance(c, CodeType) and c.co_name == attr)
        if inspect.unwrap(loaded).__code__ != expected:
            raise RuntimeError("RUNTIME_MODULE_STALE:" + name)


def python_version(*, check_loaded=False):
    """常驻端启动时校验已装入代码。调度进程只独立计算当前工作区的预期版本。"""
    digest = sha256(VERSION.encode("ascii"))
    for name, functions in MODULES.items():
        path = APP.joinpath(*name.split(".")).with_suffix(".py")
        if path.resolve() != path:
            raise ValueError("DAILY_START_PYTHON_SOURCE_PATH")
        raw = path.read_bytes()
        if check_loaded:
            _check_loaded(name, path, raw, functions)
        digest.update(name.encode("ascii") + b"\0" + sha256(raw).digest())
    return digest.hexdigest()


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("DUPLICATE_VERSION_KEY")
    return obj


def _record(path):
    if path.resolve() != path or not 0 < path.stat().st_size <= 16384:
        raise ValueError("INVALID_RUNTIME_RECORD")
    return json.loads(path.read_bytes(), object_pairs_hook=_unique)


def _resident_python():
    headers = {"X-Service-Token": get_settings().ai_service_token.get_secret_value()}
    with httpx.stream("GET", URL, headers=headers, timeout=4, trust_env=False, follow_redirects=False) as response:
        if response.status_code == 404:
            raise ValueError("DAILY_START_PYTHON_VERSION_UNSUPPORTED")
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            data.extend(chunk)
            if len(data) > 1024:
                raise ValueError("OVERSIZE_VERSION")
        return json.loads(data, object_pairs_hook=_unique)


def _status():
    # 统一入口的 Status 分支只查进程身份、监听者和健康，不进启停锁，也不传出命令行。
    result = subprocess.run(
        [shutil.which("pwsh.exe") or "powershell.exe", "-NoProfile", "-NonInteractive",
         "-Command", "& .\\dev.ps1 -Action Status | ConvertTo-Json -Compress"],
        cwd=WORKSPACE, capture_output=True, check=True, timeout=30,
    )
    return json.loads(result.stdout.decode("utf-8-sig"), object_pairs_hook=_unique)


def _verify_classes(java, jar):
    root = Path("com/fundradar/core")
    compiled = java / "target/classes" / root
    for name in JAVA_TYPES:
        source = java / "src/main/java" / root / (name + ".java")
        primary = compiled / (name + ".class")
        if (source.resolve() != source or primary.resolve() != primary or not source.is_file() or not primary.is_file()
                or source.stat().st_mtime_ns > primary.stat().st_mtime_ns):
            raise ValueError("DAILY_START_JAVA_REBUILD_REQUIRED")
        # 嵌套类也属于同一业务版本，拒绝漏装、多装或同名重复条目。
        prefix = "BOOT-INF/classes/" + (root / name).as_posix()
        entries = [p for p in jar.namelist() if p == prefix + ".class" or p.startswith(prefix + "$")]
        paths = [primary, *primary.parent.glob(primary.stem + "$*.class")]
        if len(paths) != len(entries) or len(set(entries)) != len(entries):
            raise ValueError("DAILY_START_JAVA_CLASS_MISMATCH")
        for path in paths:
            entry = "BOOT-INF/classes/" + path.relative_to(java / "target/classes").as_posix()
            if (path.resolve() != path or entry not in entries or not 0 < jar.getinfo(entry).file_size <= 1024 * 1024
                    or path.stat().st_size != jar.getinfo(entry).file_size or path.read_bytes() != jar.read(entry)):
                raise ValueError("DAILY_START_JAVA_CLASS_MISMATCH")


def _java_version(runtime, name):
    match = re.fullmatch(r"fund-core-sha256-([a-f0-9]{64})\.jar", name)
    if not match or _record(runtime / "java-healthy.json")["current"] != match[1]:
        raise ValueError("DAILY_START_JAVA_VERSION_MISMATCH")
    java = WORKSPACE / "02-java"
    for path in (runtime / name, java / "target/fund-core-0.1.0-SNAPSHOT.jar"):
        if path.resolve() != path or not 0 < path.stat().st_size <= 256 * 1024 * 1024:
            raise ValueError("DAILY_START_JAVA_PACKAGE_INVALID")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != match[1]:
                raise ValueError("DAILY_START_JAVA_VERSION_MISMATCH")
            if path.parent == runtime:
                with ZipFile(stream) as jar:
                    _verify_classes(java, jar)
    return match[1]


def verify_running_services():
    """不发业务请求。任何缺失、旧服务、换进程或不可核验都在开票或提交前停止。"""
    failure = "DAILY_START_SERVICE_IDENTITY_UNVERIFIED"
    try:
        runtime = WORKSPACE / "03-python/.local-runs/workspace-runtime"
        path = runtime / "processes.json"
        state = _record(path)
        python, = (row for row in state if row["name"] == "python")
        java, = (row for row in state if row["name"] == "java")
        status = _status()
        for service, port in (("python", 8000), ("java", 8080)):
            row, = (r for r in status if r["Service"] == service)
            if row["Port"] != port or row["Running"] is not True or row["Healthy"] is not True:
                raise ValueError("DAILY_START_SERVICE_UNHEALTHY")
            if service == "java" and row["RuntimeJar"] != java["runtimeJar"]:
                raise ValueError("DAILY_START_JAVA_PROCESS_CHANGED")
        # 先确认监听者归属，才向本机进程发鉴权版本查询。
        failure = "DAILY_START_PYTHON_VERSION_UNAVAILABLE"
        live = _resident_python()
        expected = python_version()
        if (live.get("version") != VERSION or live.get("sha256") != expected
                or type(live.get("pid")) is not int or live["pid"] <= 0):
            raise ValueError("DAILY_START_PYTHON_VERSION_MISMATCH")
        if python["listener"]["pid"] != live["pid"]:
            raise ValueError("DAILY_START_PYTHON_PROCESS_CHANGED")
        failure = "DAILY_START_JAVA_VERSION_UNAVAILABLE"
        package = _java_version(runtime, java["runtimeJar"])
        failure = "DAILY_START_SERVICE_IDENTITY_UNVERIFIED"
        if _record(path) != state or _record(runtime / "java-healthy.json")["current"] != package:
            raise ValueError("DAILY_START_SERVICE_CHANGED")
        return {"python": expected, "java": package}
    except Exception as exc:
        # HTTP、进程、路径及配置错误中可能带本机信息，只透出固定失败码。
        if isinstance(exc, ValueError) and re.fullmatch(r"DAILY_START_[A-Z_]+", str(exc)):
            raise
        raise ValueError(failure) from None
