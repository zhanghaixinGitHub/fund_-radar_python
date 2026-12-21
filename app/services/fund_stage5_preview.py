"""从核过的 F04 对照包生成模型预览。只在内存转换，四期复用同一份，绝不作为发布凭据。"""

from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_f04_archive import require, size
from app.services.fund_stage5_context import comparison_status, safe_output

_DIRECT = ("fund", "cutoff", "batch", "targets", "templates", "specialty_gaps", "metrics", "coverage",
           "holding", "rating", "previous", "needs_review")
_LOCAL = {"version", "receipt", "source_version", "raw_sha256", "uses"}
_LISTS = ("blocked", "weaker", "unresolved", "risks", "required", "verified")


def _map_links(source, replace):
    def links(seq):
        return [replace.get(x, x) for x in seq]

    impacts = {k: {name: links(v) if name in _LISTS else v for name, v in group.items()}
               for k, group in source["impacts"].items()}
    changes = {k: links(v) if k in ("added", "retired", "revised") else v for k, v in source["changes"].items()}
    return dict(impacts=impacts, changes=changes, pending=links(source["pending"]))


def preview(packet, *, trial_checked):
    """证据号只在指定 packet_hash 内有效。把重复的长事项编号改为可逆短号，另列原件编号。"""
    require(packet["version"] == "F04_SHADOW_V2" and packet["comparison_only"] is True
            and packet["evidence_eligible"] is False, "PREVIEW_SCOPE")
    compact = dict(version="T17_PREVIEW_V1", packet_hash=digest(packet), comparison_only=True, evidence_eligible=False,
                   **{k: packet[k] for k in _DIRECT}, decision=comparison_status(packet, trial_checked=trial_checked))
    # 本地有完整身份证明与各分区哈希。保留可查证的来源、日期、单位、证据号及每个风险条件。
    compact["ordinary"] = {k: v for k, v in packet["ordinary"].items() if k not in {"sections", "unmapped_hash"}}
    evidence, by_key = {}, {}
    for number, entry in packet["evidence"].items():
        evidence[number] = {k: v for k, v in entry.items() if k not in _LOCAL}
        for key in entry["uses"]:
            require(key not in by_key, "PREVIEW_REUSED_ITEM")
            by_key[key] = number
    compact["evidence"] = evidence
    names = sorted(packet["details"])
    require(set(names) == set(by_key) | set(packet["gaps"]) and by_key.keys().isdisjoint(packet["gaps"]),
            "PREVIEW_ITEMS")
    ids = {name: i for i, name in enumerate(names, 1)}
    compact["item_columns"] = ["id", "field", "template", "event_at", "evidence_number"]
    compact["effect_columns"] = ["priority", "effect", "reason"]
    compact["items"] = {}
    for key in names:
        template, event, ref = packet["details"][key]
        number = by_key.get(key)
        if number:
            row = packet["evidence"][number]
            require(ref in (row["raw_sha256"], row["version"], row["source_version"]), "PREVIEW_REFERENCE")
        else:
            row = packet["gaps"][key]
            require(template == row["template"] and ref is None, "PREVIEW_GAP")
        require(template in packet["templates"], "PREVIEW_TEMPLATE")
        compact["items"][str(ids[key])] = [key, row["field"], template, event, number]
    compact.update(_map_links(packet, ids))
    # 压缩后逐项反查，避免不同周期同名条件、专项风险和普通缺口串号。
    back = _map_links(compact, {v: k for k, v in ids.items()})
    require(all(canonical(v) == canonical(packet[k]) for k, v in back.items()), "PREVIEW_LINKS")
    safe_output(compact)
    return compact


def measure(packet, *, trial_checked, limit):
    compact = preview(packet, trial_checked=trial_checked)
    amount = size(compact)
    require(amount <= limit, "EXPANSION_REQUIRED")
    return dict(preview_bytes=amount, preview_hash=digest(compact), decision=compact["decision"])
