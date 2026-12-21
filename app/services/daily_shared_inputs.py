"""每日预测只写一次各版本的输入内容；周期文件保存引用及原数据身份。"""

import json
import logging
import os
import re
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date, datetime
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

from app.services.direction_1d_protocol import ZONE, canonical, digest

FORMAT = "DAILY_SHARED_PREDICTION_INPUT_V1"
START_DAY = date(2026, 11, 27)
PROJECT = Path(__file__).resolve().parents[2]
STORE_ROOT = PROJECT / ".local-runs" / "daily-shared-inputs"
RUN_NAME = re.compile(r"daily-prediction-([0-9]{8})(?:-target-([0-9]{8})|-fund-([0-9]{6}))?")
OBJECT_ID = re.compile(r"[a-f0-9]{64}")
SECTIONS = ("documents", "facts", "companies", "nav", "market")
TEXT_FIELDS = ("body", "text", "quotes")
POLICY_FIELDS = ("analysis_policy", "prediction_policy")
SMALL_ROW_BYTES = 4096
_read_cache = ContextVar("daily_shared_input_cache", default=None)
_object_store = ContextVar("daily_shared_object_store", default=None)
_disk_root = ContextVar("daily_shared_disk_root", default=None)


@contextmanager
def isolated_directory(root):
    """磁盘回放沿用原发布和校验流程，只替换当前调用中的对象根目录。"""
    root = Path(root).absolute()
    if root.resolve() != root or root == STORE_ROOT.absolute():
        raise ValueError("DAILY_SHARED_REPLAY_ROOT")
    token = _disk_root.set(root)
    try:
        with isolated_objects(None):
            yield
    finally:
        _disk_root.reset(token)


@contextmanager
def isolated_objects(store):
    """只对当前调用切换对象仓库，隔离试写和回放，绝不修改其他线程的目录或沿用外层缓存。"""
    backend = _object_store.set(store)
    cache = _read_cache.set(None)
    try:
        yield
    finally:
        _read_cache.reset(cache)
        _object_store.reset(backend)


def _plain_path(path):
    # 同时核对调用者给出的路径和实际路径，不能通过父目录、符号链接或目录联接换批次。
    return (".." not in path.parts and path.absolute() == path.resolve()
            and not path.is_symlink() and not path.is_junction())


def _binding(path):
    from app.services.fund_exposure_common import read

    if not _plain_path(path) or not path.is_file():
        raise ValueError("DAILY_SHARED_RUN_BINDING_MISSING")
    value = read(path, resolve_shared=False, resolve_history=False)
    if not isinstance(value, dict):
        raise ValueError("DAILY_SHARED_RUN_BINDING_INVALID")
    return value


def _checked_day(state):
    checked = datetime.fromisoformat(state["checked_at"])
    if checked.tzinfo is None:
        raise ValueError("DAILY_SHARED_RUN_TIMEZONE_REQUIRED")
    return checked.astimezone(ZONE).date()


def _job_id(state):
    from app.services.fund_daily_prediction import supplement_run_id

    if not state.get("supplement_run_id") and not isinstance(state.get("batch"), dict):
        raise ValueError("DAILY_SHARED_RUN_BINDING_INVALID")
    value = supplement_run_id(state)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("DAILY_SHARED_RUN_BINDING_INVALID")
    return value


def _single_binding(root, day, code):
    from app.services.fund_daily_quality import CODES
    from app.services.fund_daily_scope import SINGLE_HOLDING

    if code not in CODES:
        raise ValueError("DAILY_SHARED_RUN_CODE_INVALID")
    state = _binding(root / "run.json")
    selection = state.get("scope_selection")
    _job_id(state)
    if (not isinstance(selection, dict) or selection.get("policy") != SINGLE_HOLDING
            or selection.get("fund_code") != code or state.get("scope") != [code]
            or "ranked" in selection and selection["ranked"] != [{"fund_code": code}]
            or "scope_hash" in state and state["scope_hash"] != digest([code])
            or not state.get("owner_user_id")
            or not isinstance(state.get("window"), dict) or not state["window"]
            or _checked_day(state) != day):
        raise ValueError("DAILY_SHARED_RUN_BINDING_INVALID")
    return state


def _rerun_binding(root, ticket):
    from app.services.fund_daily_budget import _initializing_rerun
    from app.services.fund_daily_prediction import supplement_run_id
    from app.services.fund_daily_scope import single_run_name

    # 现行入口允许指定全新目录名，授权凭据、原批次和新批次缺一不可。
    code = ticket["fund_code"]
    armed = datetime.fromisoformat(ticket["armed_at"])
    day = armed.astimezone(ZONE).date()
    original = root.parent / single_run_name(day, code)
    if (armed.tzinfo is None or root == original or not isinstance(ticket.get("thread_id"), str)
            or not ticket["thread_id"].strip()
            or root.name.lower().startswith("daily-prediction-") and not root.name.startswith(original.name + "-")
            or ticket.get("mode") != "AUTHORIZED_INDEPENDENT_RERUN"
            or ticket.get("run_dir") != str(root) or ticket.get("source_run_dir") != str(original)):
        raise ValueError("DAILY_SHARED_RERUN_BINDING_INVALID")
    before = _single_binding(original, day, code)
    after = _single_binding(root, day, code)
    if (any(before[key] != after[key] for key in ("owner_user_id", "scope", "scope_selection", "window"))
            or not supplement_run_id(before) or not supplement_run_id(after)
            or supplement_run_id(before) == supplement_run_id(after)
            or not ticket.get("window_deadline_at")
            or ticket["window_deadline_at"] != before["window"].get("deadline_at")
            or armed >= datetime.fromisoformat(ticket["window_deadline_at"])):
        raise ValueError("DAILY_SHARED_RERUN_BINDING_INVALID")
    # 目录内的票据不能自行授权。初始化时原会话尚处于暂停状态，绑定后须指向本次新任务。
    gate = _binding(root.parent / "daily-recovery" / "funds" / code / "armed.json")
    active = gate.get("enabled") is True
    bound = after if active else before
    expected = {"job_id": supplement_run_id(bound), "window": bound["window"], "scope": [code],
                "owner_hash": digest(bound["owner_user_id"]), "day": day.isoformat()}
    if (gate.get("thread_id") != ticket["thread_id"] or gate.get("fund_code") != code
            or gate.get("day") != day.isoformat() or gate.get("identity") != expected
            or (gate.get("source_run_dir") or gate.get("run_dir")) != str(original)
            or active and (gate.get("independent_rerun") is not True or gate.get("run_dir") != str(root)
                           or gate.get("armed_at") != ticket["armed_at"])
            or not active and (gate.get("enabled") is not False or not _initializing_rerun.get()
                               or gate.get("pause_status") not in {"PAUSED_TIME_LIMIT", "PAUSED_ROUND_LIMIT"})):
        raise ValueError("DAILY_SHARED_RERUN_GATE_MISMATCH")
    return day, code, after


def _legacy_binding(root, day, target, funds, owner_hash, window):
    """普通与 target 目录沿用旧写法。若有台账或调用方窗口，不能忽略冲突。"""
    if target and window is not None and (
            not isinstance(window, dict) or window.get("target_nav_date") != target.isoformat()):
        raise ValueError("DAILY_SHARED_TARGET_MISMATCH")
    receipt = root / "run.json"
    if not receipt.exists() and not receipt.is_symlink():
        return
    state = _binding(receipt)
    selection = state.get("scope_selection", {})
    scope = state.get("scope")
    if (not isinstance(selection, dict) or selection.get("policy") == "SINGLE_HOLDING"
            or _checked_day(state) != day
            or not isinstance(scope, list) or not scope
            or any(not isinstance(c, str) or not re.fullmatch("[0-9]{6}", c) for c in scope)
            or len(set(scope)) != len(scope)
            or "scope_hash" in state and state["scope_hash"] != digest(scope)
            or target and state["window"]["target_nav_date"] != target.isoformat()
            or owner_hash is not None and digest(state["owner_user_id"]) != owner_hash
            or window is not None and state["window"] != window
            or funds is not None and not set(funds).issubset(scope)):
        raise ValueError("DAILY_SHARED_RUN_BINDING_INVALID")
    return scope


def _route(path, funds, owner_hash, window):
    """一次读取并校验批次。返回是否符合共享范围，以及单基金的同一份已核台账。"""
    from app.services.fund_daily_budget import INDEPENDENT_RERUN_TICKET

    local = (PROJECT / ".local-runs").absolute()
    if not _plain_path(path):
        raise ValueError("DAILY_SHARED_RUN_PATH_INVALID")
    if not path.is_relative_to(local) or path == local:
        if any(p.lower().startswith("daily-prediction-") for p in path.parts):
            logging.getLogger(__name__).warning("DAILY_SHARED_OUTSIDE_ROOT 已隔离非项目目录")
        return False, None
    parts = path.relative_to(local).parts
    if any(p.lower().startswith("daily-prediction-") for p in parts[1:]):
        raise ValueError("DAILY_SHARED_RUN_NESTED")
    root = local / parts[0]
    match = RUN_NAME.fullmatch(root.name)
    marker = root / INDEPENDENT_RERUN_TICKET
    if marker.exists() or marker.is_symlink():
        if match:
            raise ValueError("DAILY_SHARED_RERUN_NAME_COLLISION")
        day, code, state = _rerun_binding(root, _binding(marker))
    elif match:
        day = date.fromisoformat(match[1])
        target = date.fromisoformat(match[2]) if match[2] else None
        code = match[3]
        if day < START_DAY:
            return False, None
        if not code:
            scope = _legacy_binding(root, day, target, funds, owner_hash, window)
            for label, part in pairwise(parts):
                if (label.lower() in {"analysis", "funds", "worker-evidence"} and part.isdecimal()
                        and (not re.fullmatch("[0-9]{6}", part) or scope and part not in scope
                             or funds is not None and part not in funds)):
                    raise ValueError("DAILY_SHARED_RUN_CODE_MISMATCH")
            return True, None
        state = _single_binding(root, day, code)
    elif root.name.lower().startswith("daily-prediction-"):
        raise ValueError("DAILY_SHARED_RUN_NAME_INVALID")
    else:
        # 独立重跑可自选目录名。即使丢了票据，也不能借旧 manual-* 资料包分支绕过身份检查。
        if root.name.startswith("manual-") and (root / "run.json").is_file():
            selection = _binding(root / "run.json").get("scope_selection")
            if isinstance(selection, dict) and selection.get("policy") == "SINGLE_HOLDING":
                raise ValueError("DAILY_SHARED_RERUN_BINDING_MISSING")
        return False, None
    for label, part in pairwise(parts):
        if label.lower() in {"analysis", "funds", "worker-evidence"} and part != code:
            raise ValueError("DAILY_SHARED_RUN_CODE_MISMATCH")
    if (funds is not None and list(funds) != [code]
            or owner_hash is not None and digest(state["owner_user_id"]) != owner_hash
            or window is not None and state["window"] != window):
        raise ValueError("DAILY_SHARED_RUN_SCOPE_MISMATCH")
    return day >= START_DAY, state


def verified_batch(directory, *, fund_code, owner_hash, window):
    """F02 只接受通过单基金目录或独立重跑核验的真实批次号。"""
    try:
        eligible, state = _route(Path(directory).absolute(), [fund_code], owner_hash, window)
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError("DAILY_SHARED_RUN_REJECTED") from error
    if not eligible or owner_hash is None or window is None:
        raise ValueError("F02_DAILY_BINDING")
    if state is None:
        raise ValueError("F02_DAILY_SCOPE")
    return _job_id(state)


def binding_enabled_for(directory, *, funds=None, owner_hash=None, window=None, strict=False):
    """只核目录和台账，回切完整包时仍要核实账号、基金、批次和窗口。"""
    try:
        eligible, _ = _route(Path(directory).absolute(), funds, owner_hash, window)
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        if strict:
            raise ValueError("DAILY_SHARED_RUN_REJECTED") from error
        return False
    return eligible


def enabled_for(directory, *, funds=None, owner_hash=None, window=None, strict=False):
    """探测时拒绝无效目录；实际写入时阻断错绑，显式回切只影响新写入。"""
    eligible = binding_enabled_for(directory, funds=funds, owner_hash=owner_hash, window=window, strict=strict)
    if eligible and os.getenv("FUND_DAILY_SHARED_WRITES") == "0":
        logging.getLogger(__name__).warning("DAILY_SHARED_WRITES_DISABLED 已回切完整包写入")
        return False
    return eligible


@contextmanager
def shared_reads(*, fresh=False):
    """在一次独立核验中，几个周期只从磁盘读取并校验同一资料一次。"""
    if not fresh and _read_cache.get() is not None:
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
    root = _disk_root.get() or STORE_ROOT.absolute()
    path = root / identity[:2] / (identity + ".json")
    if os.name == "nt" and len(str(path)) >= 240 and ".." not in root.parts:
        from app.services.material_file_access import physical_path

        path = physical_path(path)
        root = path.parent.parent
    check_object_path(root, path.parent, path)
    return path


def check_object_path(root, *descendants):
    if ".." in root.parts or root.parent.resolve() != root.parent:
        raise ValueError("DAILY_SHARED_INPUT_PATH_INVALID")
    # 未建目录和未发布对象都允许稍后出现。单次查询实体类型避免 Windows 在并发创建时产生路径误判。
    for part in (root, *descendants):
        try:
            metadata = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("DAILY_SHARED_INPUT_PATH_INVALID")


def _signature(info):
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("DAILY_SHARED_INPUT_PATH_INVALID")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verified_bytes(path, identity, dependencies=None):
    with path.open("rb") as stream:
        if dependencies is not None:
            # 读前绑定句柄，读中或读后变动都会使后一次复用失效。
            dependencies[identity] = _signature(os.fstat(stream.fileno()))
        raw = stream.read()
    if sha256(raw).hexdigest() != identity:
        raise ValueError("DAILY_SHARED_INPUT_OBJECT_CHANGED")
    return raw


def _unchanged(dependencies):
    for key, stamp in dependencies.items():
        # Windows 的路径属性和句柄属性对 ctime 含义不同。用同一接口核实变化时间，只读元数据。
        with object_path(key).open("rb") as stream:
            if not stamp[1] or _signature(os.fstat(stream.fileno())) != stamp:
                return False
    return True


def get_object(identity, *, dependencies=None):
    store = _object_store.get()
    if store is not None:
        return store.get(identity)
    path = object_path(identity)
    return json.loads(_verified_bytes(path, identity, dependencies))


def put_object(value):
    store = _object_store.get()
    if store is not None:
        return store.put(value)
    raw = canonical(value).encode("utf-8")
    identity = sha256(raw).hexdigest()
    path = object_path(identity)
    return publish_object(path, raw, identity)


def publish_object(path, raw, identity):
    """摘要就是不可变对象名。先核暂存文件，再以不覆盖方式公开完整对象。"""
    from app.services import daily_shared_metrics as metrics

    if (sha256(raw).hexdigest() != identity or path.name != identity + ".json"
            or path.parent.name != identity[:2]):
        raise ValueError("DAILY_SHARED_INPUT_ID_INVALID")
    root = path.parent.parent
    check_object_path(root, path.parent, path)
    if path.is_file():
        _verified_bytes(path, identity)
        metrics.object_done(path, identity, len(raw), created=False)
        return identity
    path.parent.mkdir(parents=True, exist_ok=True)
    check_object_path(root, path.parent, path)
    temporary = path.with_name(uuid4().hex + ".tmp")
    created = False
    stream = temporary.open("xb")
    try:
        with stream:
            stream.write(raw)
        metrics.staged(temporary, len(raw))
        check_object_path(root, path.parent, temporary, path)
        if sha256(temporary.read_bytes()).hexdigest() != identity:
            raise ValueError("DAILY_SHARED_INPUT_TEMPORARY_CHANGED")
        try:
            # 显示出完整文件后才能引用；另一进程先写同一内容时，不覆盖原件。
            os.link(temporary, path)
            created = True
        except FileExistsError:
            pass
        check_object_path(root, path.parent, path)
        _verified_bytes(path, identity)
    finally:
        temporary.unlink(missing_ok=True)
        metrics.unstaged(temporary)
    metrics.object_done(path, identity, len(raw), created=created)
    return identity


def store_row(row):
    fields = {}
    if isinstance(row, dict):
        fields = {key: put_object(row[key]) for key in TEXT_FIELDS
                  if isinstance(row.get(key), (str, list)) and len(canonical(row[key])) >= 4096}
        row = {key: value for key, value in row.items() if key not in fields}
    return put_object({"row": row, "text": fields})


def load_row(identity, *, dependencies=None):
    saved = get_object(identity, dependencies=dependencies)
    if (not isinstance(saved, dict) or set(saved) != {"row", "text"} or not isinstance(saved["text"], dict)
            or not saved["text"].keys() <= set(TEXT_FIELDS) or saved["text"] and (
                not isinstance(saved["row"], dict) or saved["row"].keys() & saved["text"].keys())):
        raise ValueError("DAILY_SHARED_INPUT_ROW_INVALID")
    row = saved["row"]
    for key, reference in saved["text"].items():
        row[key] = get_object(reference, dependencies=dependencies)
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


def _load_section(section, *, dependencies=None):
    if (not isinstance(section, dict) or set(section) - {"blocks"} not in ({"list"}, {"dict"})
            or not isinstance(section.get("list", []), list) or not isinstance(section.get("dict", {}), dict)
            or not isinstance(section.get("blocks", {}), dict)):
        raise ValueError("DAILY_SHARED_INPUT_SECTION_INVALID")
    blocks = {key: get_object(identity, dependencies=dependencies)
              for key, identity in section.get("blocks", {}).items()}
    # 分组对象的外层摘要只证明文件没变，还要核对组内每条记录与其编号的对应关系。
    for prefix, rows in blocks.items():
        if not isinstance(rows, dict) or any(
            key[:2] != prefix or digest(row) != key for key, row in rows.items()
        ):
            raise ValueError("DAILY_SHARED_INPUT_BLOCK_CHANGED")

    def load(reference):
        if not isinstance(reference, str):
            raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
        if reference.startswith("~"):
            identity = reference[1:]
            try:
                return deepcopy(blocks[identity[:2]][identity])
            except KeyError as error:
                raise ValueError("DAILY_SHARED_INPUT_BLOCK_CHANGED") from error
        return load_row(reference, dependencies=dependencies)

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
    # 隔离仓库可能使用内存或不同目录，不能套用默认仓库的文件水位。
    cache = _read_cache.get() if _object_store.get() is None else None
    if not isinstance(identity, str) or OBJECT_ID.fullmatch(identity) is None:
        raise ValueError("DAILY_SHARED_INPUT_ID_INVALID")
    if cache is not None and identity in cache:
        data, dependencies = cache[identity]
        # 后一周期发布引用前，再查清单、分组、小行和正文的身份。缺件直接失败，变化则重新验摘要。
        if _unchanged(dependencies):
            return deepcopy(data)
        cache.clear()
    dependencies = {} if cache is not None else None
    manifest = get_object(identity, dependencies=dependencies)
    if (not isinstance(manifest, dict) or set(manifest) != {"fields", "sections", "data_hash"}
            or not isinstance(manifest["fields"], dict) or not isinstance(manifest["sections"], dict)
            or manifest["fields"].keys() & manifest["sections"].keys()):
        raise ValueError("DAILY_SHARED_INPUT_MANIFEST_INVALID")
    data = manifest["fields"]
    for key, section in manifest["sections"].items():
        data[key] = _load_section(section, dependencies=dependencies)
    if digest(data) != manifest["data_hash"]:
        raise ValueError("DAILY_SHARED_INPUT_DATA_CHANGED")
    if cache is not None:
        # 当前试验至多取一只基金的一版资料。多基金核对时只保留最近的一版。
        cache.clear()
        cache[identity] = deepcopy(data), dependencies
    return data


def packet_reference(packet, identity):
    if (not isinstance(packet, dict) or "policy_refs" in packet
            or packet.get("format") not in ("CODEX_FUND_INPUT_V1", "CODEX_COMPREHENSIVE_MULTI_V1")
            or not isinstance(packet.get("input"), dict)):
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    if packet.get("input_hash") != digest(packet["input"]):
        raise ValueError("DAILY_SHARED_INPUT_PACKET_CHANGED")
    multi = packet["format"] == "CODEX_COMPREHENSIVE_MULTI_V1"
    metadata = {key: value for key, value in packet.items() if key != "input"}
    if multi:
        extra = {key: value for key, value in packet["input"].items() if key != "data"}
        metadata["input"] = {key: value for key, value in extra.items() if key not in POLICY_FIELDS}
        metadata["policy_refs"] = {key: put_object(extra[key]) for key in POLICY_FIELDS if key in extra}
    stored = {"storage_format": FORMAT, "manifest": identity, "packet": metadata}
    # 在引用可见前按原读法还原并核对业务身份，杜绝错配或残缺的清单。
    restored = unpack_packet(stored)
    if restored != packet and digest(restored) != digest(packet):
        raise ValueError("DAILY_SHARED_INPUT_PACKET_CHANGED")
    return stored


def save_packet(path, packet, identity):
    from app.services import daily_shared_metrics as metrics
    from app.services.fund_exposure_common import read, save
    from app.services.material_file_access import physical_path

    stored = packet_reference(packet, identity)
    created = False
    if not physical_path(path).is_file():
        try:
            save(path, stored, share_materials=False)
            created = True
        except FileExistsError:
            pass
    # 已有完整包或旧版逐行引用只核对原业务摘要，保留原字节和旧引用。并发败方同样需要读回。
    actual = read(path, resolve_shared=False)
    if created and digest(actual) != digest(stored):
        raise OSError("V2_WRITE_READBACK_MISMATCH")
    if digest(unpack_packet(actual)) != digest(packet):
        raise ValueError("V2_IMMUTABLE_ARTIFACT_CONFLICT")
    metrics.packet_done(path, packet, created=created)


def unpack_packet(stored):
    if not isinstance(stored, dict) or stored.get("storage_format") != FORMAT:
        return stored
    if set(stored) != {"storage_format", "manifest", "packet"}:
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    packet = stored["packet"]
    if not isinstance(packet, dict):
        raise ValueError("DAILY_SHARED_INPUT_REFERENCE_INVALID")
    if packet.get("format") == "CODEX_FUND_INPUT_V1" and not {"input", "policy_refs"}.intersection(packet):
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
