"""R04 有界复查。只接收同一个只读事务中已经抽到的行，报告不含正文、行号或摘要。"""

import json
import re
import zlib
from collections import Counter, deque
from hashlib import sha256

MATERIAL = "material_extracted_content"
PAGE = "material_page_representation"
RELEASE = "prediction_review_v2_release"
EVIDENCE = "prediction_release_evidence"
BINARY = {MATERIAL: "extracted_data", PAGE: "extracted_text"}
ARCHIVE_LIMIT = 256 * 1024
ARCHIVES = 2
ROOTS_PER_RELEASE = 12
MAX_OBJECTS = 32
MAX_PARENTS = 12
BINARY_PER_TABLE = 4

# 只送出类型计数和最多 12 个格式合格的引用号。不返回来源包、账户或业务正文。
RELEASE_SQL = f"""
SELECT CASE WHEN pg_column_size(archive) <= {ARCHIVE_LIMIT} THEN
  jsonb_build_object(
    'packets', jsonb_array_length(jsonb_path_query_array(archive, '$.source_packets.*.type()')),
    'legacy', jsonb_array_length(jsonb_path_query_array(archive, '$.source_packets.*.canonical_json.type()')),
    'shared', jsonb_array_length(jsonb_path_query_array(archive, '$.source_packets.*.shared_packet_v1.type()')),
    'roots', jsonb_path_query_array(
      jsonb_path_query_array(archive,
        '$.source_packets.*.shared_packet_v1 ? (@.type() == "string" && @ like_regex "^[0-9a-f]{{64}}$")'),
      '$[0 to {ROOTS_PER_RELEASE - 1}]')
  ) END AS metadata
FROM ONLY public.{RELEASE} WHERE ctid=CAST(:key AS tid) LIMIT 1
"""
PARENT_SQL = f"SELECT 1 AS present FROM ONLY public.{MATERIAL} WHERE source_hash=:key LIMIT 1"
EVIDENCE_SQL = f"""
SELECT CASE WHEN octet_length(compressed_payload) <= :maximum THEN compressed_payload END AS value
FROM ONLY public.{EVIDENCE} WHERE content_hash=:key LIMIT 1
"""


def _lookup(execute, sql, table, key, *, index=None, **params):
    """只允许定点 TID 或指定主键等值查找。先审计划，不执行 EXPLAIN ANALYZE。"""
    params["key"] = key
    plan = execute("EXPLAIN (FORMAT JSON) " + sql, **params).scalar_one()[0]["Plan"]
    children = plan.get("Plans", [])
    if plan.get("Node Type") != "Limit" or len(children) != 1:
        raise ValueError("UNBOUNDED_REFERENCE_LOOKUP")
    access = children[0]
    if access.get("Relation Name") != table or access.get("Plans"):
        raise ValueError("UNBOUNDED_REFERENCE_LOOKUP")
    if index:
        if (access.get("Node Type") not in {"Index Scan", "Index Only Scan"}
                or access.get("Index Name") != table + "_pkey"
                or not re.search(r"\b" + index + r"\b.*=", access.get("Index Cond", ""))):
            raise ValueError("UNBOUNDED_REFERENCE_LOOKUP")
    elif access.get("Node Type") != "Tid Scan" or "ctid =" not in access.get("TID Cond", ""):
        raise ValueError("UNBOUNDED_REFERENCE_LOOKUP")
    return execute(sql, **params).mappings().one_or_none()


def _valid(key):
    return isinstance(key, str) and re.fullmatch("[0-9a-f]{64}", key) is not None


def _decode(encoded, expected_hash, limit):
    if encoded is None or len(encoded) > limit:
        return "compressed_over_limit", None
    try:
        stream = zlib.decompressobj()
        raw = stream.decompress(encoded, limit + 1)
    except zlib.error:
        return "invalid_compression", None
    if len(raw) > limit:
        return "expanded_over_limit", None
    if not stream.eof or stream.unused_data or stream.unconsumed_tail:
        return "invalid_compression", None
    if sha256(raw).hexdigest() != expected_hash:
        return "digest_mismatch", None
    return "verified", raw


def _references(raw, block):
    value = json.loads(raw)
    if not isinstance(value, dict) or ("storage_scope" in value and not _valid(value["storage_scope"])):
        raise ValueError("INVALID_OBJECT")
    if block:
        return []  # 大集合块内的每行是业务值，不把业务字段当作引用。
    kind = value.get("kind")
    if kind == "value" and "value" in value:
        return []
    if kind == "fields":
        refs = value.get("fields")
    elif kind in {"list", "dictionary"}:
        refs = value.get("blocks")
    else:
        raise ValueError("INVALID_OBJECT")
    if not isinstance(refs, dict) or not all(_valid(key) for key in refs.values()):
        raise ValueError("INVALID_REFERENCES")
    return [(key, kind != "fields") for key in refs.values()]


def _material_checks(execute, samples, budget, max_value):
    parent_keys = list(dict.fromkeys(r["parent_key"] for r in samples[PAGE]))
    parents = Counter()
    for key in parent_keys[:MAX_PARENTS]:
        found = _lookup(execute, PARENT_SQL, MATERIAL, key, index="source_hash")
        parents["present" if found else "missing"] += 1
    parents["distinct_sampled"] = len(parent_keys)
    parents["not_checked"] = max(0, len(parent_keys) - MAX_PARENTS)
    result = {"page_parents": dict(parents)}
    for name, field in BINARY.items():
        counts = Counter()
        sql = (f"SELECT CASE WHEN octet_length({field}) <= :maximum THEN {field} END AS value "
               f"FROM ONLY public.{name} WHERE ctid=CAST(:key AS tid) LIMIT 1")
        candidates = sorted(samples[name], key=lambda row: row["compressed_bytes"])
        for row in candidates[:BINARY_PER_TABLE]:
            if row["compressed_bytes"] > max_value or row["compressed_bytes"] > budget:
                break
            item = _lookup(execute, sql, name, row["locator"], maximum=max_value)
            if item is None:
                counts["missing"] += 1
                continue
            budget -= len(item["value"] or b"")
            status, _ = _decode(item["value"], row["saved_hash"], max_value)
            counts[status] += 1
        counts["not_checked"] = len(candidates) - sum(counts.values())
        result[name] = dict(counts)
    return result, budget


def _releases(execute, rows):
    counts = Counter()
    pending = []
    candidates = [row for row in rows if row["archive_bytes"] <= ARCHIVE_LIMIT]
    counts["over_limit"] = len(rows) - len(candidates)
    counts["eligible_not_checked"] = max(0, len(candidates) - ARCHIVES)
    for row in candidates[-ARCHIVES:]:
        data = _lookup(execute, RELEASE_SQL, RELEASE, row["locator"])
        if not data or not data["metadata"]:
            counts["unavailable"] += 1
            continue
        meta = data["metadata"]
        roots = meta["roots"]
        if (not all(_valid(key) for key in roots) or min(meta["shared"], ROOTS_PER_RELEASE) != len(roots)
                or meta["legacy"] + meta["shared"] != meta["packets"]):
            counts["inconsistent_metadata"] += 1
            continue
        counts["checked"] += 1
        counts["packets"] += meta["packets"]
        counts["shared_packets"] += meta["shared"]
        counts["legacy_packets"] += meta["legacy"]
        counts["unexamined_references"] += meta["shared"] - len(roots)
        if meta["shared"] and meta["legacy"]:
            counts["mixed_archives"] += 1
        elif meta["shared"]:
            counts["reference_archives"] += 1
        elif meta["legacy"]:
            counts["legacy_archives"] += 1
        else:
            counts["without_source_packets"] += 1
        pending.extend(roots)
    counts["distinct_sampled_roots"] = len(set(pending))
    counts["repeated_root_references"] = len(pending) - len(set(pending))
    return dict(counts), pending


def _evidence_checks(execute, roots, budget, max_value):
    queue = deque((key, False) for key in dict.fromkeys(roots))
    seen = set()
    counts = Counter()
    if roots and not execute("SELECT to_regclass('public.prediction_release_evidence')").scalar_one():
        return {"missing_table": True, "not_checked": len(queue)}, budget
    while queue and len(seen) < MAX_OBJECTS and budget >= max_value:
        key, block = queue.popleft()
        if key in seen:
            continue
        seen.add(key)
        row = _lookup(execute, EVIDENCE_SQL, EVIDENCE, key, index="content_hash", maximum=max_value)
        if row is None:
            counts["missing"] += 1
            continue
        budget -= len(row["value"] or b"")
        status, raw = _decode(row["value"], key, max_value)
        if raw is None:
            counts[status] += 1
            continue
        try:
            links = _references(raw, block)
        except (ValueError, TypeError, RecursionError):
            counts["invalid_object"] += 1
            continue
        counts["verified"] += 1
        counts["child_references_observed"] += len(links)
        queue.extend(links)
    counts["lookups"] = len(seen)
    counts["not_checked"] = len({key for key, _ in queue} - seen)
    return dict(counts), budget


def verify_links(execute, samples, *, max_value, max_total):
    initial = sum(row["compressed_bytes"] for name in BINARY for row in samples[name]
                  if row["checked_hash"] is not None)
    materials, budget = _material_checks(execute, samples, max_total - initial, max_value)
    releases, roots = _releases(execute, samples[RELEASE])
    objects, remaining = _evidence_checks(execute, roots, budget, max_value)
    return {
        "limits": {"material_readbacks_per_table": BINARY_PER_TABLE, "page_parent_lookups": MAX_PARENTS,
                   "archives": ARCHIVES, "archive_stored_bytes": ARCHIVE_LIMIT,
                   "roots_per_archive": ROOTS_PER_RELEASE, "evidence_lookups": MAX_OBJECTS,
                   "binary_bytes_per_value_before_and_after_expansion": max_value},
        "binary_bytes_used_including_base_scan": max_total - remaining,
        "release_sample": releases, "evidence_objects": objects, "materials": materials,
        "coverage": "SAMPLE_ONLY",
        "notes": ["只在服务器内检查有界归档的来源包类型与根引用，不返回业务原文。优先样本末端的小归档。",
                  "只按主键检查抽中页面的来源登记，按体积最小优先核对提取件和页面解压摘要。",
                  "父对象超限时，其下级引用数量未知。未验证整包恢复、访问归属或所有引用，不能据此清理。"],
    }
