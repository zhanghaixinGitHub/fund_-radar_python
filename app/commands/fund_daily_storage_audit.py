"""手工只读抽样六张大表。标准输出只有汇总，不参与日常执行或数据清理。"""

import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from time import monotonic

from sqlalchemy import text

from app.db.session import get_nav_preview_engine
from app.services.fund_daily_storage_links import verify_links

ROWS = 12
MAX_BINARY = 64 * 1024
MAX_SECONDS = 8
STATEMENT_MS = 750


@dataclass(frozen=True)
class Sample:
    period: str | None
    columns: tuple[tuple[str, str], ...]
    identity: str = "content_hash"
    binary: bool = False


# SQL 标识符只能来自本文件的固定清单。发布摘要覆盖还原后的归档，不覆盖 views。
TABLES = {
    "material_extracted_content": Sample("created_at", (("extracted_data", "提取正文和结构化值"),), binary=True),
    "material_page_representation": Sample(None, (("extracted_text", "页面表示"),), binary=True),
    "prediction_review_v2_release": Sample("adopted_at", (("archive", "发布归档"), ("views", "展示结论"))),
    "prediction_feature_snapshot": Sample("created_at", (("payload", "多周期输入"),)),
    "direction_1d_snapshot": Sample("created_at", (("payload", "一日快照"),)),
    "direction_1d_input_revision": Sample(
        "observed_at", (("identity_payload", "一日输入版本"), ("result", "业务结论")), "input_identity"
    ),
}

SIZES = text("""
    SELECT pg_relation_size(c.oid) AS heap_bytes,
           pg_total_relation_size(c.oid) AS total_bytes,
           pg_indexes_size(c.oid) AS index_bytes,
           CASE WHEN c.reltoastrelid <> 0 THEN pg_total_relation_size(c.reltoastrelid) ELSE 0 END AS toast_bytes,
           CASE WHEN c.reltoastrelid <> 0 THEN pg_indexes_size(c.reltoastrelid) ELSE 0 END AS toast_index_bytes
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND c.relkind='r' AND c.relname=:name
""")


def pages(count):
    # 固定取首尾与三等分处。表太小时少取，始终留出未读页。
    return sorted({i * (count - 1) // 3 for i in range(4)})[: max(0, count - 1)]


def query(table, page):
    spec = TABLES[table]
    period = f"to_char({spec.period} AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM')" if spec.period else "NULL"
    era = (
        f"CASE WHEN {spec.period} IS NULL THEN 'unknown' "
        f"WHEN {spec.period} < TIMESTAMPTZ '2026-11-26 00:00:00+08' THEN 'before_1126' ELSE 'from_1126' END"
        if spec.period else "'unknown'"
    )
    kind = (
        "CASE WHEN kind IN ('INPUT','LABEL') THEN kind ELSE 'OTHER' END" if table == "direction_1d_snapshot" else "NULL"
    )
    fields = [f"{period} AS month", f"{kind} AS category", f"{spec.identity} AS saved_hash", f"{era} AS era"]
    if spec.binary or table == "prediction_review_v2_release":
        fields.append("CAST(ctid AS varchar) AS locator")
    if table == "material_page_representation":
        fields.append("source_hash AS parent_key")
    fields.extend(f"pg_column_size({col}) AS {col}_bytes" for col, _ in spec.columns)
    if spec.binary:
        # octet_length(bytea) 从字段头取未压缩长度。只让库内 SHA-256 读取有明确体积上限的值。
        col = spec.columns[0][0]
        fields.append(f"CASE WHEN octet_length({col}) <= {MAX_BINARY} THEN sha256({col}) END AS checked_hash")
        fields.append(f"octet_length({col}) AS compressed_bytes")
    return (
        f"SELECT {', '.join(fields)} FROM ONLY public.{table} "
        f"WHERE ctid >= '({page},0)'::tid AND ctid < '({page + 1},0)'::tid LIMIT {ROWS}"
    )


def require_page_scan(plan, table):
    children = plan.get("Plans", [])
    if (
        plan.get("Node Type") != "Limit"
        or len(children) != 1
        or children[0].get("Node Type") != "Tid Range Scan"
        or children[0].get("Relation Name") != table
        or children[0].get("Plans")
    ):
        raise ValueError("UNBOUNDED_PLAN")


def matches(values):
    counts = Counter(v for v in values if v)
    return {
        "compared": sum(counts.values()),
        "matching_groups": sum(n > 1 for n in counts.values()),
        "matching_rows": sum(n for n in counts.values() if n > 1),
    }


def summarize(table, rows):
    spec = TABLES[table]
    info = {
        "rows": len(rows),
        "period_column": spec.period,
        "months": dict(Counter(r["month"] or "unknown" for r in rows)),
        "saved_digest_of": spec.identity,
        "saved_digest_candidates": matches(r["saved_hash"] for r in rows),
    }
    if spec.binary:
        info["binary_sha256"] = matches(r["checked_hash"] for r in rows)
    if table == "direction_1d_snapshot":
        info["kinds"] = dict(Counter(r["category"] for r in rows))
    columns = {}
    for col, role in spec.columns:
        sizes = [r[col + "_bytes"] for r in rows if r[col + "_bytes"] is not None]
        strata = {}
        for row in rows:
            size = row[col + "_bytes"]
            if size is None:
                continue
            band = "under_4KiB" if size < 4096 else "4KiB_to_under_1MiB" if size < 1048576 else "at_least_1MiB"
            group = (row["month"] or "unknown", row.get("era", "unknown"), row.get("category") or col, band)
            cell = strata.setdefault(group, {"rows": 0, "stored_bytes": 0})
            cell["rows"] += 1
            cell["stored_bytes"] += size
        columns[col] = {
            "role": role,
            "non_null": len(sizes),
            "stored_bytes": sum(sizes),
            "max_bytes": max(sizes, default=None),
            "under_4KiB": sum(n < 4096 for n in sizes),
            "4KiB_to_under_1MiB": sum(4096 <= n < 1048576 for n in sizes),
            "at_least_1MiB": sum(n >= 1048576 for n in sizes),
            "strata": [
                {"month": month, "era": era, "type": category, "size_band": band, **cell}
                for (month, era, category, band), cell in sorted(strata.items())
            ],
        }
    info["columns"] = columns
    return info


def audit(conn):
    start = monotonic()

    def execute(sql, **params):
        if monotonic() - start >= MAX_SECONDS:
            raise TimeoutError("AUDIT_DEADLINE")
        return conn.execute(text(sql) if isinstance(sql, str) else sql, params)

    execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    execute(f"SET LOCAL statement_timeout = {STATEMENT_MS}")
    execute("SET LOCAL lock_timeout = 250")
    execute("SET LOCAL idle_in_transaction_session_timeout = 2500")
    execute("SET LOCAL search_path = pg_catalog")
    if execute("SHOW transaction_read_only").scalar_one() != "on":
        raise ValueError("NOT_READ_ONLY")
    block_size = int(execute("SHOW block_size").scalar_one())
    tables = {}
    samples = {}
    for name in TABLES:
        sizes = dict(execute(SIZES, name=name).mappings().one())
        sampled = pages(sizes["heap_bytes"] // block_size)
        rows = []
        for page in sampled:
            sql = query(name, page)
            plan = execute("EXPLAIN (FORMAT JSON) " + sql).scalar_one()[0]["Plan"]
            require_page_scan(plan, name)
            rows.extend(execute(sql).mappings().all())
        tables[name] = {**sizes, "heap_pages_sampled": sampled, **summarize(name, rows)}
        if TABLES[name].binary or name == "prediction_review_v2_release":
            samples[name] = rows
    links = verify_links(execute, samples, max_value=MAX_BINARY, max_total=2 * 4 * ROWS * MAX_BINARY)
    return {
        "checked_at": datetime.now(UTC).astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "transaction_read_only": True,
        "elapsed_ms": round((monotonic() - start) * 1000),
        "limits": {
            "heap_pages_per_table": 4,
            "page_bytes": block_size,
            "rows_per_page": ROWS,
            "binary_bytes_per_value": MAX_BINARY,
            "binary_bytes_all": 2 * 4 * ROWS * MAX_BINARY,
            "connect_seconds": 5,
            "query_start_deadline_seconds": MAX_SECONDS,
            "statement_ms": STATEMENT_MS,
        },
        "notes": [
            "按物理页位置固定抽取每页前若干行，存在时间和相邻记录偏差。按北京时间月份、字段类型和存储大小分组。",
            "表总量已含主表索引和行外数据。行外数据已含其索引。样本字段大小不等于展开长度或物理分配量。",
            "基础抽样的二进制摘要对应压缩值，另在 links 中核查少量展开摘要。相同字节不代表版本、权限和恢复条件相同。",
            "按北京时间月份、11 月 26 日前后、字段角色和库内字节档交叉分组。改造当天不推断已启用复用。",
            "已有摘要只作表内候选。发布摘要对应还原后的归档，输入版本摘要仅对应输入。未还原整份发布。",
            "引用检查偏向有界小对象。只核抽中主键和可展开的子引用，不证明全部历史证据、权限或备份可恢复。",
            "未采集原始文件或页面表时间。结果不可推算全库重复率、增长量或可回收量。",
        ],
        "tables": tables,
        "links": links,
    }


def main():
    try:
        with get_nav_preview_engine().connect() as conn:
            report = audit(conn)
            conn.rollback()
    except Exception as exc:
        # 不输出驱动异常正文、连接串、参数或失败时的半份结果。
        print(json.dumps({"status": "incomplete", "error_type": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
