"""四周期的写入、读回和版本核验。对引用、旧整包使用同一个还原后的业务摘要。"""

from pathlib import Path

from app.services import daily_shared_inputs as shared
from app.services import daily_shared_metrics as metrics
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read, save
from app.services.material_file_access import physical_path

PERIODS = ("T1", "T5_V1", "T20_V1", "M6_V1")


def _full(path, packet):
    created = False
    try:
        save(path, packet, share_materials=False)
        created = True
    except FileExistsError:
        if digest(read(path)) != digest(packet):
            raise ValueError("V2_IMMUTABLE_ARTIFACT_CONFLICT") from None
    metrics.packet_done(path, packet, created=created, full=True)


def write_inputs(folder, packets, *, use_shared, row):
    """一次写入只生成一份资料清单。失败仍保留分支和已发布字节，不报告虚假节省量。"""
    if set(packets) != set(PERIODS):
        raise ValueError("DAILY_INPUT_PERIODS_MISSING")
    measures = metrics.Measurement()
    committed = False
    try:
        with measures.track("write"):
            base = packets["T1"]["input"]
            hashes = {}
            for period in PERIODS:
                packet = packets[period]
                contents = packet["input"]
                expected = "CODEX_FUND_INPUT_V1" if period == "T1" else "CODEX_COMPREHENSIVE_MULTI_V1"
                if (packet.get("format") != expected or not isinstance(contents, dict)
                        or not use_shared and packet.get("input_hash") != digest(contents)):
                    raise ValueError("DAILY_INPUT_PACKET_MISMATCH")
                if (period != "T1" and (contents.get("horizon_id") != period
                        or contents.get("data") is not base and digest(contents.get("data")) != digest(base))):
                    raise ValueError("DAILY_INPUT_BASE_MISMATCH")
                hashes[period] = digest(packet)
            manifest = shared.store_data(base, pack_small=True) if use_shared else None
            for period, packet in packets.items():
                path = folder / period / "input.json"
                if use_shared:
                    shared.save_packet(path, packet, manifest)
                else:
                    _full(path, packet)
        with measures.track("read"):
            # 写完四份后核对实际存储分支。预期引用却出现整包时，不能按共享成功上报。
            for period in PERIODS:
                path = folder / period / "input.json"
                stored = read(path, resolve_shared=False)
                if use_shared and (stored.get("storage_format") != shared.FORMAT
                                   or stored.get("manifest") != manifest):
                    raise ValueError("DAILY_SHARED_WRITE_FELL_BACK")
                if not use_shared and "storage_format" in stored:
                    raise ValueError("DAILY_FULL_WRITE_MISMATCH")
                if digest(shared.unpack_packet(stored)) != hashes[period]:
                    raise ValueError("V2_WRITE_READBACK_MISMATCH")
        row.update(packet_hashes=hashes, input_storage="SHARED" if use_shared else "FULL")
        if use_shared:
            row["shared_manifest"] = manifest
        committed = True
    finally:
        report = measures.summary()
        report.update(complete=committed, requested="SHARED" if use_shared else "FULL")
        if not committed:
            report["avoided_logical_bytes"] = None
        row["input_metrics"] = report


def pinned_inputs(selection, entry, owner_hash):
    """旧选择清单不要求新增字段。新清单的逐期摘要须能与同目录冻结回执双向对账。"""
    directory = Path(selection).absolute().parent
    path = directory / "freeze-summary.json"
    key = "packet_hashes"
    if not physical_path(path).is_file():
        if key in entry:
            raise ValueError("V2_FREEZE_RECEIPT_MISSING")
        return None
    summary = read(path)
    code = entry["fund_code"]
    rows = [r for r in summary["funds"] if r["fund_code"] == code]
    if key not in entry and not any(key in r for r in rows):
        return None
    expected = directory / "funds" / code
    hashes = entry.get(key)
    if (not isinstance(hashes, dict) or set(hashes) != set(PERIODS) or len(rows) != 1
            or entry["source_kind"] != "FROZEN" or summary["owner_hash"] != owner_hash
            or summary["selection_path"] != str(Path(selection).absolute())
            or entry["source_path"] != str(expected / "T1/input.json")
            or rows[0].get(key) != hashes or rows[0]["source_hash"] != hashes["T1"]
            or rows[0] != read(expected / "freeze-status.json")):
        raise ValueError("V2_FREEZE_RECEIPT_MISMATCH")
    return hashes


def check_pinned(hashes, period, packet):
    if hashes is not None and digest(packet) != hashes[period]:
        raise ValueError("V2_PERIOD_VERSION_MISMATCH")


def verify_saved(frozen, directory, *, code, owner_hash):
    """已准备过的批次再次打开时也要复验，不能用旧审阅结果掩盖后来的缺件。"""
    for row in frozen.get("funds", []):
        if "packet_hashes" not in row:
            continue
        if (row["fund_code"] != code or frozen["owner_hash"] != owner_hash
                or frozen["selection_path"] != str(directory / "selection.json")):
            raise ValueError("V2_FREEZE_RECEIPT_MISMATCH")
        folder = directory / "funds" / code
        if row != read(folder / "freeze-status.json") or set(row["packet_hashes"]) != set(PERIODS):
            raise ValueError("V2_FREEZE_RECEIPT_MISMATCH")
        with shared.shared_reads():
            for period in PERIODS:
                check_pinned(row["packet_hashes"], period, read(folder / period / "input.json"))
