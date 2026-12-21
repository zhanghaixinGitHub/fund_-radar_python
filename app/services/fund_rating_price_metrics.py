"""008888 月评的指数价格复核。只读现行授权原件，不给基金评分、合同基准或排名赋值。"""

import json
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from statistics import stdev

from app.services import fund_008888_benchmark as main
from app.services import fund_008888_history as history
from app.services import fund_008888_rating_indexes as peers
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_quotes import _owner
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_f03_nav_source import SourceIssue
from app.services.fund_f03_sources import Unavailable, _reason
from app.services.fund_ready_account import _session
from app.services.fund_ready_sources_receipts import DEFAULT_DIRECTORY, TS, Proofs, check, path_for
from app.services.fund_stage4_rating_access import _unique
from app.services.material_file_access import original_bytes

SINCE = datetime(2026, 12, 19, 9, 35, tzinfo=ZONE)
PRIMARY = "980017.SZ"
NAMES = {PRIMARY: "国证半导体芯片指数", **{k: v[1] for k, v in peers.EXPECTED.items()}}
BASIS = "PRICE_COMPONENT_ONLY"
REVISION = "008888-index-close-v1"
LIMITS = (
    "按指数日收盘价计算，不含现金项、不代表基金含分红收益或实际回撤。",
    "仍需有效合同、税后活期逐日计提与组合规则及官网基准核验，不能直接计算跟踪误差或基准排名。",
    "基金同期收益、排名和实际回撤另核授权复权净值。现金分配和实施证据单独核对。",
)


def _percent(value):
    return format((value * 100).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP), "f")


def _window(levels, days, years):
    """与月评采用同一月末起点。波动率仅描述价格，按日收益样本标准差乘 √250。"""
    check(years in (1, 3) and len(days) >= 3 and days == sorted(set(days)), "WRONG_BASIS")
    with localcontext() as ctx:
        ctx.prec = 42
        first = previous = peak = levels[days[0]]
        check(first.is_finite() and first > 0, "CONFLICT")
        high_day, peak_date, trough_date = days[0], None, None
        maximum = Decimal(0)
        changes = []
        for day in days[1:]:
            close = levels[day]
            check(close.is_finite() and close > 0, "CONFLICT")
            changes.append(close / previous - 1)
            if close > peak:
                peak, high_day = close, day
            loss = 1 - close / peak
            if loss > maximum:
                maximum, peak_date, trough_date = loss, high_day, day
            previous = close
        growth = previous / first
        return dict(start=days[0], end=days[-1], sessions=len(days), observations=len(changes),
                    return_pct=_percent(growth - 1),
                    annualized_return_pct=_percent(growth ** (Decimal(1) / years) - 1),
                    max_drawdown_pct=_percent(maximum), peak_date=peak_date, trough_date=trough_date,
                    annualized_volatility_pct=_percent(stdev(changes) * Decimal(250).sqrt()))


def _month_ends(days):
    check(days == sorted(set(days)) and len(days) == 726
          and days[0] == history.START and days[-1] == history.AS_OF, "WRONG_BASIS")
    ends = list({d[:7]: d for d in days}.values())
    check(len(ends) == 37 and ends[0] == history.START and ends[-13] == "2025-11-28"
          and ends[-1] == history.AS_OF, "WRONG_BASIS")
    return ends


def _levels(raw, symbol, days):
    # 统一以当前收件字节重算，兼容供应商按日期倒序返回。拒绝字符串价格、重复日和缺口。
    check(0 < len(raw) <= peers.LIMIT, "TRUNCATED")
    doc = json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique)
    check(type(doc["code"]) is int and doc["code"] == 0, "PROVIDER_REJECTED")
    data = doc["data"]
    check(data["fields"] == main.QUERY["fields"] and data["has_more"] is False
          and isinstance(data["items"], list) and len(data["items"]) == len(days), "TRUNCATED")
    levels = {}
    for item in data["items"]:
        check(isinstance(item, list) and len(item) == 3 and item[0] == symbol, "WRONG_BASIS")
        key, value = item[1:]
        check(isinstance(key, str) and len(key) == 8 and key.isascii() and key.isdigit()
              and type(value) in (int, Decimal), "WRONG_BASIS")
        day = date.fromisoformat(key).isoformat()
        close = Decimal(value)
        check(day not in levels and close.is_finite() and close > 0, "CONFLICT")
        levels[day] = close
    check(sorted(levels) == days, "WRONG_BASIS")
    return levels


def _primary(context, at, days):
    # 旧件只核对同日修订。返回给指标计算的值只来自现行许可下单独签发的收件。
    inputs = history._inputs(at)["r5_inputs"]
    check(inputs["performance"]["index_ref"] == main.INDEX, "VERSION_CHANGED")
    archived = history._archive(inputs, [main.INDEX], at)
    ref = archived.original(main.INDEX)
    check(ref["source_code"] == TS and ref["method"] == "POST" and ref["url"] == main.URL
          and ref["api_name"] == main.QUERY["api"] and ref["http_status"] == 200
          and ref["params"] == ref["params_without_credentials"] == main.QUERY["params"], "WRONG_BASIS")
    prior = main._series(archived.raw[main.INDEX], days)
    proof = main._proof(context["owner_hash"], context["grant"], at, days, prior)
    check(proof["status"] == "CHECKED", "CONFLICT" if proof["status"] == "CONFLICT" else "UNVERIFIED")
    key = proof["original"]
    raw = original_bytes(path_for(key), expected_hash=key)
    check(sha256(raw).hexdigest() == key and len(raw) == proof["original_bytes"], "VERSION_CHANGED")
    return _levels(raw, PRIMARY, days), dict(prices=proof, compared_to=main.INDEX)


def _peer(proofs, context, symbol, at, days):
    basic = peers._binding(context, symbol, peers.BASIC, None)
    identity = peers._read(proofs, basic, at, days)
    binding = peers._binding(context, symbol, peers.DAILY, identity["proof"])
    raw, prices = peers._packet(proofs, binding, at)
    check(stamp(identity["received_at"]) <= stamp(prices["received_at"]), "LATE")
    return _levels(raw, symbol, days), dict(identity=identity, prices=prices)


def review(at):
    """核对授权、本人正份额、冻结名单及每条原件。单条缺失不补值，整体验权失败拒绝计算。"""
    check(isinstance(at, datetime) and at.utcoffset() is not None
          and SINCE <= at <= now() < history.NEXT_MONTH, "LATE")
    at = at.astimezone(ZONE)
    owner = _owner()
    days = history._calendar()
    ends = _month_ends(days)
    recent = days[days.index(ends[-13]):]
    try:
        with _session() as session:
            context = peers._context(session, owner, at)
    except SourceIssue as exc:
        # 目录凭据与行情分开核；统一为外层只读巡检能处理的错误码。
        reason = str(exc)
        raise Unavailable(reason if reason in {"NO_PERMISSION", "DENIED", "EXPIRED"} else "UNVERIFIED") from exc
    check(context["owner_hash"] == owner and context["fund_code"] == history.CODE
          and context["share"] == "C" and context["as_of"] == history.AS_OF and context["purpose"] == "RATING"
          and context["source"] == TS and context["basis"] == BASIS, "DENIED")
    proofs = Proofs(DEFAULT_DIRECTORY)
    rows = {}
    for symbol, name in NAMES.items():
        try:
            levels, evidence = (_primary(context, at, days) if symbol == PRIMARY
                                else _peer(proofs, context, symbol, at, days))
            check(sorted(levels) == days, "WRONG_BASIS")
            rows[symbol] = dict(name=name, status="PRICE_VERIFIED", evidence=evidence,
                                one_year=_window(levels, recent, 1), three_year=_window(levels, days, 3),
                                month_ends=len(ends), levels_hash=digest([[d, str(levels[d])] for d in days]))
        except peers.ERRORS as exc:
            rows[symbol] = dict(name=name, status=_reason(exc))
    # 读取收盘期间发生撤权、换账号或跨月，全部弃用，包括早先已读完的价格序列。
    with _session() as session:
        current = now()
        check(at <= current < history.NEXT_MONTH, "LATE")
        check(_owner() == owner and peers._grant(session, current) == context["grant"], "DENIED")
    missing = {k: row["status"] for k, row in rows.items() if row["status"] != "PRICE_VERIFIED"}
    return dict(fund_code=history.CODE, as_of=history.AS_OF, checked_at=at.isoformat(), revision=REVISION,
                basis=BASIS, calendar=digest(days), sessions=len(days), month_ends=ends,
                grant=context["grant"]["version"], catalog=context["catalog"], frozen=context["frozen"],
                source=TS, rows=rows, price_series=len(rows) - len(missing), missing=missing,
                composite_verified=False, fund_total_return_verified=False, score_eligible=False,
                limits=list(LIMITS), network_requests=0, production_writes=0, published=False)


def brief(report):
    """当期复查只展示覆盖、主指数及缺口，完整证据可从同版原件重算。"""
    primary = report["rows"][PRIMARY]
    return dict(as_of=report["as_of"], basis=report["basis"], price_series=report["price_series"],
                sessions=report["sessions"], month_ends=len(report["month_ends"]), missing=report["missing"],
                primary={k: primary[k] for k in ("status", "one_year", "three_year") if k in primary},
                version=digest({k: v for k, v in report.items() if k != "checked_at"}),
                composite_verified=False, fund_total_return_verified=False, score_eligible=False)
