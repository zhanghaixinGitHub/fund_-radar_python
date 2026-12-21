"""按账户和基金维护不可变档案。只存差异、字段索引与受限摘要，不复制整份冻结输入。"""

import json
from pathlib import Path
from uuid import uuid4

from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import hashed
from app.services.fund_evidence_manifest import _Store
from app.services.material_file_access import file_write_lock


def require(ok, reason):
    if not ok:
        raise ValueError("F04_" + reason)


def size(value):
    return len(canonical(value).encode())


def subject(scope):
    keys = scope.keys()
    return digest([keys["owner_hash"], keys["fund_code"]])


def changes(old, new):
    """本轮没有重新核过的旧字段保留历史索引，不自动沿用。"""
    return dict(added=sorted(new.keys() - old.keys()), retired=sorted(old.keys() - new.keys()),
                revised=sorted(k for k in new.keys() & old.keys() if old[k] != new[k]),
                same=sum(old[k] == new[k] for k in new.keys() & old.keys()))


class Archive:
    """先发布不可变档案，读回后才切换本账户的小指针。业务发布与此对照档案互不依赖。"""

    def __init__(self, root):
        self.root = Path(root).absolute()
        check_object_path(self.root)
        require(self.root.drive.casefold() == "d:" or not self.root.drive, "STORAGE_ROOT")

    def _location(self, scope):
        folder = self.root / subject(scope)
        pointer = folder / "head.json"
        lock = folder / "write.lock"
        check_object_path(self.root, folder, pointer, lock)
        return _Store(folder), pointer, lock

    @staticmethod
    def _head(path):
        if not path.exists():
            return None
        require(path.stat().st_size <= 256, "HEAD")
        item = json.loads(path.read_bytes())
        require(set(item) == {"id", "hash"} and digest(item["id"]) == item["hash"], "HEAD")
        return hashed(item["id"])

    def _read(self, scope, identity):
        store, _, _ = self._location(scope)
        record = store.get(hashed(identity), kind="manifests")
        require(record["subject"] == subject(scope) and record["version"] == "F04_PROFILE_V1", "PROFILE_OWNER")
        return record

    def _fields(self, scope, record):
        store, _, _ = self._location(scope)
        return {k: store.get(key) for k, key in record["fields"].items()}

    def versions(self, scope, identity, *, limit=10):
        """只供已核账户查某字段的生效历史。当前事实从本轮独立回执读，禁止沿用历史值补缺。"""
        require(type(limit) is int and 1 <= limit <= 50, "PAGE_SIZE")
        items = []
        while identity and len(items) < limit:
            record = self._read(scope, identity)
            require(record["cutoff"] <= scope.keys()["cutoff"], "PROFILE_TIME")
            items.append(dict(id=identity, cutoff=record["cutoff"], manifest=record["manifest"],
                              changes=record["changes"], fields=self._fields(scope, record)))
            identity = record["previous"]
        return dict(items=items, cursor=identity)

    def save(self, scope, manifest, fields, brief, *, limit=None):
        """同一批次固定内容。迟到旧批次和未显式更正的不同版本均不能冲掉最新指针。"""
        store, head, lock = self._location(scope)
        keys = scope.keys()
        require(brief["comparison_only"] is True and brief["binding"] == digest(keys)
                and brief["manifest"] == hashed(manifest), "BRIEF_SCOPE")
        # 每个事实按内容版本保存一次，核对时间及本轮回执保留在已绑定的清单中。
        versions = {k: digest(v) for k, v in fields.items()}
        with file_write_lock(lock, timeout_error="F04_PROFILE_BUSY"):
            current = self._head(head)
            prior = self._read(scope, current) if current else None
            if prior and prior["batch"] == digest(keys["batch_id"]):
                require(prior["manifest"] == manifest and prior["cutoff"] == keys["cutoff"]
                        and prior["fields"] == versions and prior["brief_hash"] == digest(brief), "BATCH_CHANGED")
                for key in versions.values():
                    store.get(key)
                return current, prior["changes"]
            require(not prior or prior["cutoff"] < keys["cutoff"], "PROFILE_TIME")
            delta = changes(prior["fields"] if prior else {}, versions)
            sections = {}
            if brief.get("version") == "F04_SHADOW_V2":
                # 除逐项已核原件外，单列缺口、反证和普通分区相对上版的变化，前版值不自动沿用。
                sections = {k: digest(brief[k]) for k in ("metrics", "impacts", "specialty_gaps", "gaps",
                            "templates", "pending", "rating", "previous", "holding", "ordinary", "targets")}
                delta["sections"] = changes(prior.get("sections", {}) if prior else {}, sections)
            if limit:
                candidate = dict(profile="0" * 64, changes=delta, **brief)
                require(size(candidate) <= limit, "EXPANSION_REQUIRED")
                if sections:
                    from app.services.fund_stage5_preview import measure

                    measure(candidate, trial_checked=False, limit=limit)
            for k, value in fields.items():
                require(store.put(value) == versions[k], "PROFILE_FIELD")
            record = dict(version="F04_PROFILE_V1", subject=subject(scope), batch=digest(keys["batch_id"]),
                          cutoff=keys["cutoff"], manifest=manifest, previous=current, fields=versions,
                          changes=delta, brief_hash=digest(brief))
            if sections:
                record["sections"] = sections
            identity = store.put(record, kind="manifests")
            require(self._read(scope, identity) == record, "PROFILE_READBACK")
            raw = canonical(dict(id=identity, hash=digest(identity))).encode()
            temp = head.with_name(uuid4().hex + ".tmp")
            with temp.open("xb") as handle:
                handle.write(raw)
            require(self._head(temp) == identity, "PROFILE_READBACK")
            temp.replace(head)
            require(self._head(head) == identity, "PROFILE_READBACK")
            return identity, delta

    def compare(self, scope, identity, brief, fields):
        record = self._read(scope, identity)
        require(record["batch"] == digest(scope.batch_id) and record["cutoff"] == scope.keys()["cutoff"]
                and record["brief_hash"] == digest(brief) and record["manifest"] == brief["manifest"]
                and brief["binding"] == digest(scope.keys()), "BRIEF_CHANGED")
        require(self._fields(scope, record) == fields, "FIELD_CHANGED")
        return record["changes"]
