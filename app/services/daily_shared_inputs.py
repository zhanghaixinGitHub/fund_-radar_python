"""每日预测只写一次各版本的输入内容；周期文件保存引用及原数据身份。"""

import json
import os
import re
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from app.services.direction_1d_protocol import canonical, digest

FORMAT = "DAILY_SHARED_PREDICTION_INPUT_V1"
START_DAY = date(2026, 11, 27)
PROJECT = Path(__file__).resolve().parents[2]
STORE_ROOT = PROJECT / ".local-runs" / "daily-shared-inputs"
RUN_NAME = re.compile(r"daily-prediction-(\d{8})(?:-target-\d{8})?")
OBJECT_ID = re.compile(r"[a-f0-9]{64}")
SECTIONS = ("documents", "facts", "companies", "nav", "market")
TEXT_FIELDS = ("body", "text", "quotes")
POLICY_FIELDS = ("analysis_policy", "prediction_policy")
SMALL_ROW_BYTES = 4096
_read_cache = ContextVar("daily_shared_input_cache", default=None)


def enabled_for(directory):
    path = Path(directory).resolve()
    local = (PROJECT / ".local-runs").resolve()
    if not path.is_relative_to(local):
        return False
    parts = path.relative_to(local).parts
    match = RUN_NAME.fullmatch(parts[0]) if parts else None
    return match is not None and date.fromisoformat(match[1]) >= START_DAY


@contextmanager
def shared_reads():
    """在一次独立核验中，几个周期只从磁盘读取并校验同一资料一次。"""
    if _read_cache.get() is not None:
        yield
        return
    token = _read_cache.set({})
    try:
        yield
    finally:
        _read_cache.reset(token)


def object_path(identity):
    if not isinstance(identity, str) or OBJECT_ID.fullmatch(identity) is None:
        raise ValueError("DAILY_SHARED_INPUT_ID_INVALID")
    root = STORE_ROOT.absolute()
    path = root / identity[:2] / (identity + ".json")
    if root.parent.resolve() != root.parent:
        raise ValueError("DAILY_SHARED_INPUT_PATH_INVALID")
    # 未建目录和未发布对象都允许稍后出现。单次查询实体类型避免 Windows 在并发创建时产生路径误判。
    for part in (root, path.parent, path):
        try:
            metadata = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("DAILY_SHARED_INPUT_PATH_INVALID")
    return path


def get_object(identity):
    path = object_path(identity)
    with path.open("rb") as stream:
        raw = stream.read()
    if sha256(raw).hexdigest() != identity:
        raise ValueError("DAILY_SHARED_INPUT_OBJECT_CHANGED")
    return json.loads(raw)


def put_object(value):
    raw = canonical(value).encode("utf-8")
    identity = sha256(raw).hexdigest()
    path = object_path(identity)
    if path.is_file():
        if sha256(path.read_bytes()).hexdigest() != identity:
            raise ValueError("DAILY_SHARED_INPUT_OBJECT_CHANGED")
        return identity
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(uuid4().hex + ".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
        try:
            # 显示出完整文件后才能引用；另一进程先写同一内容时，不覆盖原件。
            os.link(temporary, path)
        except FileExistsError:
            if sha256(path.read_bytes()).hexdigest() != identity:
                raise ValueError("DAILY_SHARED_INPUT_OBJECT_CHANGED") from None
    finally:
        temporary.unlink(missing_ok=True)
    return identity


def store_row(row):
    fields = {}
    if isinstance(row, dict):
        fields = {key: put_object(row[key]) for key in TEXT_FIELDS
                  if isinstance(row.get(key), (str, list)) and len(canonical(row[key])) >= 4096}
        row = {key: value for key, value in row.items() if key not in fields}
    return put_object({"row": row, "text": fields})


def load_row(identity):
    saved = get_object(identity)
    row = saved["row"]
    for key, reference in saved["text"].items():
        row[key] = get_object(reference)
    return row


def _store_section(value, *, pack_small):
    blocks = {}

    def reference(row):
        if not pack_small:
            return store_row(row)
        raw = canonical(row).encode("utf-8")
        if len(raw) >= SMALL_ROW_BYTES:
            return store_row(row)
        identity = sha256(raw).hexdigest()
        # 固定按内容摘要前两位分组。增删一条只影响相应小组，原有顺序由清单保留。
        blocks.setdefault(identity[:2], {})[identity] = row
        return "~" + identity

    if isinstance(value, list):
        section = {"list": [reference(row) for row in value]}
    else:
        section = {"dict": {name: reference(row) for name, row in value.items()}}
    if blocks:
        section["blocks"] = {key: put_object(rows) for key, rows in blocks.items()}
    return section


def _load_section(section):
    blocks = {key: get_object(identity) for key, identity in section.get("blocks", {}).items()}

    def load(reference):
        if reference.startswith("~"):
            identity = reference[1:]
            return deepcopy(blocks[identity[:2]][identity])
        return load_row(reference)

    if "list" in section:
        return [load(reference) for reference in section["list"]]
    return {name: load(reference) for name, reference in section["dict"].items()}


def store_data(data, *, sections=SECTIONS, pack_small=False):
    """按公告、事实、净值等条目复用；新日期或改一条资料只写变化的对象和引用。"""
    if not isinstance(data, dict):
        raise ValueError("DAILY_SHARED_INPUT_DATA_INVALID")
    fields, indexed = dict(data), {}
    for key in sections:
        value = data.get(key)
        if not isinstance(value, (list, dict)):
            continue
        indexed[key] = _store_section(value, pack_small=pack_small)
        fields.pop(key)
    return put_object({"fields": fields, "sections": indexed, "data_hash": digest(data)})


def load_data(identity):
    cache = _read_cache.get()
    if cache is not None and identity in cache:
        return deepcopy(cache[identity])
    manifest = get_object(identity)
    data = manifest["fields"]
    for key, section in manifest["sections"].items():
        data[key] = _load_section(section)
    if digest(data) != manifest["data_hash"]:
        raise ValueError("DAILY_SHARED_INPUT_DATA_CHANGED")
    if cache is not None:
        # 当前试验至多取一只基金的一版资料。多基金核对时只保留最近的一版。
        cache.clear()
        cache[identity] = deepcopy(data)
    return data


def save_packet(path, packet, identity):
    from app.services.fund_exposure_common import read, save

    multi = packet["format"] == "CODEX_COMPREHENSIVE_MULTI_V1"
    metadata = {key: value for key, value in packet.items() if key != "input"}
    if multi:
        extra = {key: value for key, value in packet["input"].items() if key != "data"}
        metadata["input"] = {key: value for key, value in extra.items() if key not in POLICY_FIELDS}
        metadata["policy_refs"] = {key: put_object(extra[key]) for key in POLICY_FIELDS if key in extra}
    stored = {"storage_format": FORMAT, "manifest": identity, "packet": metadata}
    try:
        save(path, stored)
    except FileExistsError:
        if read(path, resolve_shared=False) != stored:
            raise ValueError("V2_IMMUTABLE_ARTIFACT_CONFLICT") from None
    else:
        if read(path, resolve_shared=False) != stored:
            raise OSError("V2_WRITE_READBACK_MISMATCH")


def unpack_packet(stored):
    if not isinstance(stored, dict) or stored.get("storage_format") != FORMAT:
        return stored
    if set(stored) != {"storage_format", "manifest", "packet"}:
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    packet = stored["packet"]
    if not isinstance(packet, dict):
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    if packet.get("format") == "CODEX_FUND_INPUT_V1" and "input" not in packet:
        contents = load_data(stored["manifest"])
    elif (packet.get("format") == "CODEX_COMPREHENSIVE_MULTI_V1" and isinstance(packet.get("input"), dict)
          and "data" not in packet["input"]):
        references = packet.get("policy_refs", {})
        if not isinstance(references, dict) or any(
            key not in POLICY_FIELDS or key in packet["input"] for key in references
        ):
            raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
        contents = {**packet["input"], "data": load_data(stored["manifest"]),
                    **{key: get_object(value) for key, value in references.items()}}
    else:
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    if digest(contents) != packet.get("input_hash"):
        raise ValueError("DAILY_SHARED_INPUT_PACKET_CHANGED")
    return {**{key: value for key, value in packet.items() if key != "policy_refs"}, "input": contents}
