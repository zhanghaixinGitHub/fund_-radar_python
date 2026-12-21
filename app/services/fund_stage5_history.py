"""T17 旧轮独立对照。先封存三份仅由旧输入生成的对照，再开审阅，不向本轮提供旧答案。"""

import re
from collections import Counter, defaultdict
from datetime import datetime

from app.services import fund_f04_history as old
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_evidence import _public_source, reject_directory_evidence, validate_reading_evidence
from app.services.fund_evidence_index import stamp
from app.services.fund_f04_archive import size
from app.services.prediction_review_v2 import catalog_v2

# 版本目录、冻结摘要和审阅沿用 F04 的固定样本。以下为独立固定的运行记录及 trial/inputs 原始字节摘要。
# 不能先开审阅，再拿其中 packet_hash 去选预测输入。
PINS = {
    "002112": ("99350c1c5ed6bd91aacde400215670f27f449ce28d1ab9fd49648e1dcb8927d8",
               "1a133a35d3e14b9652d2f55fcf6e62ffd730e72775e0a332bd576f080cf1fa00"),
    "008888": ("2fe564aadbc17eeddd53e754f82dd3c6ab220f984a69f68a180942ad1e2be009",
               "d4b48df61968f8055898833a2972259cf3bc8ada581a2602b692c7931660ba4f"),
    "017437": ("6beedb49937d909449d9b5f00247eefeb89729a24a47edfe78fab67ca24c76b8",
               "5e0d7749e32a5ac6984e3703f9e60be848891b2707ea0fca68f99336bc7e3360"),
}
CUTOFF = datetime.fromisoformat(old.CUTOFF)
BLOCKER = re.compile(r"[A-Z][A-Z0-9_.:-]{0,95}")


def _require(ok):
    if not ok:
        raise ValueError("UNVERIFIED_HISTORY")


def _packed(path, pin):
    wrapped, _ = old._read(path, pin=pin)
    _require(set(wrapped) == {"payload", "hash"} and digest(wrapped["payload"]) == wrapped["hash"])
    return wrapped["payload"]


def _inputs(code):
    version, freeze_pin, _ = old.PINS[code]
    state_pin, trial_pin = PINS[code]
    root = old.PROJECT / ".local-runs" / ("daily-prediction-20261216-fund-" + code) / "analysis" / code / version
    owner = old._read(old.PROJECT / ".local-runs/automation-owner/account.json", limit=4096)[0]["owner_user_id"]
    state = _packed(root.parents[2] / "run.json", state_pin)
    selection = state["scope_selection"]
    _require(owner and state["owner_user_id"] == owner and state["scope"] == [code]
             and state["scope_hash"] == digest([code]) and selection["policy"] == "SINGLE_HOLDING"
             and selection["fund_code"] == code and [row["fund_code"] for row in selection["ranked"]] == [code])
    frozen = _packed(root / "sources/freeze-summary.json", freeze_pin)
    _require(frozen["owner_hash"] == digest(owner) and frozen["production_publication"] is False
             and frozen["directions_generated"] == 0 and frozen["frozen_count"] == len(frozen["funds"]) == 1)
    trial = _packed(root / "trial/inputs" / (code + ".json"), trial_pin)
    row = frozen["funds"][0]
    _require(trial["fund_code"] == row["fund_code"] == code and trial["source_kind"] == "FROZEN"
             and trial["format"] == "FUND_PREDICTION_V2_TRIAL_INPUT" and set(trial["periods"]) == set(old.PERIODS)
             and trial["source_cutoff"] == row["time_context"]["cutoff"] == frozen["captured_at"] == row["captured_at"]
             and trial["source_hash"] == row["source_hash"] and trial["source_path"] == row["source_path"]
             and stamp(CUTOFF) <= stamp(trial["source_cutoff"]) <= stamp(trial["captured_at"]))
    base, sizes = None, {}
    for horizon in old.PERIODS:
        if horizon != "T1":
            _require(all(trial["periods"][horizon][k] == row["periods"][horizon][k]
                         for k in ("status", "end_date", "nominal_end_date")))
        base, sizes[horizon] = old._source(root, code, trial, horizon, base)
    return root, base, sizes, row["legacy_material_gaps"], digest(trial), frozen["policy_hash"]


def _document(doc, code):
    """先筛掉当时不能用的内容。旧 available_at 仅是一项候选时间声明，不证明已取得同版生产回执。"""
    try:
        reject_directory_evidence(doc)
    except ValueError:
        return "DIRECTORY"
    if doc.get("kind") in {"ACCOUNT_SNAPSHOT", "DISCLOSURE_SEARCH", "LEDGER", "HOLDING"}:
        return "PRIVATE_OR_DIRECTORY"
    if (doc.get("official_intraday_observation") or doc.get("session") == "REGULAR_INTRADAY"
            or "INTRADAY" in str(doc.get("kind", "")).upper()):
        return "AUXILIARY"
    try:
        _public_source(doc, code, CUTOFF)
        seen = stamp(doc["available_at"])
        if seen > stamp(CUTOFF) or any(stamp(doc[k]) > seen for k in ("received_at", "published_at") if doc.get(k)):
            return "LATE"
    except (KeyError, ValueError, TypeError, AttributeError):
        return "TIME_OR_ORIGIN_UNPROVEN"
    if not doc.get("body") or digest(doc["body"]) != doc.get("body_hash") or not doc.get("source_hash"):
        return "CONTENT_UNPROVEN"
    return "CANDIDATE"


def _catalogue(data):
    """构建本地可定位索引，按全部冻结记录生成，既不以审阅排序也不选引文。"""
    texts = catalog_v2(data)
    _require(len(texts) == len(data["documents"]) + len(data["facts"]))
    state = {("DOCUMENT", doc["id"]): _document(doc, data["fund_code"]) for doc in data["documents"]}
    for ref, fact in data["facts"].items():
        links = fact.get("source_refs")
        ok = (isinstance(links, list) and links and all(state.get(("DOCUMENT", key)) == "CANDIDATE"
                                                        for key in links))
        try:
            reject_directory_evidence(fact)
        except ValueError:
            ok = False
        key = ("FACT", ref)
        state[key] = "CANDIDATE" if ok and texts[key] else "FACT_SOURCE_UNPROVEN"
    _require(set(texts) == set(state))
    # 索引只留本地。编号以完整冻结包的排序为准，筛掉一项不能把编号转给其他材料。
    slots = {key: (number, digest(texts[key])) for number, key in enumerate(sorted(texts), 1)
             if state[key] == "CANDIDATE"}
    return texts, slots, state


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, list):
        for value in obj:
            yield from _strings(value)
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _strings(value)


def _prepare(code):
    from app.services.fund_stage5_context import project_ordinary, verify_ordinary

    root, data, sizes, gaps, packet, policy = _inputs(code)
    version = digest(data)
    texts, slots, state = _catalogue(data)
    ordinary = project_ordinary(data)
    verify_ordinary(data, ordinary)
    _require(digest(data) == version and isinstance(ordinary["blockers"], list)
             and all(isinstance(x, str) and BLOCKER.fullmatch(x) for x in ordinary["blockers"]))
    labels = frozenset(_strings(ordinary))
    info = dict(base_bytes=sizes["T1"], full_bytes=sum(sizes.values()), ordinary_bytes=size(ordinary),
                ordinary_blockers=ordinary["blockers"], frozen_periods=len(sizes),
                catalogue=dict(Counter(state.values())),
                indexed_candidates=len(slots), legacy_gaps=len(gaps),
                legacy_gap_literals_in_ordinary=sum(gap in labels for gap in gaps),
                freeze_after_information_cutoff=stamp(data["as_of"]) > stamp(CUTOFF),
                positive_share_snapshot="UNPROVEN", current_f02_receipts="NOT_FROZEN",
                verified_precutoff_receipts=0, catalogue_in_ordinary=False,
                ordinary_equivalence="UNPROVEN")
    return dict(info=info, root=root, packet=packet, policy=policy, labels=labels, texts=texts, slots=slots,
                state=state,
                data={k: data[k] for k in ("fund_code", "documents", "facts")})


def _read_answers(source):
    code = source["data"]["fund_code"]
    reviews, _ = old._read(source["root"] / "trial/reviews.json", pin=old.PINS[code][-1])
    _require(len(reviews) == len(old.PERIODS) and {r["horizon"] for r in reviews} == set(old.PERIODS)
             and all(r["fund_code"] == code and r["policy_hash"] == source["policy"]
                     and r["packet_hash"] == source["packet"] for r in reviews))
    return reviews


def _audit(data, key):
    """只为后验对照读取旧审阅实际涉及的原件。此处结果不能改变既成的输入或索引。"""
    try:
        validate_reading_evidence(data, [dict(kind=key[0], ref=key[1])], CUTOFF)
        return "SOURCE_CHECKED"
    except FileNotFoundError:
        return "MISSING_ORIGINAL"
    except (ValueError, TypeError, KeyError) as exc:
        if str(exc) == "COMMANDER_DIRECTORY_IS_NOT_VERIFIED_EVIDENCE":
            return "DIRECTORY"
        return "ORIGINAL_UNPROVEN"


def _quotes(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _quotes(item)
    elif isinstance(obj, dict):
        if set(obj) == {"kind", "ref", "text"}:
            yield obj
        else:
            for item in obj.values():
                yield from _quotes(item)


def _period(source, review, audit):
    texts, slots = source["texts"], source["slots"]
    spans, by_ref = defaultdict(list), {}
    for row in review["reading"]:
        key, begin, end = (row["kind"], row["ref"]), row["start"], row["end"]
        _require(key in texts and type(begin) is type(end) is int and 0 <= begin < end <= len(texts[key]))
        _require(by_ref.setdefault(key[1], key) == key)
        spans[key].append((begin, end))
        if key not in audit:
            audit[key] = _audit(source["data"], key)
    _require(spans)
    available = {key for key in spans if key in slots and digest(texts[key]) == slots[key][1]}
    traced = {key for key in available if audit[key] == "SOURCE_CHECKED"}
    counts = {}

    def measure(name, groups):
        groups = list(groups)
        counts[name] = dict(total=len(groups), in_index=sum(bool(g) and g <= available for g in groups),
                            source_checked=sum(bool(g) and g <= traced for g in groups))

    def refs(row):
        return {by_ref[ref] for ref in row.get("refs", [])}

    def locate(quote):
        key, fragment = (quote["kind"], quote["ref"]), quote["text"]
        _require(fragment and key in spans and any(texts[key].find(fragment, a, b) >= 0 for a, b in spans[key]))
        return key

    def related(factor):
        _require(factor["quotes"])
        return {by_ref[ref] for ref in factor.get("coverage_refs", [])} | {locate(q) for q in _quotes(factor)}

    factors = {f["id"]: related(f) for f in review["factors"]}
    _require(len(factors) == len(review["factors"]))
    measure("reading", ({key} for key in spans))
    measure("quotes", ({locate(q)} for q in _quotes(review)))
    measure("checks", (refs(row) for row in review["checks"].values()))
    measure("counter_search", [refs(review["checks"]["counter_search"])])
    measure("factors", factors.values())
    measure("dominant", (factors[key] for key in review["dominant_factors"]))
    measure("counter", (factors[key] for key in review["strongest_counter"]))
    for field in ("scenarios", "sensitivity_cases"):
        measure(field, map(refs, review[field]))
    # 文本条件是审阅产生的判断。这里只对照精简包中是否已有完全相同的独立字段，不由引文推断语义等价。
    for field in ("change_conditions", "recovery_conditions", "limitations", "abstention_reasons"):
        values = review[field]
        counts[field] = dict(total=len(values), literal_in_ordinary=sum(v in source["labels"] for v in values))
    counts["counter_search_recorded"] = bool(review.get("counter_search_scope") and review.get("counter_search_result"))
    counts["gap_impact_recorded"] = bool(review["period_assessment"].get("missing_effect"))
    return counts


def _compare(source):
    reviews = _read_answers(source)
    audit = {}
    periods = {r["horizon"]: _period(source, r, audit) for r in reviews}
    excluded = Counter(source["state"][k] for k in audit if k not in source["slots"])
    return dict(**source["info"], status="HISTORICAL_ONLY", reviewed_periods=len(periods), periods=periods,
                reading_references=len(audit), original_audit=dict(Counter(audit.values())),
                excluded_reading_references=dict(excluded),
                indexed_references=len(source["slots"].keys() & audit.keys()),
                indexed_and_checked=sum(k in source["slots"] and v == "SOURCE_CHECKED" for k, v in audit.items()))


def run():
    """只返回计数与缺项。缺少原封存版本时拒绝替换为现有最新版或使用另一份审阅。"""
    planned, funds = {}, {}
    invalid = (ValueError, TypeError, LookupError, AttributeError, FileNotFoundError, ArithmeticError)
    for code in PINS:
        try:
            planned[code] = _prepare(code)
        except invalid:
            funds[code] = dict(status="FREEZE_UNPROVEN", ordinary_equivalence="UNPROVEN")
    for code, source in planned.items():
        try:
            funds[code] = _compare(source)
        except invalid:
            funds[code] = dict(**source["info"], status="REVIEW_UNPROVEN")
    complete = all(row["status"] == "HISTORICAL_ONLY" for row in funds.values())
    return dict(status="HISTORICAL_ONLY" if complete else "INCOMPLETE", mode="INPUT_FIRST_T17",
                current_batch_verified=False, production_accepted=0, switch_approved=False, funds=funds)
