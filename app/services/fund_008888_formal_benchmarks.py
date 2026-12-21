"""008888 月评的本地基准复查。仅附核对结果，不改逐日准入、待办或已发布的评分。"""

import json
from decimal import Decimal
from hashlib import sha256
from unicodedata import normalize

from bs4 import BeautifulSoup

from app.services import fund_008888_benchmark as main
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_documents as docs
from app.services import fund_008888_rating_indexes as idx
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_daily_scope import FIRST as SINCE
from app.services.fund_008888_quotes import _owner
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_ready_account_chip import official_values
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY, Proofs, check
from app.services.fund_stage4_rating_access import LIMIT, _unique
from app.services.original_downloads import lookup_original

FIELDS = ("cash_rate", "official_benchmark", "peer_benchmarks")
ERRORS = (SourceIssue, *main.INVALID)


def _note(status, basis, remaining, evidence):
    return dict(status=status, basis=basis, remaining=remaining,
                version=digest([history.MONTHLY, status, basis, remaining, evidence]))


def _cash(inputs, cutoff, days, row):
    perf = inputs["performance"]
    keys = [perf[k] for k in ("cash_rate_ref", "cash_rate_directory_ref")]
    archive = history._archive(inputs, keys, cutoff)
    versions, texts = [], []
    for key, path in zip(keys, ("2968995/index.html", "index.html"), strict=True):
        url = history.PBC + path
        ref = archive.original(key)
        check(ref["url"] == url and ref["method"] == "GET" and ref["http_status"] == 200
              and ref["format"] == "html" and ref["bytes"] == len(archive.raw[key]), "WRONG_BASIS")
        texts.append(archive.body(key))
        # 月评原件和共用库可能字节不同。逐版校摘要后再比正文，不给旧件补签。
        saved = lookup_original(url, "html", LIMIT)
        if saved and stamp(saved[1]["received_at"]) <= stamp(cutoff):
            raw, meta = saved
            check(sha256(raw).hexdigest() == meta["sha256"] and len(raw) == meta["byte_count"], "VERSION_CHANGED")
            text = BeautifulSoup(raw.decode("utf-8"), "html.parser").get_text("\n", strip=True)
            check(text == texts[-1], "CONFLICT")
            versions.append((meta["sha256"], meta["received_at"]))
    rate = history.rates(*texts)
    comparison = "两份共用原件的正文也与月评一致。" if len(versions) == 2 else ""
    rights = "缺央行原件的评分复用许可。" if row["status"] == "NO_PERMISSION" else ""
    return _note("CASH_TERMS_REQUIRED",
                 f"央行利率表和调整目录相符。{rate['published_on']} 活期基准年利率为"
                 f"{rate['annual_pct']['demand']}%。{comparison}",
                 rights + f"须核管理人选用的利率及变更、税后口径、年计息天数和节假日计提，"
                 f"才能核对 {len(days)} 日的现金项。", [keys, versions, row["status"], days])


def _issuer(inputs, cutoff, days, available, row):
    check(inputs["performance"]["official_benchmark_ref"] == main.ISSUER
          and row["status"] not in {"CONFLICT", "VERSION_REVIEW"}, "VERSION_CHANGED")
    keys = (main.ISSUER, main.PREVIOUS)
    archive = history._archive(inputs, keys, cutoff)
    curves = []
    for key in keys:
        ref = archive.original(key)
        raw = archive.raw[key]
        check(ref["url"] == main.OFFICIAL and 0 < len(raw) <= LIMIT and sha256(raw).hexdigest() == key,
              "WRONG_BASIS")
        curves.append(official_values(json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)))
    current, prior = curves
    check(stamp(archive.sources[main.PREVIOUS]["acquired_at"]) <= stamp(archive.sources[main.ISSUER]["acquired_at"])
          and all(current.get(day) == value for day, value in prior.items()), "CONFLICT")
    seen = [d for d in days if d in current]
    overlap = sum(d in prior for d in seen)
    usable = set(days).intersection(available.get("official_benchmark", ()))
    held = available.get("_observations", {}).get("official_benchmark", {})
    # 正式入口会从待验日期中扣除获准日期，原始点位摘要仍覆盖旧版的全部观察日。
    check(overlap and set(held.get("dates", ())) == set(seen) - usable, "CONFLICT")
    if held:
        check(held["originals"] == [main.ISSUER]
              and held["levels"] == digest([[d, str(current[d].normalize())] for d in seen]), "CONFLICT")
    gaps = [d for d in days if d not in current and d not in usable]
    missing = f"仍缺 {gaps[0]} 至 {gaps[-1]} 间的 {len(gaps)} 日原值。" if gaps else ""
    rights = ("缺华夏官网组合基准的评分复用许可。" if row["status"] == "NO_PERMISSION"
              else "须复核未准入日期的回执和许可。")
    return _note("ISSUER_REVIEW_REQUIRED",
                 f"华夏 008888 C 两版组合基准在月评区间重合 {overlap} 日，逐日一致。"
                 f"月评原件覆盖 {len(seen)} 日，止于 {seen[-1]}，获准使用 {len(usable)} 日。",
                 missing + rights, [keys, held.get("levels"), row["status"], row.get("original"), sorted(usable), gaps])


def _markets(context, cutoff):
    """只读供应商按编号、市场查询的原回执。即使有同名候选也不自动映射。"""
    proofs = Proofs(DEFAULT_DIRECTORY)
    records = {}
    for market in ("CSI", "SSE", "SZSE"):
        try:
            binding = idx._lookup(context, market)
            raw, info = idx._packet(proofs, binding, cutoff)
            records[market] = dict(proof=info["proof"], matches=idx._matches(raw, binding))
        except ERRORS:
            continue
    return records


def _peers(session, scope, cutoff, days, checks):
    row = checks["peer_benchmarks"]
    group, prices = checks["theme_group"], checks["price_metrics"]
    check(row["source"] == "CHIP_DISCLOSURE" and row["references"] == docs.exposure.MONTHLY
          and group["status"] == "CHECKED" and group["members"] == list(docs.GROUP)
          and prices["as_of"] == history.AS_OF and prices["sessions"] == len(days)
          and prices["basis"] == "PRICE_COMPONENT_ONLY" and prices["composite_verified"] is False,
          "WRONG_BASIS")
    check(set(prices["missing"]) <= {"980017.SZ", *idx.EXPECTED}
          and prices["price_series"] + len(prices["missing"]) == len(docs.INDEXES), "WRONG_BASIS")
    context = idx._context(session, scope.owner_hash, cutoff)
    grant = history._grant_info(session)
    classes, _, proof = docs._replay(grant, docs._binding(grant, scope.owner_hash), cutoff)
    check(digest(proof) == group["receipt"] == context["catalog"] and group["grant"] == grant.fingerprint,
          "VERSION_CHANGED")
    # 同指数产品的现金条款文字可能不同，须核合同后才能决定是否合并回撤样本。
    variants = {}
    for symbol, members in {"980017": docs.exposure.PAIRS,
                            **{s.split(".")[0]: v[2] for s, v in idx.EXPECTED.items()}}.items():
        variants[symbol] = sorted({normalize("NFKC", classes[c].benchmark).replace(" ", "").split("+")[1]
                                   .replace("*", "×") for c in members})
    differing = sorted(k for k, v in variants.items() if len(v) > 1)
    differences = "、".join(differing) + " 的同指数产品现金措辞有差异。" if differing else ""
    missing = sorted(prices["missing"])
    records = _markets(context, cutoff) if "990001.CSI" in missing else {}
    search = ("990001 在三个市场的目录回执均无匹配。"
              if len(records) == 3 and all(not r["matches"] for r in records.values()) else "")
    need = "须核 " + "、".join(missing) + " 的供应商映射及日线。" if missing else ""
    return _note("COMPOSITE_SERIES_REQUIRED",
                 f"{len(classes)} 只联接 C 目录涉及 {len(variants)} 组指数，"
                 f"已核 {prices['price_series']} 组价格。{search}{differences}",
                 need + "逐份核合同、税后计息、再平衡和获准使用的组合日线，再合并相同基准。",
                 [group["receipt"], prices["version"], variants, records])


def apply_existing(session, scope, cutoff, dates, available):
    """按相同账号、截点和月末复查三项，保留正式入口的全部准入边界。"""
    if scope.fund_code != history.CODE:
        return
    checks = available.get("_rating_checks", {})
    for field in FIELDS:
        checks.get(field, {}).pop("local_verification", None)
    if not dates or dates[-1] != history.AS_OF or not SINCE <= cutoff <= now() < history.NEXT_MONTH:
        return
    try:
        days = history._calendar()
        check([d for d in dates if d >= history.START] == days and stamp(scope.cutoff) == stamp(cutoff)
              and scope.owner_hash == _owner(), "DENIED")
        inputs = history._inputs(cutoff)["r5_inputs"]
    except ERRORS:
        return
    for field in FIELDS:
        row = checks.get(field)
        if not row or (row.get("status") == "CHECKED" and
                       (field == "peer_benchmarks" or set(days) <= set(available.get(field, ())))):
            continue
        try:
            if field == "cash_rate":
                note = _cash(inputs, cutoff, days, row)
            elif field == "official_benchmark":
                note = _issuer(inputs, cutoff, days, available, row)
            else:
                note = _peers(session, scope, cutoff, days, checks)
        except ERRORS:
            note = _note("VERSION_REVIEW", "本地复核未通过。", "须复查本期原件、签收时间及授权版本。",
                         [field, row.get("status")])
        row["local_verification"] = note
