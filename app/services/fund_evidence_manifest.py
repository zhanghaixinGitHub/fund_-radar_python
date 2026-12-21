"""F02 不可变冻结清单。原入口不切换，由调用方在同一业务事务内登记返回的清单摘要。"""

import json
import re
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from app.services import daily_shared_inputs as shared
from app.services import shared_material_packages as materials
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.prediction_release_evidence import REF

FORMAT = "FUND_EVIDENCE_MANIFEST_V1"
ROOT = shared.PROJECT / ".local-runs/fund-evidence-manifests"
FIELDS = {"source_version_id", "fact_version_id", "receipt_id"}
SINGLE = "CODEX_FUND_INPUT_V1"
MULTI = "CODEX_COMPREHENSIVE_MULTI_V1"
FULL_FILE = "FUND_FROZEN_INPUT_FILE_V1"
KEYS = {"format", "binding", "batch_id", "fund_code", "cutoff", "published_at", "model_version",
        "rule_version", "calculation_version", "references", "pending", "periods"}


def _check(ok, message):
    if not ok:
        raise ValueError("FUND_MANIFEST_" + message)


def _hash(key):
    _check(isinstance(key, str) and shared.OBJECT_ID.fullmatch(key), "ID")
    return key


def _time(value):
    _check(isinstance(value, str), "TIME")
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("FUND_MANIFEST_TIME") from None
    _check(stamp.tzinfo is not None, "TIME_ZONE")
    return stamp


def _scope(owner_hash, batch_id, fund_code, cutoff):
    _hash(owner_hash)
    _check(isinstance(batch_id, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", batch_id)
           and batch_id.lower() not in {"latest", "current"}, "BATCH")
    _check(isinstance(fund_code, str) and re.fullmatch("[0-9]{6}", fund_code), "FUND")
    _time(cutoff)
    # 清单不带明文账号，取回前对本次业务范围与账号共同验算。
    return dict(batch_id=batch_id, fund_code=fund_code, cutoff=cutoff,
                binding=digest([FORMAT, owner_hash, batch_id, fund_code, cutoff]))


def _header(value):
    _check(isinstance(value, dict) and set(value) == KEYS and value["format"] == FORMAT, "SCHEMA")
    _check(_time(value["published_at"]) >= _time(value["cutoff"]), "TIME_ORDER")
    for name in ("model_version", "rule_version", "calculation_version"):
        version = value[name]
        _check(isinstance(version, str) and version.strip() == version and 0 < len(version) <= 256
               and version.lower() not in {"latest", "current"}, "VERSION")
    refs = value["references"]
    _check(isinstance(refs, list) and refs, "REFERENCES")
    for ref in refs:
        _check(isinstance(ref, dict) and set(ref) == FIELDS, "REFERENCE")
        for key in ref.values():
            _hash(key)
    _check(len({digest(row) for row in refs}) == len(refs), "DUPLICATE_REFERENCE")
    pending, periods = value["pending"], value["periods"]
    _check(isinstance(pending, list) and all(isinstance(key, str) and key.strip() for key in pending), "PENDING")
    _check(isinstance(periods, dict) and periods and set(periods) <= set(PERIODS), "PERIODS")
    marked = {key.removeprefix("MISSING:") for key in pending if key in PERIODS or key.startswith("MISSING:")}
    _check(marked == set(PERIODS) - set(periods), "MISSING_PERIOD")


def _decode(raw, identity):
    _check(sha256(raw).hexdigest() == _hash(identity), "CHANGED")
    return json.loads(raw)


class _Store:
    """清单和分组对象分区。正式对象沿用原目录，显式指定根目录时所有新对象都写到隔离目录。"""

    def __init__(self, root):
        self.root = Path(root).absolute()
        shared.check_object_path(self.root)

    def _path(self, kind, key):
        _hash(key)
        path = self.root / kind / key[:2] / (key + ".json")
        shared.check_object_path(self.root, self.root / kind, path.parent, path)
        return path

    def put(self, value, *, kind="objects"):
        raw = canonical(value).encode("utf-8")
        key = sha256(raw).hexdigest()
        return shared.publish_object(self._path(kind, key), raw, key)

    def get(self, key, *, kind="objects"):
        return _decode(self._path(kind, key).read_bytes(), key)


class MemoryStore:
    """同一读写协议的隔离回放，保留实际序列化字节，不接触正式目录。"""

    def __init__(self):
        self.objects = {}
        self.manifests = {}

    def put(self, value, *, kind="objects"):
        raw = canonical(value).encode("utf-8")
        key = sha256(raw).hexdigest()
        saved = getattr(self, kind).setdefault(key, raw)
        _check(saved == raw, "CHANGED")
        return key

    def get(self, key, *, kind="objects"):
        raw = getattr(self, kind).get(_hash(key))
        if raw is None:
            raise FileNotFoundError("FUND_MANIFEST_OBJECT_MISSING")
        return _decode(raw, key)


def _stores(root):
    if root is None:
        return _Store(ROOT), None
    store = root if isinstance(root, MemoryStore) else _Store(root)
    return store, store


def resolve_packet(value, *, release_evidence=None):
    """兼容整包、R02 小记录引用、材料包及 R04 发布引用。只读指定版本，不查当前发布指针。"""
    _check(isinstance(value, dict), "PACKET")
    if REF in value:
        _check(set(value) == {REF, "serialized", "sha256"} and type(value["serialized"]) is bool, "RELEASE_REF")
        _check(release_evidence is not None, "RELEASE_READER")
        value = release_evidence.read_packet(value)
    if set(value) == {"canonical_json"}:
        value = json.loads(value["canonical_json"])
    if isinstance(value, dict) and set(value) == {"hash", "payload"}:
        _check(digest(value["payload"]) == value["hash"], "ENVELOPE")
        value = value["payload"]
    if isinstance(value, dict) and value.get("storage_format") == materials.FORMAT:
        value = materials.unpack_package(value)
    if isinstance(value, dict) and "source_file" in value and "value" in value:
        _check(set(value) <= {"source_file", "source_path", "value"}, "ARCHIVE")
        value = value["value"]
    if (isinstance(value, dict) and "fund_code" in value
            and not {"format", "storage_format", "input", "input_hash", "packet", REF}.intersection(value)
            and any(key in value for key in materials.ROW_SECTIONS)):
        value = dict(format=SINGLE, input=value, input_hash=digest(value))
    if isinstance(value, dict) and set(value) == {"packet", "data"}:
        # 旧发布有同时保存原包和基础资料的版本，二者不一致时不能挑一份继续。
        original = shared.unpack_packet(value["packet"])
        contents = original["input"]
        base = contents if original["format"] == SINGLE else contents["data"]
        _check(digest(base) == digest(value["data"]), "RELEASE_DATA")
        value = original
    return shared.unpack_packet(value)


def _account(value, owner_hash):
    # 跨账户数据即使埋在内层业务资料中也必须拒绝，不能脱敏改写后仍沿用原包摘要。
    if isinstance(value, list):
        for item in value:
            _account(item, owner_hash)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check(isinstance(key, str), "PACKET_KEY")
            normalized = key.replace("_", "").lower()
            _check(normalized not in {"owneruserid", "userid", "accountid", "ownerid", "accountnumber"},
                   "RAW_ACCOUNT")
            if normalized in {"ownerhash", "accounthash", "owneruserhash"}:
                _check(item == owner_hash, "ACCOUNT")
            _account(item, owner_hash)


def _packet(packet, period, scope, owner_hash):
    fmt = SINGLE if period == "T1" else MULTI
    _check(isinstance(packet, dict) and packet.get("format") == fmt and isinstance(packet.get("input"), dict),
           "PACKET_FORMAT")
    contents = packet["input"]
    _check(packet.get("input_hash") == digest(contents), "INPUT_HASH")
    data = contents if fmt == SINGLE else contents.get("data")
    _check(isinstance(data, dict) and data.get("fund_code") == scope["fund_code"], "PACKET_FUND")
    if fmt == MULTI:
        _check(contents.get("horizon_id") == period, "HORIZON")
    _account(packet, owner_hash)
    cutoff = _time(scope["cutoff"])
    sections = (packet, contents, data)
    identities = [part[name] for part in sections for name in ("scope", "identity", "binding")
                  if isinstance(part.get(name), dict)]
    for source in (*sections, *identities, contents.get("dates", {}), data.get("window", {}),
                   data.get("planning_window", {})):
        _check(isinstance(source, dict), "PACKET_SCOPE")
        for key in ("fund_code", "fundCode"):
            _check(key not in source or source[key] == scope["fund_code"], "PACKET_FUND")
        for key in ("horizonId", "horizon_id"):
            _check(key not in source or source[key] == period, "HORIZON")
        for key in ("batch_id", "job_id", "batchId", "jobId"):
            _check(key not in source or source[key] == scope["batch_id"], "PACKET_BATCH")
        for key in ("cutoff", "information_cutoff", "source_cutoff", "informationCutoff", "sourceCutoff"):
            _check(key not in source or _time(source[key]) == cutoff, "PACKET_CUTOFF")
    # 新包明确区分预测截点与稍后的制包时间。旧包没有显式信息截点时，按原时间范围核验。
    if "information_cutoff" not in data and "informationCutoff" not in data:
        context = data.get("time_context", {})
        _check(isinstance(context, dict), "TIME_CONTEXT")
        for instant in (context.get("cutoff"), data.get("as_of")):
            _check(instant is None or _time(instant) == cutoff, "PACKET_CUTOFF")
    return data


def _read_full(reference, period, code):
    """回切时只锚定已有整包，不再分解一份。读历史时不依赖当前开关或当下的重跑票据。"""
    from app.services.material_file_access import physical_path

    _check(set(reference) == {"storage_format", "folder"} and isinstance(reference["folder"], str), "FULL_REF")
    base = shared.PROJECT / ".local-runs"
    relative = Path(reference["folder"])
    _check(relative.parts and not relative.anchor and ".." not in relative.parts
           and relative.as_posix() == reference["folder"] and ":" not in reference["folder"], "FULL_PATH")
    path = base / relative / "funds" / code / period / "input.json"
    _check(path.resolve() == path and path.is_relative_to(base), "FULL_PATH")
    data = json.loads(physical_path(path).read_bytes())
    _check(isinstance(data, dict) and set(data) == {"hash", "payload"}
           and digest(data["payload"]) == data["hash"] and isinstance(data["payload"], dict)
           and "storage_format" not in data["payload"], "FULL_FILE")
    return data["payload"]


def _restore(value, scope, owner_hash, *, allow_files=False):
    _header(value)
    _check(all(value[key] == expected for key, expected in scope.items()), "BINDING")
    packets = {}
    with shared.shared_reads():
        for period, record in value["periods"].items():
            _check(isinstance(record, dict) and set(record) == {"packet_hash", "reference"}
                   and isinstance(record["reference"], dict)
                   and record["reference"].get("storage_format") in (shared.FORMAT, FULL_FILE), "PERIOD_RECORD")
            ref = record["reference"]
            if ref["storage_format"] == FULL_FILE:
                _check(allow_files, "FULL_STORE")
                packet = _read_full(ref, period, scope["fund_code"])
            else:
                packet = shared.unpack_packet(ref)
            _check(digest(packet) == record["packet_hash"], "PACKET_HASH")
            _packet(packet, period, scope, owner_hash)
            packets[period] = packet
    return packets


def freeze_manifest(*, owner_hash, batch_id, fund_code, cutoff, published_at, model_version, rule_version,
                    calculation_version, references, packets, pending, root=None, release_evidence=None,
                    source_root=None, full_directory=None):
    """校验所有输入，依次保存基础对象和周期差异。只有完整还原成功才发布不可变清单。"""
    scope = _scope(owner_hash, batch_id, fund_code, cutoff)
    metadata = dict(scope, format=FORMAT, published_at=published_at, model_version=model_version,
                    rule_version=rule_version, calculation_version=calculation_version,
                    references=references, pending=pending)
    _header(dict(metadata, periods=packets))
    manifests, backend = _stores(root)
    prepared, bases, periods = {}, {}, {}
    origin = _stores(source_root)[1] if source_root is not None else None
    # 外部已存的 R02 引用仍从其原仓库读取。显式隔离目录只接收绑定后的完整快照。
    with shared.isolated_objects(origin), shared.shared_reads():
        for period, source in packets.items():
            packet = resolve_packet(source, release_evidence=release_evidence)
            data = _packet(packet, period, scope, owner_hash)
            prepared[period] = packet, data
            # 同一仓库内的旧引用已经逐层验过。即使旧版的分组方式不同，也直接沿用其原始编号。
            if source_root == root and source.get("storage_format") in {shared.FORMAT, materials.FORMAT}:
                bases.setdefault(digest(data), source["manifest"])
    if full_directory is not None:
        # 仅原入口中已核验的单基金或独立重跑可引用原整包，显式隔离仓库不能读取业务路径。
        _check(root is None and source_root is None, "FULL_STORE")
        directory = Path(full_directory).absolute()
        folder = directory.relative_to(shared.PROJECT / ".local-runs").as_posix()
        for period, (packet, data) in prepared.items():
            verified = shared.verified_batch(directory, fund_code=fund_code, owner_hash=owner_hash,
                                             window=data.get("planning_window") or data.get("window"))
            _check(verified == batch_id, "FULL_BATCH")
            periods[period] = dict(packet_hash=digest(packet), reference=dict(storage_format=FULL_FILE, folder=folder))
        value = dict(metadata, periods=periods)
        _restore(value, scope, owner_hash, allow_files=True)
        return manifests.put(value, kind="manifests")
    with shared.isolated_objects(backend):
        with shared.shared_reads():
            for period, (packet, data) in prepared.items():
                key = digest(data)
                if key not in bases:
                    bases[key] = shared.store_data(data, pack_small=True)
                periods[period] = dict(packet_hash=digest(packet),
                                       reference=shared.packet_reference(packet, bases[key]))
        value = dict(metadata, periods=periods)
        # 这里没有复用拆包时的缓存。引用对象在提交前丢失或改变，不能生成成功清单。
        _restore(value, scope, owner_hash)
        return manifests.put(value, kind="manifests")


def read_manifest(manifest_id, *, owner_hash, batch_id, fund_code, cutoff, root=None):
    """必须同时提供固定清单编号和完整业务范围。不按目录顺序或最新版本补缺。"""
    scope = _scope(owner_hash, batch_id, fund_code, cutoff)
    manifests, backend = _stores(root)
    value = manifests.get(_hash(manifest_id), kind="manifests")
    with shared.isolated_objects(backend):
        packets = _restore(value, scope, owner_hash, allow_files=root is None)
    return {**{k: v for k, v in value.items() if k != "binding"}, "manifest_id": manifest_id, "packets": packets}
