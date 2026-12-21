"""T04 旧 008888 四个整包的定点内存回放，不在业务输入或正式共享目录中写任何内容。"""

from hashlib import sha256

from app.commands.fund_daily_rating_dependencies import BASE, LOCAL, _json, _load
from app.services import fund_evidence_manifest as manifest
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import read

FOLDER = LOCAL / "daily-prediction-20261216-fund-008888/analysis/008888/recheck-sources-1208"
ORIGINAL = {
    "T1": "7b6a174b77108b886595b017f423506237ca59fd68bf19405afc3fba22131372",
    "T5_V1": "77e2ab40713afbb30dc5af4f722a012b1fbc8fae2f2cbd4ca746a8e00b094860",
    "T20_V1": "0e553b5b1a8c91a6446c24aa6ea2fcba960e409a4b15071f9872f66259479025",
    "M6_V1": "f27ae4bc75898cf12e4e93e00bff1f5e6587c229e51a1e16a52471c8cb332413",
}


def _envelope(packet):
    return canonical({"hash": digest(packet), "payload": packet}).encode("utf-8")


def _packets():
    data = {}
    for period, checksum in ORIGINAL.items():
        path = FOLDER / "funds/008888" / period / "input.json"
        if path.resolve() != path or not 0 < path.stat().st_size < 7_200_000:
            raise ValueError("T04_HISTORICAL_INPUT_PATH")
        packet = read(path)
        if sha256(_envelope(packet)).hexdigest() != checksum:
            raise ValueError("T04_HISTORICAL_VERSION")
        data[period] = packet
    return data


def replay():
    prior = _load(FOLDER / "freeze-summary.json")
    cutoff = prior["captured_at"]
    if (prior["production_publication"] is not False or prior["funds"][0]["fund_code"] != "008888"
            or prior["funds"][0]["time_context"]["cutoff"] != cutoff):
        raise ValueError("T04_HISTORICAL_SCOPE")
    packets = _packets()
    memory = manifest.MemoryStore()
    # 旧批次没有 F02 复核回执和正式发布。只验证序列化，不填入用户身份或伪造正式来源。
    scope = dict(owner_hash=digest("T04_SIMULATION_ACCOUNT"), batch_id="T04-historical-replay", fund_code="008888",
                 cutoff=cutoff, root=memory)
    test = dict(model_version="T04_SIMULATION", calculation_version="T04_SIMULATION", rule_version=prior["policy_hash"],
                published_at=cutoff, packets=packets, pending=["NO_PRODUCTION_RELEASE", "SIMULATED_RECEIPT"],
                references=[dict(source_version_id=digest("T04_SIMULATION_SOURCE"),
                                 fact_version_id=digest("T04_SIMULATION_FACT"),
                                 receipt_id=digest("T04_SIMULATION_RECEIPT"))])
    try:
        manifest.freeze_manifest(**dict(scope, cutoff="2026-12-16T00:30:00+08:00"), **test)
    except ValueError as error:
        if str(error) != "FUND_MANIFEST_PACKET_CUTOFF" or memory.manifests:
            raise
    else:
        raise ValueError("T04_WRONG_CUTOFF_ACCEPTED")
    identity = manifest.freeze_manifest(**scope, **test)
    restored = manifest.read_manifest(identity, **scope)
    recovered = {period: sha256(_envelope(packet)).hexdigest() for period, packet in restored["packets"].items()}
    bases = {entry["reference"]["manifest"] for entry in restored["periods"].values()}
    if recovered != ORIGINAL or len(bases) != 1 or len(memory.manifests) != 1:
        raise ValueError("T04_RESTORE_FAILED")
    return dict(fund_code="008888", recorded_cutoff=cutoff, scheduled_cutoff_rejected=True,
                original_bytes=sum(len(_envelope(p)) for p in packets.values()), restored_file_sha256=recovered,
                identical_packets=len(recovered), base_objects=len(bases), grouped_objects=len(memory.objects),
                grouped_bytes=sum(map(len, memory.objects.values())), manifest_bytes=len(memory.manifests[identity]),
                production_accepted=0, historical_publication=False,
                scope="真实四包按旧摘要逐份核对，在内存中冻结后独立还原。未写入正式对象仓库。"
                      "沿用实际制包截点，账号、批次、模型、计算版本、发布时刻和三个引用ID仅作隔离测试，"
                      "不证明原件合规、业务已发布或磁盘节省量。")


def main():
    result = replay()
    path = BASE / "f02-manifest.json"
    if path.resolve() != path:
        raise ValueError("T04_REPORT_PATH")
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(canonical(result).encode("utf-8"))
    if _json(path) != result:
        raise ValueError("T04_REPORT_CHANGED")
    print(canonical({k: v for k, v in result.items() if k not in {"restored_file_sha256", "scope"}}))


if __name__ == "__main__":
    main()
