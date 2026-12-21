"""只读观察业务库与 Docker 共用虚拟盘。两个口径均不计入三只基金的物理增量。"""

import hashlib
import os
import stat
from datetime import datetime
from pathlib import Path

from sqlalchemy import event, text

from app.db.session import get_nav_preview_engine
from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_storage import _allocation

_ROLES = ("python", "java")
_LIMIT = 384
_DB_SIZE = text("""
    SELECT d.datname, d.oid, pg_database_size(d.oid) AS bytes,
           CASE WHEN has_function_privilege('pg_catalog.pg_control_system()', 'EXECUTE')
                THEN (SELECT system_identifier::text FROM pg_catalog.pg_control_system())
                ELSE pg_postmaster_start_time()::text END AS cluster_id
    FROM pg_catalog.pg_database d WHERE d.datname = current_database()
""")
# 限定 public 下的普通表、分区叶表和物化视图。读文件大小，不扫描业务行或汇总父分区。
_TABLE_SIZES = text("""
    WITH targets AS MATERIALIZED (
        SELECT oid, relname FROM pg_catalog.pg_class
        WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'm')
        ORDER BY relname LIMIT :limit
    )
    SELECT oid, relname, pg_table_size(oid) AS table_bytes, pg_indexes_size(oid) AS index_bytes
    FROM targets ORDER BY relname
""")


def _number(n):
    return type(n) is int and n >= 0


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _engine(role):
    if role == "python":
        return get_nav_preview_engine()
    from app.commands.holding_advice_inventory import core_engine

    engine = core_engine()

    @event.listens_for(engine, "do_connect")
    def _limit_connect(dialect, conn_rec, args, kwargs):
        kwargs["connect_timeout"] = 5

    return engine


def _database(role):
    engine = _engine(role)
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL lock_timeout = '500ms'"))
            db = conn.execute(_DB_SIZE).mappings().one()
            rows = conn.execute(_TABLE_SIZES, {"limit": _LIMIT + 1}).mappings().all()
    finally:
        if role == "java":
            engine.dispose()
    if not _number(db["bytes"]):
        raise ValueError("DATABASE_SIZE_UNKNOWN")
    # 只留可比性标记。无权读取集群编号时，实例重启后重新取基线。
    identity = f"{db['cluster_id']}|{db['oid']}|{db['datname']}"
    tables = {row["relname"]: [row["oid"], row["table_bytes"], row["index_bytes"]] for row in rows[:_LIMIT]}
    issue = "TABLE_LIMIT" if len(rows) > _LIMIT else None
    if not tables or any(not all(map(_number, values)) for values in tables.values()):
        issue = "TABLE_SIZE_UNKNOWN"
    return {
        "id": hashlib.sha256(identity.encode()).hexdigest()[:32],
        "logical_bytes": db["bytes"], "tables": tables, "error": issue,
        "table_bytes": None if issue else sum(t[1] for t in tables.values()),
        "index_bytes": None if issue else sum(t[2] for t in tables.values()),
    }


def _disk_paths():
    """只查 Docker 注册的 WSL 目录。新版数据盘在 main 的同级 disk，旧版单独注册。"""
    if os.name != "nt":
        return {}
    import winreg

    roots = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as key:
        for i in range(min(winreg.QueryInfoKey(key)[0], 64)):
            with winreg.OpenKey(key, winreg.EnumKey(key, i)) as item:
                try:
                    name = winreg.QueryValueEx(item, "DistributionName")[0]
                except FileNotFoundError:
                    continue
                if name not in ("docker-desktop", "docker-desktop-data"):
                    continue
                root = Path(winreg.QueryValueEx(item, "BasePath")[0].removeprefix("\\\\?\\"))
                if root.is_absolute() and len(root.drive) == 2 and ".." not in root.parts:
                    roots[name] = root
    main, data = roots.get("docker-desktop"), roots.get("docker-desktop-data")
    paths = {}
    if main:
        paths["main"] = main / "ext4.vhdx"
    if data:
        paths["data"] = data / "ext4.vhdx"
    elif main and main.name.lower() == "main":
        paths["data"] = main.parent / "disk" / "docker_data.vhdx"
    return paths


def _virtual_disk():
    files, errors = {}, []
    paths = _disk_paths()
    for name in ("main", "data"):
        if name not in paths:
            errors.append(f"{name}.UNLOCATED")
            continue
        path = paths[name]
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or not info.st_ino or path.resolve(strict=True) != path
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                errors.append(f"{name}.UNVERIFIED_FILE")
                continue
            size = _allocation(path, info)
            after = path.lstat()
            if not _number(size) or (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino):
                errors.append(f"{name}.ALLOCATION_UNKNOWN")
                continue
            files[name] = {"id": f"{info.st_dev}:{info.st_ino}", "drive": path.drive.upper(), "allocated_bytes": size}
        except (FileNotFoundError, PermissionError) as exc:
            errors.append(f"{name}.{type(exc).__name__}")
    unique = {f["id"]: f["allocated_bytes"] for f in files.values()}
    if len(unique) < len(files):
        errors.append("DUPLICATE_FILE")
    return {"files": files, "allocated_bytes": None if errors else sum(unique.values()), "errors": errors}


def _status(errors, observed):
    return "OK" if not errors else "PARTIAL" if observed else "MISSING"


def sample():
    """失败只留范围和错误类型，避免把连接参数、原始异常和本机用户路径带进日报。"""
    started = datetime.now(ZONE).isoformat()
    databases, errors = {}, []
    for role in _ROLES:
        try:
            row = _database(role)
        except Exception as exc:
            if isinstance(exc, OSError) and not isinstance(
                exc, (FileNotFoundError, PermissionError, ConnectionError, TimeoutError)
            ):
                raise
            row = {"logical_bytes": None, "table_bytes": None, "index_bytes": None,
                   "tables": {}, "error": type(exc).__name__}
        databases[role] = row
        if row["error"]:
            errors.append(f"{role}.{row['error']}")
    if databases["python"].get("id") and databases["python"]["id"] == databases["java"].get("id"):
        errors.append("DUPLICATE_DATABASE")
    try:
        disk = _virtual_disk()
    except (FileNotFoundError, PermissionError) as exc:
        disk = {"files": {}, "allocated_bytes": None, "errors": [type(exc).__name__]}
    errors.extend(f"virtual_disk.{e}" for e in disk["errors"])
    observed = disk["files"] or any(_number(db["logical_bytes"]) for db in databases.values())
    return {
        "schema_version": 1, "started_at": started, "finished_at": datetime.now(ZONE).isoformat(),
        "status": _status(errors, observed), "errors": errors, "databases": databases, "virtual_disk": disk,
        "table_fields": ["oid", "table_bytes", "index_bytes"], "table_limit": _LIMIT,
        "scope": "public 表含附属大字段，索引另列。其他差额含系统表和采样时差。"
                 "两库及 Docker 虚拟盘供多任务共用，均不归入三只基金。",
    }


def _db_delta(first, last):
    result = {"logical_delta_bytes": None, "table_delta_bytes": None, "index_delta_bytes": None,
              "other_delta_bytes": None, "changed_tables": {}}
    if not all(isinstance(d.get("id"), str) and d["id"] and _number(d.get("logical_bytes")) for d in (first, last)):
        return result, "MISSING"
    if first["id"] != last["id"]:
        return result, "IDENTITY_CHANGED"
    result["logical_delta_bytes"] = last["logical_bytes"] - first["logical_bytes"]
    a, b = first.get("tables"), last.get("tables")
    for endpoint, tables in ((first, a), (last, b)):
        if (endpoint.get("error") or not isinstance(tables, dict) or not tables
                or any(not isinstance(t, list) or len(t) != 3 or not all(map(_number, t)) for t in tables.values())
                or any(not _number(endpoint.get(field)) or sum(t[i] for t in tables.values()) != endpoint[field]
                       for i, field in [(1, "table_bytes"), (2, "index_bytes")])):
            return result, "TABLES_INCOMPLETE"
    if a.keys() != b.keys() or any(a[k][0] != b[k][0] for k in a):
        return result, "TABLE_SCOPE_CHANGED"
    result["table_delta_bytes"] = last["table_bytes"] - first["table_bytes"]
    result["index_delta_bytes"] = last["index_bytes"] - first["index_bytes"]
    result["other_delta_bytes"] = (result["logical_delta_bytes"] - result["table_delta_bytes"]
                                   - result["index_delta_bytes"])
    result["changed_tables"] = {
        k: {"table_delta_bytes": b[k][1] - a[k][1], "index_delta_bytes": b[k][2] - a[k][2]}
        for k in a if a[k] != b[k]
    }
    return result, None


def _disk_delta(first, last):
    result = {"physical_delta_bytes": None, "physical_d_delta_bytes": None, "files": {}}
    a, b = first.get("files"), last.get("files")
    for endpoint, files in ((first, a), (last, b)):
        if (endpoint.get("errors") or not isinstance(files, dict) or files.keys() != {"main", "data"}
                or any(not isinstance(f, dict) or not f.get("id") or not f.get("drive")
                       or not _number(f.get("allocated_bytes")) for f in files.values())
                or files["main"]["id"] == files["data"]["id"]
                or not _number(endpoint.get("allocated_bytes"))
                or sum(f["allocated_bytes"] for f in files.values()) != endpoint["allocated_bytes"]):
            return result, "INCOMPLETE"
    if any(a[k]["id"] != b[k]["id"] or a[k]["drive"] != b[k]["drive"] for k in a):
        return result, "IDENTITY_CHANGED"
    result["files"] = {k: {"drive": a[k]["drive"], "physical_delta_bytes": b[k]["allocated_bytes"]
                           - a[k]["allocated_bytes"]} for k in a}
    result["physical_delta_bytes"] = last["allocated_bytes"] - first["allocated_bytes"]
    result["physical_d_delta_bytes"] = sum(f["physical_delta_bytes"] for f in result["files"].values()
                                           if f["drive"] == "D:")
    return result, None


def difference(before, after):
    """同库、同文件才作差。局部缺测保留其他可比项，不能用零补齐。"""
    errors, databases = [], {}
    pair, times = [], []
    for name, endpoint in (("before", before), ("after", after)):
        try:
            if _mapping(endpoint).get("schema_version") != 1:
                raise ValueError
            start = datetime.fromisoformat(endpoint["started_at"])
            end = datetime.fromisoformat(endpoint["finished_at"])
            if not start.tzinfo or not end.tzinfo or end < start:
                raise ValueError
            times.append((start, end))
        except (ValueError, TypeError, KeyError):
            errors.append(f"{name}.MISSING_OR_INCOMPATIBLE")
            endpoint = {}
        errors.extend(f"{name}.{e}" for e in endpoint.get("errors") or [])
        pair.append(endpoint)
    if len(times) == 2 and (times[1][0] < times[0][0] or times[1][1] < times[0][1]):
        errors.append("TIME_REVERSED")
        pair = [{}, {}]
    db_pair = [_mapping(p.get("databases")) for p in pair]
    for role in _ROLES:
        row, issue = _db_delta(*(_mapping(p.get(role)) for p in db_pair))
        databases[role] = row
        if issue:
            errors.append(f"{role}.{issue}")
    disk, issue = _disk_delta(*(_mapping(p.get("virtual_disk")) for p in pair))
    if issue:
        errors.append(f"virtual_disk.{issue}")
    logical = [db["logical_delta_bytes"] for db in databases.values()]
    physical = disk["physical_delta_bytes"]
    distinct = _mapping(db_pair[0].get("python")).get("id") != _mapping(db_pair[0].get("java")).get("id")
    if None not in logical and not distinct:
        errors.append("DUPLICATE_DATABASE")
    return {
        "status": _status(errors, physical is not None or any(n is not None for n in logical)),
        "errors": errors, "databases": databases, "virtual_disk": disk,
        "logical_delta_bytes": sum(logical) if None not in logical and distinct else None,
        "physical_delta_bytes": physical, "physical_d_delta_bytes": disk["physical_d_delta_bytes"],
    }
