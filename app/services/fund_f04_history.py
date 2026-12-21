"""T17 定点只读回放。依审阅反查当时实际用过的片段，仅对照，不可将旧答案交给本轮预测。"""

import json
import re
from collections import Counter
from datetime import datetime
from hashlib import sha256

from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_exposure_common import PROJECT
from app.services.prediction_review_v2 import catalog_v2

PERIODS = ("T1", "T5_V1", "T20_V1", "M6_V1")
CUTOFF = "2026-12-16T00:30:00+08:00"
# 每只选定一个同时有原始冻结清单、四期输入和实际审阅的版本。独立固定小清单与审阅文件摘要。
# 008888 不能嫁接到 F02 仅有整包而无审阅的 12:02 测试版。
PINS = {
    "002112": (
        "dd85b719dd6627b211312e35565750ce21d2a1fd68775f0430a7c7961fab364c",
        "0333f96d1470df5ca3ecf70325a7cf75b1d92157333ff5d5d92b36c0fde7b95e",
        "925d726fe61d9236148084a1ca0a7527482084633048ef9552e1fe399a851465",
    ),
    "008888": (
        "a5a70afc2eeea6e0af0be6607bc6c40b7b30c48ebcfd37aae04bc61264dcd12c",
        "8c45a98489804c9fa169fc0e9afc36f03d7286ccacb9609b39fdff559b45ce9b",
        "5087b3c25c2ed7f3647415b2d7808436c46df9a96b6cb61845741deff5e28fe6",
    ),
    "017437": (
        "c7fcd047422e01f57698945e8104791c50d9735d0d993813d4ff036b844d9539",
        "09505e43cb88e523064b31a41d34e0182bc72cd59670ef6f6fadcb61016afee5",
        "4bbf3ae00b6641b0a4d8aec56509577df4256b8059546833d6fda879443ec927",
    ),
}


def _require(ok, reason):
    if not ok:
        raise ValueError("F04_HISTORY_" + reason)


def _read(path, *, pin=None, payload_hash=None, limit=200_000):
    _require(path.resolve() == path and 0 < path.stat().st_size <= limit, "PATH")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    _require(0 < len(raw) <= limit, "SIZE")
    if pin:
        _require(sha256(raw).hexdigest() == pin, "PIN")
    record = json.loads(raw)
    if payload_hash:
        _require(set(record) == {"hash", "payload"} and record["hash"] == payload_hash
                 and digest(record["payload"]) == payload_hash, "PACKET")
        return record["payload"], len(raw)
    return record, len(raw)


def _source(root, code, trial, horizon, base):
    info = trial if horizon == "T1" else trial["periods"][horizon]
    path = root / "sources/funds" / code / horizon / "input.json"
    _require(info["source_path"] == str(path) and info["source_hash"], "LOCATION")
    packet, size = _read(path, payload_hash=info["source_hash"], limit=15_000_000)
    value = packet["input"]
    _require(digest(value) == packet["input_hash"], "INPUT")
    if horizon == "T1":
        _require(packet["format"] == "CODEX_FUND_INPUT_V1" and value["fund_code"] == code
                 and value["information_cutoff"] == CUTOFF and value["as_of"] == trial["source_cutoff"], "CUTOFF")
        return value, size
    _require(packet["format"] == "CODEX_COMPREHENSIVE_MULTI_V1" and value["dates"]["horizonId"] == horizon
             and value["data"] == base, "PERIOD")
    return base, size


def _load(code):
    version, freeze_hash, review_hash = PINS[code]
    root = PROJECT / ".local-runs" / f"daily-prediction-20261216-fund-{code}" / "analysis" / code / version
    account, _ = _read(PROJECT / ".local-runs/automation-owner/account.json", limit=4096)
    envelope, _ = _read(root.parents[2] / "run.json")
    state = envelope["payload"]
    _require(digest(state) == envelope["hash"] and state["owner_user_id"] == account["owner_user_id"]
             and state["scope"] == [code] and state["scope_hash"] == digest([code]), "OWNER")
    envelope, _ = _read(root / "sources/freeze-summary.json", pin=freeze_hash)
    frozen = envelope["payload"]
    _require(digest(frozen) == envelope["hash"] and frozen["owner_hash"] == digest(state["owner_user_id"])
             and frozen["production_publication"] is False
             and frozen["frozen_count"] == len(frozen["funds"]) == 1 and frozen["funds"][0]["fund_code"] == code,
             "FROZEN")
    reviews, _ = _read(root / "trial/reviews.json", pin=review_hash)
    _require(len(reviews) == 4 and {r["horizon"] for r in reviews} == set(PERIODS)
             and all(r["fund_code"] == code and r["policy_hash"] == frozen["policy_hash"]
                     and r["packet_hash"] == reviews[0]["packet_hash"] for r in reviews), "REVIEW")
    trial, _ = _read(root / "trial/inputs" / f"{code}.json", payload_hash=reviews[0]["packet_hash"])
    row = frozen["funds"][0]
    _require(trial["fund_code"] == code and trial["source_kind"] == "FROZEN" and set(trial["periods"]) == set(PERIODS)
             and trial["source_cutoff"] == frozen["captured_at"] == row["time_context"]["cutoff"]
             and trial["source_hash"] == row["source_hash"] and trial["source_path"] == row["source_path"]
             and datetime.fromisoformat(CUTOFF) <= datetime.fromisoformat(trial["source_cutoff"])
             <= datetime.fromisoformat(trial["captured_at"]), "TRIAL")
    # 四个文件各读一次。只让一个基础包与当前比对的周期包同时驻留内存。
    base, sizes = None, {}
    for horizon in PERIODS:
        base, sizes[horizon] = _source(root, code, trial, horizon, base)
    return base, trial, reviews, row["legacy_material_gaps"], sizes


def _field(row, names):
    return {key: row[key] for key in names if key in row}


def _brief(data, trial, gaps):
    positions = [_field(row, ("code", "weight_pct", "direct_weight_pct", "target_lookthrough_weight_pct"))
                 for row in data["companies"]]
    latest = max(data["nav"], key=lambda r: r["nav_date"], default={})
    return dict(fund_code=data["fund_code"], information_cutoff=data["information_cutoff"],
                captured=data["as_of"], source_version=trial["source_hash"], gaps=gaps,
                report=_field(data["report"], ("endDate", "publishedDate")), positions=positions,
                market={symbol: _field(quote, ("date", "trade_date", "close", "source_ref", "currency", "session"))
                        for symbol, quote in data["market"].items()},
                nav=_field(latest, ("nav_date", "unit_nav", "content_hash", "observed_at")),
                periods={k: _field(v, ("base_date", "start_date", "end_date", "nominal_end_date",
                                       "end_date_basis", "status", "reason", "source_hash"))
                         for k, v in trial["periods"].items()}, evidence_eligible=False)


def _encode(value, spans, catalog, excerpts):
    """仅压缩逐字引句，用同版原文的字符位置校验。正文与旧方向保留在隔离环境。"""
    if isinstance(value, list):
        return [_encode(v, spans, catalog, excerpts) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) != {"kind", "ref", "text"}:
        return {k: _encode(v, spans, catalog, excerpts) for k, v in value.items()}
    key = value["kind"], value["ref"]
    text = value["text"]
    _require(key in spans and text, "QUOTE_SOURCE")
    for start, end in spans[key]:
        offset = catalog[key].find(text, start, end)
        if offset >= 0:
            index = digest(value)
            excerpts.setdefault(index, dict(quote=value, offset=offset))
            return {"quote_index": index}
    raise ValueError("F04_HISTORY_QUOTE_RANGE")


def _decode(value, excerpts, catalog):
    if isinstance(value, list):
        return [_decode(v, excerpts, catalog) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) != {"quote_index"}:
        return {k: _decode(v, excerpts, catalog) for k, v in value.items()}
    key = value["quote_index"]
    _require(key in excerpts, "MISSING_EXCERPT")
    obj = excerpts[key]
    quote, offset = obj["quote"], obj["offset"]
    text = catalog.get((quote["kind"], quote["ref"]), "")
    _require(key == digest(quote) and offset >= 0 and text[offset:offset + len(quote["text"])] == quote["text"],
             "EXCERPT_CHANGED")
    return quote


def _compare(data, trial, reviews, gaps):
    texts = catalog_v2(data)
    _require(len(texts) == len(data["documents"]) + len(data["facts"]), "DUPLICATE")
    facts = _brief(data, trial, gaps)
    brief = dict(facts)
    brief["excerpts"], brief["references"], decisions = {}, {}, {}
    reading = {}
    # 审阅是在原批次完成后才有的，独立比较，杜绝把待预测的答案放进基础包。
    for review in reviews:
        spans = {}
        for row in review["reading"]:
            key = row["kind"], row["ref"]
            _require(key in texts and 0 <= row["start"] < row["end"] <= len(texts[key]), "READING")
            spans.setdefault(key, []).append((row["start"], row["end"]))
            if key not in reading:
                reading[key] = row
                brief["references"][digest(key)] = dict(kind=key[0], ref=key[1], text_sha256=digest(texts[key]))
        ids = {v["id"] for v in review["factors"]}
        _require(len(ids) == len(review["factors"]) and set(review["dominant_factors"]) <= ids
                 and set(review["strongest_counter"]) <= ids, "FACTOR")
        refs = {key[1] for key in spans}
        _require(all(set(v["refs"]) <= refs for v in review["checks"].values())
                 and all(set(f.get("coverage_refs", ())) <= refs for f in review["factors"]), "CHECK_REF")
        decisions[review["horizon"]] = _encode(review, spans, texts, brief["excerpts"])
    # 按实际交付的 UTF-8 内容复原审阅，覆盖各周期重要依据、反证、限制以及未得到正式方向的原因。
    raw = canonical(brief).encode()
    restored = json.loads(raw)
    _require({k: restored[k] for k in facts} == facts, "FACTS")
    for review in reviews:
        _require(_decode(decisions[review["horizon"]], restored["excerpts"], texts) == review, "READBACK")
    _require(all(restored["references"][digest(k)]["text_sha256"] == digest(texts[k]) for k in reading), "REF")
    _require(reading and brief["excerpts"], "NO_EVIDENCE")
    # 旧资料只核可追溯性。原件或时点不合格时列明原因，读写设备故障仍向外抛出。
    reasons = Counter()
    for row in reading.values():
        try:
            validate_reading_evidence(data, [row], datetime.fromisoformat(data["information_cutoff"]))
        except FileNotFoundError:
            reasons["MISSING_ORIGINAL"] += 1
        except ValueError as err:
            label = str(err)
            reasons[label if re.fullmatch("[A-Z][A-Z0-9_]{1,90}", label) else "EVIDENCE_INVALID"] += 1
    return dict(brief_bytes=len(raw), brief_sha256=sha256(raw).hexdigest(), reviewed_periods=len(decisions),
                review_equal=len(reviews), reviews_sha256=digest(decisions), omitted_review_fields=[],
                distinct_excerpts=len(brief["excerpts"]), reading_references=len(reading),
                evidence_failures=dict(reasons), evidence_checked=len(reading) - sum(reasons.values()),
                legacy_gaps=len(gaps), omitted_full_documents=len(data["documents"]),
                omitted_nav_rows=max(0, len(data["nav"]) - 1),
                comparison_bytes=len(canonical(decisions).encode()), directions_excluded_from_brief=True)


def historical():
    """只接受三个固定历史版本。只返回计数和摘要，不向调用者泄露持仓、引文或旧答案。"""
    items = {}
    for code in PINS:
        data, trial, reviews, gaps, sizes = _load(code)
        items[code] = dict(recorded_cutoff=data["information_cutoff"], prepared_at=data["as_of"],
                           review_version=PINS[code][-1], full_bytes=sum(sizes.values()), base_bytes=sizes["T1"],
                           **_compare(data, trial, reviews, gaps))
        del data
    return dict(version="F04_HISTORY_V1", funds=items, production_accepted=0, evidence_eligible=False,
                **{k: sum(v[k] for v in items.values()) for k in
                   ("full_bytes", "base_bytes", "brief_bytes", "comparison_bytes", "review_equal",
                    "reading_references", "evidence_checked")},
                scope="同版旧审阅反查所引片段。精简字节含基础摘要、引用与节选，原审阅另列。"
                      "不能用于预测、批准旧证据或推算真实用量、磁盘节省。")


def write_report():
    """与旧回放隔离保存唯一小报告。再运行只比较，拒绝覆盖。"""
    from app.services.fund_exposure_common import now
    from app.services.prediction_trial_v2 import storage_check

    storage_check(now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat())
    path = PROJECT / ".local-runs/daily-recovery/reports/2026-12-17/f04-history.json"
    _require(path.resolve() == path, "REPORT_PATH")
    raw = canonical(historical()).encode()
    _require(0 < len(raw) < 16_384, "REPORT_SIZE")
    path.parent.mkdir(exist_ok=True, parents=True)
    if not path.exists():
        with path.open("xb") as handle:
            handle.write(raw)
    _require(path.stat().st_size == len(raw) and path.read_bytes() == raw, "REPORT_MISMATCH")
    return dict(sha256=sha256(raw).hexdigest(), size=len(raw))


if __name__ == "__main__":
    print(canonical(write_report()))
