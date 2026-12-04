"""数据库内按内容共用新发布的冻结证据，兼容完整旧档。"""

import json
import re
import zlib
from hashlib import sha256

from sqlalchemy import text

from app.services.direction_1d_protocol import canonical, digest

REF = "shared_packet_v1"
PARTITION_BYTES = 128_000


class ReleaseEvidence:
    def __init__(self, connection):
        self.connection = connection
        self.pending = {}
        self.loaded = {}

    def _put(self, value):
        raw = canonical(value).encode("utf-8")
        identity = sha256(raw).hexdigest()
        if identity not in self.pending:
            self.pending[identity] = zlib.compress(raw, 3)
        return identity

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
        if len(rows) != len(missing):
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_MISSING")
        for identity, encoded in rows:
            try:
                raw = zlib.decompress(encoded)
            except zlib.error as error:
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_CHANGED") from error
            if sha256(raw).hexdigest() != identity:
                raise ValueError("PREDICTION_RELEASE_EVIDENCE_CHANGED")
            self.loaded[identity] = json.loads(raw)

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

    def _unpack(self, identity):
        self._fetch([identity])
        node = self.loaded[identity]
        kind = node["kind"]
        if kind == "value":
            return node["value"]
        if kind == "fields":
            self._fetch(list(node["fields"].values()))
            return {**node["inline"], **{key: self._unpack(ref) for key, ref in node["fields"].items()}}
        if kind not in {"list", "dictionary"}:
            raise ValueError("PREDICTION_RELEASE_EVIDENCE_FORMAT_INVALID")
        self._fetch(list(node["blocks"].values()))
        values = {
            label: self.loaded[node["blocks"][ref[:2]]][ref] for label, ref in node["order"].items()
        }
        return [values[str(i)] for i in range(len(values))] if kind == "list" else values

    def write_archive(self, archive):
        if "source_packets" not in archive:
            return archive
        packets = archive["source_packets"]
        references = {}
        for key, packet in packets.items():
            raw = packet["canonical_json"]
            value = json.loads(raw)
            serialized = canonical(value) != raw
            packed = {"kind": "value", "value": raw} if serialized else self._pack(value, 3)
            references[key] = {REF: self._put(packed), "sha256": sha256(raw.encode("utf-8")).hexdigest(),
                               "serialized": serialized}
        if self.pending:
            self.connection.execute(text("""
              INSERT INTO prediction_release_evidence(content_hash, compressed_payload)
              VALUES(:identity, :payload) ON CONFLICT(content_hash) DO NOTHING
            """), [{"identity": k, "payload": v} for k, v in sorted(self.pending.items())])
            self.pending.clear()
        return {**archive, "source_packets": references}

    def read_packet(self, packet):
        if REF not in packet:
            return packet
        value = self._unpack(packet[REF])
        raw = value if packet["serialized"] else canonical(value)
        if sha256(raw.encode("utf-8")).hexdigest() != packet["sha256"]:
            raise ValueError("PREDICTION_RELEASE_PACKET_CHANGED")
        return {"canonical_json": raw}

    def read_archive(self, archive):
        if "source_packets" not in archive:
            return archive
        packets = archive["source_packets"]
        return {**archive, "source_packets": {key: self.read_packet(packet) for key, packet in packets.items()}}
