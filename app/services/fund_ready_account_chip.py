"""按同一月、同一份额、同版报告读 008888 的指数、官网基准与冻结同类组。"""

from datetime import date, datetime, timedelta
from decimal import Decimal

from app.services.direction_1d_protocol import digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import read
from app.services.fund_rating_reviewed_snapshot import archive_root
from app.services.fund_rating_thematic_performance import fund_wealth
from app.services.fund_rating_thematic_source import RawArchive
from app.services.material_content import source_exists

CODE = "008888"
OFFICIAL = "https://www.chinaamc.com/fund/008888/yjzoust_all.js"


def _require(value, reason):
    if not value:
        raise ValueError("READY_CHIP_" + reason)


def _index_days(archive, key, days):
    ref = archive.original(key)
    params = ref["params"]
    _require(ref["api_name"] == "index_daily" and ref["url"] == "https://api.tushare.pro"
             and params == ref["params_without_credentials"] and params["ts_code"] == "980017.SZ"
             and str(date.fromisoformat(params["start_date"])) == days[0]
             and str(date.fromisoformat(params["end_date"])) == days[-1], "INDEX_REQUEST")
    selected = set()
    for row in archive.table(key, symbol="980017.SZ"):
        day = str(date.fromisoformat(row["trade_date"]))
        close = Decimal(str(row["close"]))
        _require(day not in selected and close.is_finite() and close > 0, "INDEX_ROW")
        selected.add(day)
    _require(selected <= set(days), "INDEX_CALENDAR")
    return sorted(selected)


def _official(archive, key):
    # 严格按官网实测日期取交集。即使按合同试算与已知值相容，也不补齐未发布日。
    _require(archive.original(key)["url"] == OFFICIAL, "BENCHMARK_SHARE")
    return official_values(archive.json(key))


def official_values(doc):
    values = {}
    for raw_day, level in zip(doc["ShowData"], doc["JiZhunName"], strict=True):
        day = str(date.fromisoformat(raw_day))
        value = Decimal(str(level))
        _require(day not in values and value.is_finite() and value > -100, "BENCHMARK_ROW")
        values[day] = value
    _require(values and list(values) == sorted(values), "BENCHMARK_ORDER")
    return values


def _in_time(ref, cutoff, grant):
    acquired = datetime.fromisoformat(ref["acquired_at"])
    if acquired > cutoff or (ref.get("http_status") != 200 and ref.get("archive_kind") == "ORIGINAL"):
        return False
    api = ref.get("api_name")
    return not api or bool(grant and grant.verified <= cutoff and api in grant.apis
                           and acquired + timedelta(days=grant.retention) > cutoff)


def _peers(perf, days, cutoff, grant):
    # 有效的同类组不代表费用、同行资格、分红覆盖已经审核完毕，原有缺口分别保留。
    key = perf["cohort_ref"]
    cohort = perf["sources"][key]
    if not _in_time(cohort, cutoff, grant):
        return [], {}
    archive = RawArchive(dict(perf, sources={key: cohort}), archive_root())
    group = archive.json(key)
    peers = group["peers"]
    _require(peers == ["012630", "012970"] and set(perf["funds"]) == {CODE, *peers}
             and CODE in group["target_all_share_classes_excluded"] and stamp(group["frozen_at"]) <= stamp(cutoff),
             "PEERS")
    result = {}
    for code in peers:
        spec = perf["funds"][code]
        keys = [spec["public_curve_ref"], *spec["nav_refs"], *spec["dividend_refs"]]
        refs = {k: perf["sources"][k] for k in keys}
        if not all(_in_time(ref, cutoff, grant) for ref in refs.values()):
            continue
        source = RawArchive(dict(perf, sources=refs), archive_root())
        for field, api in (("nav_refs", "fund_nav"), ("dividend_refs", "fund_div")):
            for key in spec[field]:
                ref = source.original(key)
                _require(ref["api_name"] == api and ref["params"] == ref["params_without_credentials"]
                         and ref["url"] == "https://api.tushare.pro", "PEER_REQUEST")
        _, audit = fund_wealth(source, spec, code, days)
        result["nav:" + code] = [d for d in days if d <= audit["announcements"][d] < str(cutoff.date())]
        # 已检查空表和复权一致性，不将一次空回包认作三年分红完整覆盖。
    return peers, result


def chip_coverage(record, dates, cutoff, grant, *, review_end=None):
    """无当月评分时也可核对同月资料。未绑定的观察只用于防重，不给计算放行。"""
    bundle = record["bundle"] if record else None
    end = record["as_of"] if record else review_end
    if not end:
        return [], {}
    path = archive_root() / "pipeline/monthly-input-reviews" / end[:7] / f"{CODE}.json"
    if not source_exists(path):
        return [], {}
    review = read(path)
    if review.get("as_of_date") != end or (bundle and (
            review.get("primary_report_hash") != bundle["original_report_archive"]["sha256"]
            or review.get("legal_name") != bundle["identity"]["legal_name"])):
        return [], {}
    if not bundle and (not review.get("legal_name") or not review.get("primary_report_hash")):
        return [], {}
    inputs = review.get("r5_inputs") or {}
    perf = inputs.get("performance")
    if not perf or not dates:
        return [], {}
    _require(all(item["as_of_date"] == end and item["fund_code"] == CODE for item in (review, inputs, perf))
             and perf["share_class"] == review["share_class"] == "C" and (not bundle or bundle["share_class"] == "C")
             and stamp(perf["verified_at"]) <= stamp(cutoff), "SCOPE")
    # 避免同月目录中两个版本混用。登记正文和嵌套观察必须指向同一批原字节。
    _require(all(digest(inputs["sources"].get(k)) == digest(v) for k, v in perf["sources"].items()), "VERSION")
    start = str(int(end[:4]) - 3) + end[4:7]
    baseline = max((d for d in dates if d.startswith(start)), default=None)
    if not baseline or dates[-1] != end:
        return [], {}
    days = [d for d in dates if d >= baseline]
    peers, available = _peers(perf, days, cutoff, grant)
    index, official = perf["index_ref"], perf["official_benchmark_ref"]
    keys = {index, official} | {k for k, ref in inputs["sources"].items() if ref.get("url") == OFFICIAL}
    refs = {k: inputs["sources"][k] for k in keys if _in_time(inputs["sources"][k], cutoff, grant)}
    archive = RawArchive(dict(perf, sources=refs), archive_root()) if refs else None
    if index in refs:
        available["index_980017"] = _index_days(archive, index, days)
    if official in refs:
        series = _official(archive, official)
        for key in refs.keys() - {index, official}:
            previous = _official(archive, key)
            _require(all(series.get(day) == level for day, level in previous.items()), "BENCHMARK_CONFLICT")
        available["official_benchmark"] = [d for d in days if d in series]
    if review_end:
        # 旧查询的授权没有随原件留存。现行登记不得倒推覆盖其生效前的查询。
        observed = {}
        for field in tuple(available):
            if field == "official_benchmark":
                keys = [official]
                reason = "ISSUER_REUSE_RIGHTS_PENDING"
            else:
                keys = [index] if field == "index_980017" else perf["funds"][field.split(":")[1]]["nav_refs"]
                if bundle and grant and all(
                        grant.verified <= datetime.fromisoformat(perf["sources"][k]["acquired_at"]) for k in keys):
                    continue
                reason = "HISTORICAL_GRANT_PENDING" if bundle else "DOSSIER_BINDING_PENDING"
            observed[field] = dict(dates=available.pop(field), reason=reason, originals=keys)
            if field == "official_benchmark":
                observed[field]["levels"] = digest([[d, str(series[d].normalize())] for d in observed[field]["dates"]])
        if observed:
            available["_observations"] = observed
    return peers, available
