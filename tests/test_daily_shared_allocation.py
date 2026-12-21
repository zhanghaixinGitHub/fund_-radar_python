"""R02 小样本，比较完整包、逐条对象及小记录分组的实际文件分配，不碰生产目录。"""

import json
from time import perf_counter

from app.services import daily_shared_inputs as shared
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_storage import _allocation
from app.services.fund_exposure_common import read, save


def _samples():
    # 固定选出同组的六条约 1 KiB 记录，以少量文件复现大输入里的分组命中。不可外推占比。
    groups = {}
    for index in range(4096):
        row = {"id": index, "note": "a" * 1000}
        rows = groups.setdefault(digest(row)[:2], [])
        rows.append(row)
        if len(rows) == 6:
            break
    assert len(rows) == 6
    data = {"fund_code": "008888", "documents": rows, "nav": [{"price": "1.00"}]}
    packets = {"T1": {"format": "CODEX_FUND_INPUT_V1", "input": data, "input_hash": digest(data)}}
    for horizon in ("T5_V1", "T20_V1", "M6_V1"):
        value = {"data": data, "horizon_id": horizon, "dates": {"horizonId": horizon},
                 "prediction_policy": {"version": 1}, "analysis_policy": {"version": 2}}
        packets[horizon] = {"format": "CODEX_COMPREHENSIVE_MULTI_V1", "input": value, "input_hash": digest(value)}
    return data, packets


def test_shared_four_period_allocation(tmp_path, monkeypatch):
    data, packets = _samples()
    report = {}
    for mode in ("full", "individual_rows", "packed"):
        root = tmp_path / mode
        monkeypatch.setattr(shared, "STORE_ROOT", root / "objects")
        paths = {name: root / name / "input.json" for name in packets}
        start = perf_counter()
        with shared.shared_reads():
            if mode == "full":
                for name, path in paths.items():
                    save(path, packets[name])
            else:
                manifest = shared.store_data(data, pack_small=mode == "packed")
                for name, path in paths.items():
                    shared.save_packet(path, packets[name], manifest)
        elapsed = perf_counter() - start
        start = perf_counter()
        for name, path in paths.items():
            assert digest(read(path)) == digest(packets[name])
        read_time = perf_counter() - start
        files = list(root.rglob("*.json"))
        report[mode] = {
            "files": len(files), "objects": len(files) - 4,
            "logical_bytes": sum(path.stat().st_size for path in files),
            "allocated_bytes": sum(_allocation(path, path.stat()) for path in files),
            "write_ms": round(elapsed * 1000, 2), "read_ms": round(read_time * 1000, 2),
        }
    assert report["packed"]["objects"] == report["individual_rows"]["objects"] - 5
    assert report["packed"]["logical_bytes"] < report["full"]["logical_bytes"]
    # 真实分配受所在卷、文件系统和压缩策略影响，只报告实测值，不写死大小。
    (tmp_path / "allocation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
