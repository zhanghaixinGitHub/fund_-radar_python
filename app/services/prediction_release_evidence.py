"""数据库内按内容共用新发布的冻结证据，兼容完整旧档与未分域的旧引用。"""

import json
import re
import zlib
from hashlib import sha256

from sqlalchemy import text

from app.services.direction_1d_protocol import canonical, digest

REF = "shared_packet_v1"
PARTITION_BYTES = 128_000
PENDING_BYTES = 4 * 1024 * 1024
_SCOPE_KEYS = {
    "version", "schema_version", "storage_format", "publication_type", "policy_hash", "access_scope",
    "owner_hash", "permission_version", "access_version", "recovery_policy", "recovery_version",
    "recovery_requirements", "retention_policy", "source_version", "license_version", "authorization_version",
    "rule_version", "model_version", "calculation_version", "extractor_version", "access_domain",
}


def _scope(archive, value):
    # 批次和日期留在原文里。共享域只绑定归属、访问条件、版式和恢复要求。
    owner = archive.get("owner_audit") or {}
    envelope = value if isinstance(value, dict) else {}
    parts = [archive, archive.get("manifest"), envelope, envelope.get("packet"), envelope.get("data")]
    return digest({
        "format": "release-evidence-v1", "codec": "zlib", "restore": "exact-json",
        "owner": owner or digest(archive.get("source_receipts", [])),
        "constraints": [{k: obj[k] for k in _SCOPE_KEYS if k in obj} if isinstance(obj, dict) else {} for obj in parts],
    })


def _size(value):
    return len(canonical(value).encode("utf-8"))


class ReleaseEvidence:
    def __init__(self, connection):
        self.connection = connection
        self.pending = {}
        self.pending_bytes = 0
        self.staged = set()
        self.loaded = {}
        self.lengths = {}
        self.inserted = set()

    def _put(self, value):
        raw = canonical({**value, "storage_scope": self.scope}).encode("utf-8")
        identity = sha256(raw).hexdigest()
        if identity not in self.staged:
            self.staged.add(identity)
            self.pending[identity] = raw
            self.pending_bytes += len(raw)
            if self.pending_bytes >= PENDING_BYTES:
                self._flush()
        return identity

    def _flush(self):
        if not self.pending:
            return
        ids = sorted(self.pending)
        present = self.connection.execute(text("""
          SELECT content_hash FROM prediction_release_evidence
          WHERE content_hash = ANY(CAST(:ids AS text[]))
        """), {"ids": ids}).all()
        missing = sorted(self.pending.keys() - {row[0] for row in present})
        if missing:
            rows = self.connection.execute(text("""
              INSERT INTO prediction_release_evidence(content_hash, compressed_payload)
              SELECT * FROM unnest(CAST(:ids AS text[]), CAST(:payloads AS bytea[]))
              ON CONFLICT(content_hash) DO NOTHING RETURNING content_hash
            """), {"ids": missing, "payloads": [zlib.compress(self.pending[k], 3) for k in missing]}).all()
            self.inserted.update(row[0] for row in rows)
        # 预查只是节省传输，不能当作摘要核验。读回必须重新取库内实际内容。
        self.pending.clear()
        self.pending_bytes = 0
        self.loaded.clear()
        self.lengths.clear()

    def _fetch(self, identities):
        for identity in identities:
            if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_ID_INVALID")
        missing = sorted(set(identities) - self.loaded.keys())
        if not missing:
            return
        rows = self.connection.execute(text("""
          SELECT content_hash, compressed_payload FROM prediction_release_evidence
          WHERE content_hash = ANY(CAST(:ids AS text[]))
        """), {"ids": missing}).all()
        if len(rows) != len(missing) or {row[0] for row in rows} != set(missing):
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_MISSING")
        for identity, encoded in rows:
            try:
                decoder = zlib.decompressobj()
                raw = decoder.decompress(encoded)
                if (not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                        or sha256(raw).hexdigest() != identity):
                    raise ValueError("PREDICTION_RELEASE_EVIDENCE_CHANGED")
                self.loaded[identity] = json.loads(raw)
                self.lengths[identity] = len(encoded)
            except (zlib.error, json.JSONDecodeError) as error:
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_CHANGED") from error

    def _split_collection(self, value):
        is_list = isinstance(value, list)
        rows = enumerate(value) if is_list else value.items()
        order, blocks = {}, {}
        for label, row in rows:
            identity = digest(row)
            blocks.setdefault(identity[:2], {})[identity] = row
            order[str(label)] = identity
        references = {key: self._put(rows) for key, rows in blocks.items()}
        return {"kind": "list" if is_list else "dictionary", "order": order, "blocks": references}

    def _pack(self, value, depth):
        if depth and isinstance(value, dict):
            inline, fields = {}, {}
            for key, item in value.items():
                if len(canonical(item).encode("utf-8")) < 8192:
                    inline[key] = item
                else:
                    fields[key] = self._put(self._pack(item, depth - 1 if key in {"input", "data"} else 0))
            return {"kind": "fields", "inline": inline, "fields": fields}
        if isinstance(value, (list, dict)) and len(canonical(value).encode("utf-8")) >= PARTITION_BYTES:
            return self._split_collection(value)
        return {"kind": "value", "value": value}

    def _unpack(self, identity, scope, depth=0):
        self._fetch([identity])
        node = self.loaded[identity]
        if depth > 4 or node.get("storage_scope") != scope:
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_SCOPE_INVALID")
        kind = node["kind"]
        if kind == "value":
            return node["value"]
        if kind == "fields":
            self._fetch(list(node["fields"].values()))
            return {**node["inline"], **{key: self._unpack(ref, scope, depth + 1)
                                        for key, ref in node["fields"].items()}}
        if kind not in {"list", "dictionary"}:
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_FORMAT_INVALID")
        self._fetch(list(node["blocks"].values()))
        values, checked = {}, set()
        for label, ref in node["order"].items():
            block = self.loaded[node["blocks"][ref[:2]]]
            if block.get("storage_scope") != scope:
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_SCOPE_INVALID")
            if ref not in checked and digest(block[ref]) != ref:
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_CHANGED")
            checked.add(ref)
            values[label] = block[ref]
        return [values[str(i)] for i in range(len(values))] if kind == "list" else values

    def write_archive(self, archive):
        if "source_packets" not in archive:
            return archive
        self.staged.clear()
        self.inserted.clear()
        references = {}
        for key, packet in archive["source_packets"].items():
            raw = packet["canonical_json"]
            value = json.loads(raw)
            self.scope = _scope(archive, value)
            serialized = canonical(value) != raw
            packed = {"kind": "value", "value": raw} if serialized else self._pack(value, 3)
            references[key] = {REF: self._put(packed), "sha256": sha256(raw.encode("utf-8")).hexdigest(),
                               "serialized": serialized}
        self._flush()
        return {**archive, "source_packets": references}

    def read_packet(self, packet, *, archive=None):
        if REF not in packet:
            return packet
        if set(packet) != {REF, "sha256", "serialized"} or not isinstance(packet["serialized"], bool):
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_FORMAT_INVALID")
        self._fetch([packet[REF]])
        scope = self.loaded[packet[REF]].get("storage_scope")
        value = self._unpack(packet[REF], scope)
        raw = value if packet["serialized"] else canonical(value)
        if sha256(raw.encode("utf-8")).hexdigest() != packet["sha256"]:
            raise ValueError("PREDICTION_RELEASE_PACKET_CHANGED")
        if scope is not None and archive is not None:
            if scope != _scope(archive, json.loads(raw) if packet["serialized"] else value):
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_SCOPE_INVALID")
        return {"canonical_json": raw}

    def read_archive(self, archive):
        if "source_packets" not in archive:
            return archive
        packets = archive["source_packets"]
        return {**archive, "source_packets": {key: self.read_packet(packet, archive=archive)
                                              for key, packet in packets.items()}}

    def receipt(self, stored, restored, views, *, reused):
        packets = stored.get("source_packets", {})
        shared = sum(REF in packet for packet in packets.values())
        mode = "FULL" if not shared else "SHARED" if shared == len(packets) else "MIXED"
        facts = {}
        for key, packet in restored.get("source_packets", {}).items():
            value = json.loads(packet["canonical_json"])
            facts[key] = digest(value["data"] if isinstance(value, dict) and "data" in value else value)
        archive_bytes, view_bytes = _size(stored), _size(views)
        if self.staged and self.staged != self.lengths.keys():
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_READBACK_MISMATCH")
        new_bytes = sum(self.lengths[k] for k in self.inserted)
        return {
            "mode": mode, "fact_hashes": facts, "objects": len(self.lengths),
            "inserted": len(self.inserted), "reused": len(self.lengths) - len(self.inserted),
            "full_archive_bytes": _size(restored), "archive_bytes": archive_bytes, "views_bytes": view_bytes,
            "compressed_bytes": sum(self.lengths.values()), "new_compressed_bytes": new_bytes,
            "new_payload_bytes": 0 if reused else archive_bytes + view_bytes + new_bytes,
        }
