"""独立核对 F04 对照包。上游已完成 F02 原件复核，这里只读固定索引和内存快照。"""

from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal

from app.repositories import fund_evidence_index as repo
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import PUBLIC, hashed, stamp
from app.services.fund_f03_impact import OUTPUTS, VERIFIED, report
from app.services.fund_f04_archive import size

_TOP = frozenset("""
    version comparison_only evidence_eligible fund batch cutoff binding manifest rules evidence gaps pending
    metrics specialty_gaps impacts holding previous rating coverage targets checks needs_review details templates
""".split())
_RULES = ("rule_version", "model_version", "calculation_version")
_LINKS = ("blocked", "weaker", "unresolved", "risks", "required", "verified")
_PREFIX = "F04_EQUIVALENCE_"


def _require(ok, dimension):
    if not ok:
        raise ValueError(_PREFIX + dimension)


def _same(actual, expected, dimension):
    # 不能用 Python 的 True == 1 比较模型会读到的值。
    _require(canonical(actual) == canonical(expected), dimension)


def _keys(mapping, names, dimension):
    _require(isinstance(mapping, dict) and mapping.keys() == set(names), dimension)


def _bounded(plan, restored, data, packet):
    scope = plan.scope
    keys = scope.keys()
    _keys(packet, _TOP | ({"ordinary"} & packet.keys()), "SCHEMA")
    _require(packet["version"] == "F04_SHADOW_V2" and packet["comparison_only"] is True
             and packet["evidence_eligible"] is False and not restored["changed_inputs"], "SCOPE")
    _require(packet["fund"] == restored["fund_code"] == data["fund_code"] == scope.fund_code
             and packet["batch"] == restored["batch_id"] == data["batch_id"] == scope.batch_id
             and packet["cutoff"] == scope.cutoff
             and stamp(data["information_cutoff"]) == stamp(restored["cutoff"]) == keys["cutoff"]
             and packet["binding"] == data["f03_research"]["binding"] == digest(keys), "SCOPE")
    # 以不可变节点为锚。即使有人同时改摘要、完整输入和自报摘要值，也必须符合原有冻结清单。
    node = repo.read_node(plan.store.conn, hashed(packet["manifest"]), "MANIFEST")["data"]
    _same(node["scope"], keys, "MANIFEST")
    _require(node["pending_hash"] == digest(restored["pending"])
             and node["periods_hash"] == digest(restored["periods"]), "MANIFEST")
    for key in ("manifest_id", "references", "results", "published_at", *_RULES):
        _same(node[key], restored[key], "MANIFEST")
    _same(packet["rules"], {k: getattr(plan, k) for k in _RULES}, "RULES")
    _same(packet["rules"], {k: node[k] for k in _RULES}, "RULES")
    _same(packet["pending"], restored["pending"], "PENDING")
    _same([ref["receipt_id"] for ref in restored["references"]], sorted(plan.receipts), "RECEIPT")
    _same(node["results"], sorted(set(plan.results)), "RESULTS")
    _require(set(plan.pending) <= set(restored["pending"]), "PENDING")
    return keys


def _periods(restored, data, packet):
    for group in (restored["packets"], restored["periods"], packet["targets"]):
        _keys(group, PERIODS, "PERIODS")
    window, calendar = data.get("window") or {}, data.get("calendar_evidence") or {}
    base = window.get("base_nav_date") or calendar.get("base_date")
    first = window.get("target_nav_date") or calendar.get("target_date")
    _same(packet["targets"]["T1"], dict(base=base, target=first, status="BOUND" if base and first else "UNVERIFIED"),
          "DATES")
    hashes = {}
    for period, full in restored["packets"].items():
        content = full["input"]
        hashes[period] = digest(content)
        _require(digest(full) == restored["periods"][period]["packet_hash"] and full["input_hash"] == hashes[period],
                 "FROZEN_INPUT")
        if period == "T1":
            _same(content, data, "FROZEN_INPUT")
            continue
        _same(content["data"], data, "FROZEN_INPUT")
        target = packet["targets"][period]
        _same(target, content["dates"], "DATES")
        _require(target["horizonId"] == content["horizon_id"] == period
                 and (not base or target.get("baseNavDate") == base)
                 and (not first or target.get("startDate") == first), "DATES")
    research = data["f03_research"]
    _same(packet["checks"], dict(facts=digest(research["facts"]), items=digest(research["items"]),
                                inputs=hashes, analysis=research["analysis_hash"]), "CHECKS")


def _details(items, packet):
    # 反向展开模板，按原事项逐个输出核重要性、影响及其原因。非缺项和 NONE 也要对。
    ids = [item["id"] for item in items]
    _require(len(ids) == len(set(ids)), "ITEMS")
    _keys(packet["details"], ids, "ITEMS")
    templates = packet["templates"]
    _keys(templates, (str(i + 1) for i in range(len(templates))), "TEMPLATES")
    _require(len({digest(v) for v in templates.values()}) == len(templates), "TEMPLATES")
    seen, uses, gaps = set(), defaultdict(list), set()
    for item in items:
        key = item["id"]
        template, event, ref = packet["details"][key]
        _require(isinstance(template, str) and template in templates, "TEMPLATES")
        seen.add(template)
        _same([event, ref], [item.get("event_at"), item.get("ref")], "ITEM_REFERENCE")
        terms = templates[template]
        _keys(terms, {"phase", "status", "reason", "next", "recheck", "effects"}, "TEMPLATES")
        for name in ("phase", "status", "reason", "next", "recheck"):
            _same(terms[name], item[name], "DETAILS")
        _keys(terms["effects"], OUTPUTS, "EFFECTS")
        for output in OUTPUTS:
            effect = item["effects"][output]
            _same(terms["effects"][output], [effect["priority"], effect["effect"], effect["reason"]], "EFFECTS")
        if item["status"] in VERIFIED:
            uses[item["receipt_id"]].append(item)
        else:
            _require(not item.get("receipt_id") and key in packet["pending"], "GAPS")
            gaps.add(key)
            visible = {k: v for k, v in terms["effects"].items() if v[1] != "NONE"}
            _same(packet["gaps"][key], {**terms, "field": item["field"], "effects": visible}, "GAPS")
    _require(seen == templates.keys(), "TEMPLATES")
    _keys(packet["gaps"], gaps, "GAPS")
    _same(packet["coverage"], Counter(item["status"] for item in items), "COVERAGE")
    return uses


def _full_fact(data, ref, raw_hash, fact):
    if (fact["kind"], fact["market"], fact["basis"]) != ("INDEX", "CN", "PRICE"):
        record = data["evidence_facts"][ref["fact_version_id"]]
        _same(record, dict(ref=ref, value=fact["value"], raw_sha256=raw_hash), "FROZEN_FACT")
        return
    symbol = fact["entity"].removeprefix("index:")
    actual = data["market"][symbol]
    _require(actual["date"] == fact["period"] and actual["source_ref"] == f"reference-quote:{symbol}:{raw_hash}",
             "FROZEN_MARKET")
    for name, field in (("close", "close"), ("previous_close", "pre_close"), ("change_pct", "pct_chg"),
                        ("turnover_thousand_cny", "amount")):
        _require(type(actual[name]) in (float, int)
                 and Decimal(str(actual[name])) == Decimal(str(fact["value"][field])), "FROZEN_MARKET")


def _visible(value, depth=0):
    """从冻结值检查允许隐藏的内容，不能由制包器自己解释某一字段为什么漏了。"""
    from app.services.fund_f04_brief import EXCLUDED

    if depth > 5 or (isinstance(value, str) and (len(value) > 400 or "<html" in value.lower())):
        return {"lookup_required": True}
    if isinstance(value, list):
        if len(value) <= 10:
            return [_visible(item, depth + 1) for item in value]
        return dict(count=len(value), first=_visible(value[0], depth + 1), last=_visible(value[-1], depth + 1),
                    lookup_required=True)
    if isinstance(value, dict):
        sensitive = ("password", "secret", "token", "credential", "apikey", "api_key", "account", "cookie")
        return {k: _visible(v, depth + 1) for k, v in value.items()
                if k.lower() not in EXCLUDED and not any(tag in k.lower() for tag in sensitive)}
    return value


def _evidence(plan, restored, data, packet, uses, findings):
    # 不经过制包的 _field。已核事实的三类引用必须回到同一账户的同一张授权回执。
    refs = {ref["receipt_id"]: ref for ref in restored["references"]}
    _require(uses.keys() == refs.keys() and len(refs) == len(restored["references"]), "RECEIPT")
    _keys(packet["evidence"], (str(i + 1) for i in range(len(refs))), "NUMBER")
    aliases, lookups = set(), []
    scope, conn = plan.scope, plan.store.conn
    today = datetime.fromisoformat(scope.cutoff).astimezone(ZONE).date()
    for i, (receipt, rows) in enumerate(uses.items(), 1):
        number = str(i)
        entry, ref = packet["evidence"][number], refs[receipt]
        fields, proof = repo.read_use(conn, receipt, scope.keys())
        fact_id, source_id = ref["fact_version_id"], ref["source_version_id"]
        fact = repo.read_node(conn, fact_id, "FACT")["data"]
        origin = repo.read_node(conn, source_id, "SOURCE")["data"]
        raw_hash = hashed(origin["raw_sha256"])
        _require(fields["fact_id"] == fact_id and fact["source_version_id"] == proof["source_version_id"] == source_id
                 and proof["raw_sha256"] == raw_hash and fact["value_hash"] == digest(fact["value"])
                 and fact["kind"] in PUBLIC and proof["purpose"] == "PREDICTION"
                 and stamp(fact["happened_at"]) <= stamp(proof["published_at"]) <= scope.keys()["cutoff"]
                 <= stamp(proof["checked_at"]) < stamp(proof["expires_at"]), "PROVENANCE")
        identifiers = {fact_id, source_id, raw_hash}
        _require(all(r["ref"] in identifiers and r["field"] == fact["field"] for r in rows), "ITEM_REFERENCE")
        aliases.update({receipt, *identifiers})
        _full_fact(data, ref, raw_hash, fact)
        meta = dict(field=fact["field"], entity=fact["entity"], basis=fact["basis"], kind=fact["kind"],
                    day=fact["period"], source=origin["provider"], published=proof["published_at"],
                    checked=proof["checked_at"], version=fact_id, source_version=source_id, raw_sha256=raw_hash,
                    receipt=receipt, uses=[r["id"] for r in rows])
        if fact["kind"] == "REPORT":
            age = (today - date.fromisoformat(fact["period"])).days
            _require(age >= 0, "DATES")
            meta["report_age_days"] = age
        _same({k: v for k, v in entry.items() if k not in {"value", "deferred"}}, meta, "PROVENANCE")
        value = _visible(fact["value"])
        if size(value) > 1536:
            value = {"lookup_required": True}
        _same(entry["value"], value, "VALUE")
        _require(entry["deferred"] is (canonical(entry["value"]) != canonical(fact["value"])), "DEFERRED")
        if "lookup_required" in canonical(entry["value"]):
            lookups.append("evidence:" + number)
    _require(set(findings["specialty"]["evidence_refs"]) <= aliases, "UNBOUND_REFERENCE")
    return lookups


def _metric(raw, brief, counts):
    """从完整指标向下核每个叶子。仅允许连续的日期清单缩写，首尾和摘要也必须吻合。"""
    if isinstance(raw, dict):
        _keys(brief, raw, "METRICS")
        for name, value in raw.items():
            _metric(value, brief[name], counts)
    elif isinstance(raw, list):
        if isinstance(brief, dict):
            _require(len(raw) > 5 and all(isinstance(day, str) and date.fromisoformat(day).isoformat() == day
                                          for day in raw), "METRIC_SERIES")
            _same(brief, dict(count=len(raw), first=raw[0], last=raw[-1], digest=digest(raw)), "METRIC_SERIES")
            counts["metric_series"] += 1
        else:
            _require(isinstance(brief, list) and len(brief) == len(raw), "METRICS")
            for value, shown in zip(raw, brief, strict=True):
                _metric(value, shown, counts)
    else:
        _same(brief, raw, "METRICS")
        counts["metric_values"] += 1


def _outcomes(packet, findings, previous, counts):
    _metric(findings["specialty"]["metrics"], packet["metrics"], counts)
    _same(packet["specialty_gaps"], findings["specialty"]["gaps"], "SPECIALTY_GAPS")
    _keys(packet["impacts"], OUTPUTS, "OUTPUTS")
    for label in OUTPUTS:
        group = findings["outputs"][label]
        _same(packet["impacts"][label], group, "IMPACTS")
        counts["impact_links"] += sum(len(group[name]) for name in _LINKS)
        counts["risks"] += len(group["risks"])
    _keys(packet["previous"], PERIODS if previous else (), "PREVIOUS")
    for name, prior in previous.items():
        shown = packet["previous"][name]
        _same(shown, prior, "PREVIOUS")
        _require(prior["direction"] in {"UP", "DOWN", "BLOCKED"} and prior["support"] and prior["counter"]
                 and prior["persistence"] and prior["confidence"] and prior["conditions"], "PREVIOUS")
        counts["conditions"] += len(prior["conditions"])
        counts["counterarguments"] += 1


def _verify(plan, restored, data, packet, holding, previous, rating):
    _require(holding and holding["status"] in {"AT_CUTOFF", "ADVICE_ONLY"}, "HOLDING")
    _same(packet["holding"], holding, "HOLDING")
    _same(packet["rating"], rating, "RATING")
    keys = _bounded(plan, restored, data, packet)
    _periods(restored, data, packet)
    findings = report(data)
    items = data["f03_research"]["items"]
    uses = _details(items, packet)
    lookups = _evidence(plan, restored, data, packet, uses, findings)
    missing = []
    for key, present in (("rating", rating), ("prior", previous),
                         ("holding_at_cutoff", holding["status"] == "AT_CUTOFF"),
                         ("window", packet["targets"]["T1"]["status"] == "BOUND")):
        if not present:
            missing.append(key)
    _same(packet["needs_review"], missing + lookups, "REVIEW")
    counts = dict(periods=len(PERIODS), outputs=len(OUTPUTS), items=len(items),
                  verified_items=sum(map(len, uses.values())),
                  evidence=len(uses), gaps=len(packet["gaps"]), effects=len(items) * len(OUTPUTS),
                  templates=len(packet["templates"]), impact_links=0, risks=0, previous_periods=len(previous),
                  counterarguments=0, conditions=0, metric_values=0, metric_series=0,
                  specialty_gaps=len(packet["specialty_gaps"]), pending=len(packet["pending"]), lookups=len(lookups))
    _outcomes(packet, findings, previous, counts)
    groups = dict(scope=[keys, packet["manifest"], packet["rules"], packet["checks"]], evidence=packet["evidence"],
                  details=[packet["details"], packet["templates"], packet["coverage"]], dates=packet["targets"],
                  metrics=packet["metrics"], outcomes=packet["impacts"], references=[holding, previous, rating],
                  gaps=[packet[k] for k in ("gaps", "specialty_gaps", "pending", "needs_review")])
    return dict(exact=True, counts=counts, digests={key: digest(value) for key, value in groups.items()})


def verify_equivalence(plan, restored, data, packet, *, holding, previous, rating):
    """只核归档前对照包的等价性。未验证的普通输入、档案差异和是否切换由调用方另行核对。"""
    try:
        return _verify(plan, restored, data, packet, holding, previous, rating)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith(_PREFIX):
            raise
        raise ValueError(_PREFIX + "INVALID_INPUT") from None
