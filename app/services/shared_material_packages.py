"""分析资料包及留档共用原有的资料对象目录。"""

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from app.services import daily_shared_inputs as shared
from app.services.direction_1d_protocol import digest

FORMAT = "SHARED_FUND_MATERIALS_V1"
ROW_SECTIONS = (*shared.SECTIONS, "reports", "source_manifest")
_written = ContextVar("shared_materials_written", default=None)


def _writes_enabled():
    if os.getenv("FUND_DAILY_SHARED_WRITES") == "0":
        logging.getLogger(__name__).warning("DAILY_SHARED_WRITES_DISABLED 已回切完整材料包写入")
        return False
    return True


def enabled(path, *, value=None):
    """只接入分析包、当期恢复包及日常基金资料和综合审阅成品。"""
    path = Path(path)
    if path.suffix.lower() != ".json":
        return False
    if "worker-evidence" in path.parts or path.name == "materials-normalized.json":
        fund_code = value.get("fund_code") if isinstance(value, dict) else None
        if shared.binding_enabled_for(path, funds=[fund_code] if fund_code else None, strict=True):
            return _writes_enabled()
        local = (shared.PROJECT / ".local-runs").resolve()
        actual = path.resolve()
        return (actual.is_relative_to(local) and actual.relative_to(local).parts[0].startswith("manual-")
                and _writes_enabled())
    if path.parent.name not in {"materials", "packages"}:
        return False
    from app.core.config import get_settings

    workflow = (Path(get_settings().fund_insight_directory) / "market-workflow").resolve()
    return (path.resolve().parent in {workflow / "materials", workflow / "comprehensive-inputs" / "packages"}
            and _writes_enabled())


@contextmanager
def shared_writes():
    """当前文件和留档同次保存时，只分解一次资料。"""
    if _written.get() is not None:
        yield
        return
    token = _written.set({})
    try:
        with shared.shared_reads():
            yield
    finally:
        _written.reset(token)


def pack_package(value):
    if not isinstance(value, dict) or value.get("storage_format"):
        return value
    archive = "source_file" in value and "value" in value
    data = value["value"] if archive else value
    if not isinstance(data, dict) or not data.get("fund_code") or not any(data.get(key) for key in ROW_SECTIONS):
        return value
    # 包括留档调用显式指定 share_materials=True 的分支。
    if not _writes_enabled():
        return value
    data_hash = digest(data)
    seen = _written.get()
    manifest = seen.get(data_hash) if seen is not None else None
    if manifest is None:
        manifest = shared.store_data(data, sections=ROW_SECTIONS, pack_small=True)
        if seen is not None:
            seen[data_hash] = manifest
    if digest(shared.load_data(manifest)) != data_hash:
        raise ValueError("SHARED_FUND_MATERIALS_CHANGED")
    metadata = {key: item for key, item in value.items() if key != "value"} if archive else None
    return {"storage_format": FORMAT, "manifest": manifest, "data_hash": data_hash, "archive": metadata}


def unpack_package(stored):
    if set(stored) != {"storage_format", "manifest", "data_hash", "archive"}:
        raise ValueError("SHARED_FUND_MATERIALS_REFERENCE_INVALID")
    data = shared.load_data(stored["manifest"])
    if digest(data) != stored["data_hash"]:
        raise ValueError("SHARED_FUND_MATERIALS_CHANGED")
    metadata = stored["archive"]
    if metadata is None:
        return data
    if not isinstance(metadata, dict) or "source_file" not in metadata or "value" in metadata:
        raise ValueError("SHARED_FUND_MATERIALS_ARCHIVE_INVALID")
    return {**metadata, "value": data}
