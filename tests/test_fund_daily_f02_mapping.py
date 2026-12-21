"""只模拟系统目录元数据，测试不连接实际库。"""

from unittest.mock import Mock

import pytest
from app.commands import fund_daily_f02_mapping as audit


def _connection(rows, read_only="on"):
    conn = Mock()
    result = conn.execute.return_value
    result.scalar_one.return_value = read_only
    result.mappings.return_value = rows
    return conn


def _relation(name):
    return dict(name=name, kind="r", columns=["second", "first"], primary_key=["first", "second"], other_indexes=[])


def test_only_metadata_one_bounded_query_and_no_private_values():
    conn = _connection([_relation(name) for name in audit.EXISTING])
    report = audit.inspect(conn)
    assert len(report["domains"]) == 10 and report["existing_count"] == len(audit.EXISTING) == 37
    assert not report["missing_existing"] and set(report["proposed_absent"]) == audit.PROPOSED
    assert report["tables"]["nav_daily"]["primary_key"] == ["first", "second"]
    statements = [str(call.args[0]) for call in conn.execute.call_args_list]
    assert statements[0].endswith("READ ONLY") and statements[-2] == "SHOW transaction_read_only"
    assert statements[-1] == audit.CATALOG and "FROM pg_catalog.pg_class" in audit.CATALOG
    assert "FROM public." not in audit.CATALOG and all(name not in audit.CATALOG for name in audit.EXISTING)
    params = conn.execute.call_args.args[1]
    assert set(params["names"]) == audit.EXISTING | audit.PROPOSED and params["cap"] == len(params["names"]) + 1


def test_read_only_check_before_inspection():
    conn = _connection([], read_only="off")
    with pytest.raises(ValueError, match="READ_ONLY_REQUIRED"):
        audit.inspect(conn)
    assert str(conn.execute.call_args.args[0]) == "SHOW transaction_read_only"


def test_missing_tables_and_no_primary_key_are_distinct():
    row = _relation("prediction_task_input")
    row["primary_key"] = []
    report = audit.inspect(_connection([row, _relation("research_evidence_use")]))
    assert "prediction_task_input" not in report["missing_existing"] and "nav_daily" in report["missing_existing"]
    assert not report["tables"]["prediction_task_input"]["primary_key"]
    assert report["proposed_present"] == ["research_evidence_use"]


@pytest.mark.parametrize("rows", [[_relation("unlisted")], [_relation("fund_master")] * 2,
                                  [dict(_relation("nav_daily"), primary_key=["unknown"])]])
def test_invalid_metadata_cannot_be_published(rows):
    with pytest.raises(ValueError, match="INVALID_METADATA"):
        audit.inspect(_connection(rows))
