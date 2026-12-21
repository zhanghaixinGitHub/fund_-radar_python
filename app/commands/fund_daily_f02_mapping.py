"""F02 十个领域的结构基线。仅限 PostgreSQL 系统目录，不访问表内记录。"""

import json
from pathlib import Path

from sqlalchemy import text

from app.db.session import get_nav_preview_engine
from app.services.direction_1d_protocol import canonical
from app.services.fund_exposure_common import now
from app.services.prediction_trial_v2 import storage_check

DAY = "2026-12-16"
BASE = Path(__file__).resolve().parents[2] / ".local-runs/daily-recovery/reports" / DAY
DOMAINS = {
    "基金基础": ("fund_master", "fund_share_class", "fund_profile", "fund_manager_assignment",
             "fund_manager_profile_version"),
    "基金净值": ("nav_daily", "fund_dividend", "prediction_fact_version", "source_sync_cursor"),
    "股票行情": ("fund_exchange_daily", "direction_1d_source_version"),
    "指数行情": ("market_index_catalog", "market_index_classification", "index_weight_snapshot",
             "benchmark_series", "benchmark_nav_daily"),
    "基金持仓": ("fund_composition_cache", "fund_share_snapshot", "fund_rating_evidence"),
    "基金公告": ("news_item", "news_source_reference", "market_event", "event_relation", "fund_analysis_event_parse"),
    "公司研究": ("news_research_bundle", "news_research_card", "fund_analysis_event_parse"),
    "宏观政策": ("news_item", "market_event", "event_relation"),
    "行业研究": ("news_research_card", "event_relation", "market_index_classification", "fund_composition_cache"),
    "资料证据": ("source_registry", "source_sync_run", "material_source_location", "material_extracted_content",
             "material_page_representation", "material_document_content", "direction_1d_input_revision",
             "prediction_task_input", "prediction_feature_snapshot", "prediction_review_v2_release",
             "prediction_release_evidence"),
}
EXISTING = frozenset(name for group in DOMAINS.values() for name in group)
PROPOSED = frozenset(f"research_evidence_{suffix}" for suffix in ("node", "edge", "relation", "use"))

# 按白名单查询父表。组合主键保留数据库中的先后顺序，不从列声明顺序推断。
CATALOG = """
SELECT c.relname AS name, c.relkind AS kind,
       ARRAY(SELECT a.attname FROM pg_catalog.pg_attribute a
             WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum) AS columns,
       ARRAY(SELECT a.attname FROM pg_catalog.pg_index i
             CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(num, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.num
             WHERE i.indrelid=c.oid AND i.indisprimary AND i.indisvalid AND k.ord<=i.indnkeyatts
             ORDER BY k.ord) AS primary_key,
       ARRAY(SELECT pg_catalog.pg_get_indexdef(i.indexrelid)
             FROM pg_catalog.pg_index i WHERE i.indrelid=c.oid AND i.indisvalid AND NOT i.indisprimary
             ORDER BY 1) AS other_indexes
FROM pg_catalog.pg_class c
WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p') AND NOT c.relispartition
  AND c.relname=ANY(CAST(:names AS text[]))
ORDER BY c.relname LIMIT :cap
"""


def inspect(conn):
    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    conn.execute(text("SET LOCAL statement_timeout=1200"))
    conn.execute(text("SET LOCAL lock_timeout=200"))
    if conn.execute(text("SHOW transaction_read_only")).scalar_one() != "on":
        raise ValueError("F02_SCHEMA_READ_ONLY_REQUIRED")
    names = EXISTING | PROPOSED
    tables = {}
    for row in conn.execute(text(CATALOG), dict(names=sorted(names), cap=len(names) + 1)).mappings():
        name = row["name"]
        if (name not in names or name in tables or not row["columns"]
                or not set(row["primary_key"]) <= set(row["columns"])):
            raise ValueError("F02_SCHEMA_INVALID_METADATA")
        tables[name] = {key: row[key] for key in ("kind", "columns", "primary_key", "other_indexes")}
    return dict(day=DAY, migration="20261216_48", read_only=True, business_rows_read=0,
                scope="仅核 public 下指定父表、列名、主键和有效索引。领域表有交叉，部分仅作邻近结构对照。",
                domains=DOMAINS, existing_count=len(EXISTING & tables.keys()),
                missing_existing=sorted(EXISTING - tables.keys()), proposed_present=sorted(PROPOSED & tables.keys()),
                proposed_absent=sorted(PROPOSED - tables.keys()),
                tables=tables)


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    with get_nav_preview_engine().connect() as conn:
        report = inspect(conn)
        conn.rollback()
    path = BASE / "f02-mapping.json"
    if path.resolve() != path.absolute():
        raise ValueError("F02_SCHEMA_OUTPUT_PATH")
    storage_check(since)
    raw = canonical(report).encode()
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("F02_SCHEMA_BASELINE_CHANGED")
    print(json.dumps({k: v for k, v in report.items() if k not in {"domains", "tables"}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
