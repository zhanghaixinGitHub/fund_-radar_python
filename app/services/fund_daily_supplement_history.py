"""两份每日补件清单按变化留档，通过原路径读回完整内容。"""

import re
from pathlib import Path

from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import read, save
from app.services.material_file_access import file_write_lock, physical_path

POINTER = "DAILY_SUPPLEMENT_HISTORY_POINTER_V1"
VERSION = "DAILY_SUPPLEMENT_HISTORY_VERSION_V1"
ROW_FIELDS = {"source-rechecks.json": "items", "supplement-tasks.json": "tasks"}
MAX_DELTAS = 24


def _row_key(row):
    return canonical([row["fund_code"], row["field"], row.get("required_date")])


def _rows(rows):
    if not isinstance(rows, list):
        raise ValueError("SUPPLEMENT_HISTORY_ROWS_INVALID")
    indexed = {_row_key(row): row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError("SUPPLEMENT_HISTORY_ROWS_AMBIGUOUS")
    return indexed


def _apply(base, row_field, patch):
    rows = _rows(base[row_field])
    for key in patch["remove"]:
        del rows[key]
    rows.update(_rows(patch["upsert"]))
    order = patch.get("order", list(rows))
    if len(order) != len(rows) or set(order) != rows.keys():
        raise ValueError("SUPPLEMENT_HISTORY_ORDER_INVALID")
    return {**patch["header"], row_field: [rows[key] for key in order]}


def _patch(previous, current, row_field):
    try:
        old = _rows(previous[row_field])
        new = _rows(current[row_field])
    except (ValueError, TypeError, KeyError, AttributeError):
        # 旧记录可能有不带身份的行或重复业务键。完整保存仍能准确读回。
        return None
    removed = [key for key in old if key not in new]
    changed = [row for key, row in new.items() if key not in old or old[key] != row]
    patch = {
        "header": {key: value for key, value in current.items() if key != row_field},
        "remove": removed,
        "upsert": changed,
    }
    if [key for key in old if key in new] + [key for key in new if key not in old] != list(new):
        patch["order"] = list(new)
    return patch


def _archive_path(directory, identity):
    if not isinstance(identity, str) or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("SUPPLEMENT_HISTORY_VERSION_INVALID")
    return directory / "versions" / (identity + ".json")


def _stored(path):
    return read(path, resolve_shared=False, resolve_history=False)


def _load(directory, name, identity, *, remaining=MAX_DELTAS):
    node = _stored(_archive_path(directory, identity))
    if not isinstance(node, dict) or node.get("source_file") != name:
        raise ValueError("SUPPLEMENT_HISTORY_SOURCE_MISMATCH")
    if node.get("storage_format") != VERSION:
        value = node["value"]
        return value, 0
    depth = node.get("depth")
    if type(depth) is not int or not 0 <= depth <= remaining:
        raise ValueError("SUPPLEMENT_HISTORY_CHAIN_INVALID")
    if depth == 0:
        return node["value"], 0
    base, base_depth = _load(directory, name, node["parent"], remaining=depth - 1)
    if base_depth + 1 != depth:
        raise ValueError("SUPPLEMENT_HISTORY_CHAIN_INVALID")
    return _apply(base, ROW_FIELDS[name], node["patch"]), depth


def _checked_version(directory, name, identity):
    value, depth = _load(directory, name, identity)
    if digest({"source_file": name, "value": value}) != identity:
        raise ValueError("SUPPLEMENT_HISTORY_VERSION_CHANGED")
    return value, depth


def unpack_history(path, record):
    if not isinstance(record, dict):
        return record
    mode = record.get("storage_format")
    if mode not in (POINTER, VERSION):
        raise ValueError("SUPPLEMENT_HISTORY_FORMAT_INVALID")
    path = Path(path)
    name = record.get("source_file")
    if name not in ROW_FIELDS:
        raise ValueError("SUPPLEMENT_HISTORY_SOURCE_INVALID")
    if mode == POINTER and path.name == name:
        return _checked_version(path.parent, name, record.get("version"))[0]
    if mode == VERSION and path.parent.name == "versions":
        value, _ = _checked_version(path.parent.parent, name, path.stem)
        return {"source_file": name, "value": value}
    raise ValueError("SUPPLEMENT_HISTORY_PATH_INVALID")


def _store_version(directory, name, value, previous=None, *, parent=None, depth=0):
    identity = digest({"source_file": name, "value": value})
    path = _archive_path(directory, identity)
    if physical_path(path).is_file():
        _checked_version(directory, name, identity)
        return identity
    node = {"storage_format": VERSION, "source_file": name, "depth": 0, "value": value}
    row_field = ROW_FIELDS[name]
    if parent is not None and depth < MAX_DELTAS and (patch := _patch(previous, value, row_field)) is not None:
        if (len(canonical(patch).encode("utf-8")) * 5 < len(canonical(value).encode("utf-8")) * 4
                and digest(_apply(previous, row_field, patch)) == digest(value)):
            node = {"storage_format": VERSION, "source_file": name, "depth": depth + 1,
                    "parent": parent, "patch": patch}
    save(path, node)
    return identity


def save_listing(path, value):
    """先保存有校验的完整版本或变化，再原子切换当前清单。"""
    path = Path(path)
    name = path.name
    if name not in ROW_FIELDS:
        raise ValueError("SUPPLEMENT_HISTORY_SOURCE_INVALID")
    value_hash = digest(value)
    with file_write_lock(path.with_name("." + name + ".lock"), timeout_error="SUPPLEMENT_HISTORY_BUSY"):
        parent, previous, depth = None, None, 0
        if physical_path(path).is_file():
            stored = _stored(path)
            if isinstance(stored, dict) and stored.get("storage_format") == POINTER:
                if stored.get("source_file") != name:
                    raise ValueError("SUPPLEMENT_HISTORY_SOURCE_MISMATCH")
                parent = stored.get("version")
                # 内容摘要包含清单名，等值时也确认旧版本仍然能读。
                previous, depth = _checked_version(path.parent, name, parent)
                if parent == digest({"source_file": name, "value": value}):
                    return value_hash
            else:
                previous = stored
                parent = _store_version(path.parent, name, previous)
        identity = _store_version(path.parent, name, value, previous, parent=parent, depth=depth)
        save(path, {"storage_format": POINTER, "source_file": name, "version": identity}, replace=True)
        return value_hash
