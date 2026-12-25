"""只读正式发布记录，按当轮资料、账户、时间和四周期重新验收。"""

import json
import re
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_analysis import PERIODS, analysis_pass, readback_analysis, receipt_valid
from app.services.fund_daily_quality import (
    HORIZONS,
    check_disclosed_portfolio,
    check_forecast_inputs,
    check_ledger,
    quality_code,
    rating_breakdown,
)
from app.services.fund_exposure_common import read
from app.services.prediction_daily_guidance import scheduled_information_cutoff


class DirectionUnavailable(ValueError):
    """四个周期已审阅且发布编号相同，仍缺正式方向。该编号只能用于诊断。"""

    def __init__(self, release_id, horizons):
        self.release_id = release_id
        self.horizons = [h for h in PERIODS if h in horizons]
        super().__init__("DAILY_RELEASE_DIRECTION_UNAVAILABLE:" + ",".join(self.horizons))


def _release_id(periods, code):
    if len(periods) != 4 or {row["horizon"] for row in periods} != HORIZONS:
        raise ValueError("DAILY_RELEASE_FOUR_PERIODS_REQUIRED")
    ids, unavailable = set(), set()
    for row in periods:
        records = row.get("record_ids") or []
        suffix = f":{code}:{row['horizon']}"
        if (not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], str)
                or not records[0].endswith(suffix) or type(row.get("direction_available")) is not bool
                or row.get("review_complete") is not True):
            raise ValueError("DAILY_RELEASE_PERIOD_NOT_VERIFIED")
        if not row["direction_available"]:
            unavailable.add(row["horizon"])
        key = records[0].removesuffix(suffix)
        if not key or key != key.strip() or ":" in key:
            raise ValueError("DAILY_RELEASE_MIXED")
        ids.add(key)
    if len(ids) != 1 or not all(ids):
        raise ValueError("DAILY_RELEASE_MIXED")
    if unavailable:
        # 同一发布下已审阅但暂不判定，不能误报为找不到发布，仍不允许通过。
        raise DirectionUnavailable(ids.pop(), unavailable)
    return ids.pop()


def _read_release(code, expected_id):
    from app.db.session import get_engine
    from app.services.prediction_release_evidence import ReleaseEvidence
    from app.services.prediction_review_v2_publication import public_view

    with get_engine().connect() as connection:
        stored = connection.execute(text("""
            SELECT release_id,archive,adopted_at,views -> CAST(:code AS text) AS published_view
            FROM prediction_review_v2_release WHERE views ? :code
            ORDER BY adopted_at DESC,release_id DESC LIMIT 1
        """), {"code": code}).mappings().first()
        if not stored or str(stored["release_id"]) != expected_id:
            raise ValueError("DAILY_RELEASE_SUPERSEDED")
        archive = stored["archive"]
        if archive.get("publication_type") != "STRICT_V2_TRIAL":
            raise ValueError("DAILY_STRICT_RELEASE_REQUIRED")
        frozen = ReleaseEvidence(connection).read_packet(archive["source_packets"][code], archive=archive)
        cases = [i for i in archive["cases"] if i["case"]["fund_code"] == code]
        packet = json.loads(frozen["canonical_json"])
        packet["published_view"] = public_view(stored["published_view"], stored["adopted_at"])
        return packet, cases, stored["adopted_at"]


def release_binding(state, business, release_id, view, adopted_at, analysis):
    """将当轮 Python 数据库中的正式展示结果与本人评分、建议和发布编号绑定。"""
    from app.services.fund_daily_commander import identity

    rating, = business["ratings"]["readback"]
    item, = business["advice"]["items"]
    code = business["fund_code"]
    if (view["fundCode"] != code or item["fund_code"] != code or rating["fundCode"] != code
            or view.get("releaseId", release_id) != release_id or not item["report_id"]
            or adopted_at.tzinfo is None or datetime.fromisoformat(view["adoptedAt"]) != adopted_at
            or business["identity"] != identity(state) or _release_id(business["periods"], code) != release_id):
        raise ValueError("DAILY_RELEASE_BINDING_CHANGED")
    return dict(batch_hash=digest(identity(state)), release_id=release_id, adopted_at=adopted_at.isoformat(),
                view_hash=digest(view), rating_hash=digest(rating), report_hash=digest(item["report_id"]),
                period_hash=digest(business["periods"]), analysis_hash=digest(analysis))


def _published_periods(view, cases, cutoff):
    """从已校验审阅重建公开字段。不能凭两个下游都拿到相同错版而放行。"""
    from app.services.prediction_review_v2_publication import _public_period, public_view

    actual = view["periods"]
    if tuple(row["horizonId"] for row in actual) != PERIODS:
        raise ValueError("DAILY_RELEASE_VIEW_ORDER")
    adopted = datetime.fromisoformat(view["adoptedAt"])
    by_horizon = {row["case"]["horizon"]: row for row in cases}
    for shown in actual:
        item = by_horizon[shown["horizonId"]]
        row, record, identity = item["case"], item["analysis"], item["workflow_identity"]
        reviewed = datetime.fromisoformat(record["evaluated_at"])
        if (row["period"] != record["period"] or view["marketAsOf"] != record["period"]["base_date"]
                or not cutoff <= reviewed <= adopted):
            raise ValueError("DAILY_RELEASE_VIEW_DATE")
        period = _public_period(row, record, record, record, reviewed.astimezone(ZONE).isoformat())
        period["baseNavDate"] = identity.get("reference_nav_date") or period["baseNavDate"]
        period["originallyForecast"] = bool(row["horizon"] == "T1" and identity["ex_ante_eligible"])
        expected = public_view({"periods": [period]}, adopted, clock=adopted)["periods"][0]
        # 发布时允许在前面加上缺失净值、汇率等限定，审阅本身的限定不能删改或挪序。
        notes = expected.pop("limitations")
        if (any(k not in shown or shown[k] != value for k, value in expected.items())
                or not isinstance(shown["limitations"], list)
                or notes and shown["limitations"][-len(notes):] != notes):
            raise ValueError("DAILY_RELEASE_VIEW_CHANGED")


def _check_release(state, code, cutoff, frozen, cases):
    from app.services.prediction_review_v2 import validate_cross_horizons, validate_review_v2

    packet, data = frozen["packet"], frozen["data"]
    if (data["fund_code"] != code or (data.get("planning_window") or data["window"]) != state["window"]
            or datetime.fromisoformat(data["information_cutoff"]) != cutoff or len(cases) != 4
            or {i["case"]["horizon"] for i in cases} != HORIZONS):
        raise ValueError("DAILY_RELEASE_WINDOW_OR_PERIODS_CHANGED")
    packet_hash = digest(packet)
    validated = []
    for item in cases:
        identity, record, row = item["workflow_identity"], item["analysis"], item["case"]
        review = record["review"]
        if (item.get("carried_forward") or identity.get("owner_hash") != digest(state["owner_user_id"])
                or identity.get("snapshot_verified") is not True or record["fund_code"] != code
                or row["fund_code"] != code or row["horizon"] != record["horizon"]
                or row["decision"] not in {"UP", "DOWN"} or row["decision"] != record["decision"]
                or review["decision"] != row["decision"] or review["horizon"] != row["horizon"]
                or record["period"] != packet["periods"][row["horizon"]]
                or record["information_cutoff"] != data["information_cutoff"]
                or record["review_hash"] != digest(review) or record["packet_hash"] != packet_hash):
            raise ValueError("DAILY_RELEASE_REVIEW_CHANGED")
        validated.append(validate_review_v2(packet, data, review, at=datetime.fromisoformat(record["evaluated_at"])))
    validate_cross_horizons(validated)
    if "published_view" in frozen:
        _published_periods(frozen["published_view"], cases, cutoff)
    return check_forecast_inputs(data, validated[0], cutoff)


def _check_market_refresh(directory, state, code):
    path = directory / "simulation-market-refresh.json"
    if not path.is_file():
        raise ValueError("DAILY_MARKET_REFRESH_MISSING")
    refresh = read(path)
    items = refresh.get("items") or []
    if (refresh != state.get("scheduled_market_refresh") or refresh.get("scope") != [code]
            or len(items) != 1 or items[0].get("fund_code") != code
            or refresh.get("checked_at", "")[:10] != state["checked_at"][:10] or not items[0].get("status")):
        raise ValueError("DAILY_MARKET_REFRESH_MISMATCH")
    item = items[0]
    if ("CONFLICT" in (str(item["status"]) + str(item.get("message"))).upper()
            or "冲突" in str(item.get("message"))):
        raise ValueError("DAILY_MARKET_REFRESH_CONFLICT")
    # 同步器会复用近期结果，且并发同步可能尚未完成。成功状态本身不证明本轮查过分红。
    dividend_status = "PENDING"
    verified_at = item.get("dividends_verified_at")
    if verified_at and item.get("read_back_at"):
        start, verified, end = (datetime.fromisoformat(v) for v in
                                (refresh["checked_at"], verified_at, item["read_back_at"]))
        if all(when.tzinfo is not None for when in (start, verified, end)) and start <= end and verified <= end:
            if item["status"] == "SUCCEEDED" and start <= verified:
                dividend_status = "CURRENT"
            elif verified < start:
                dividend_status = "EARLIER"
    summary = {"status": item["status"], "latest_nav_date": item.get("latest_nav_date"),
               "dividend_check": dividend_status, "dividends_verified_at": verified_at}
    if state.get("research_runtime") or "maintenance" in refresh:
        from app.services.fund_f03_preparation import scope_of
        from app.services.fund_stage4_runtime import checked

        if "maintenance" not in refresh:
            raise ValueError("DAILY_MAINTENANCE_MISSING")
        summary["maintenance"] = checked(scope_of(state), refresh, directory=directory)
    return summary


@analysis_pass()
def verify_quality(directory, state, business, advice, *, release_reader=None):
    """每个环节分别给出退回原因，存储异常由外层立即停写。"""
    if release_reader is not None:
        from app.services.fund_008888_sandbox_identity import bound

        bound(directory, state)
    elif "sandbox_008888" in state:
        raise ValueError("DAILY_SANDBOX_RELEASE_READER_REQUIRED")
    code = quality_code(state)
    cutoff = scheduled_information_cutoff(state["window"], code)
    issues = []
    result = {"fund_code": code, "information_cutoff": cutoff.isoformat(), "issues": issues}

    def check(name, fn):
        try:
            result[name] = fn()
        except SQLAlchemyError:
            issues.append("DAILY_RELEASE_READ_FAILED")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, RuntimeError) as error:
            # Pydantic 或解析器的异常可能包含原始输入，回执仅保存内部原因码。
            msg = str(error)
            issues.append(msg if re.fullmatch(r"[A-Z][A-Z0-9_]+(:[a-zA-Z0-9_,:.]+)?", msg)
                          else f"DAILY_{name.upper()}_INVALID")

    def release():
        release_id = _release_id(business["periods"], code)
        if code in {"002112", "008888"} and not any(
            row.get("fund_code") == code and str(row.get("company_release_id")) == release_id
            and row.get("company_source_cutoff") and datetime.fromisoformat(row["company_source_cutoff"]) == cutoff
            and row.get("announcement_evidence_current") and row.get("advice_body_current") for row in advice
        ):
            raise ValueError("DAILY_ADVICE_RELEASE_MISMATCH")
        reader = _read_release if release_reader is None else release_reader
        frozen, cases, adopted_at = reader(code, release_id)
        if code == "017437" and not any(
            row.get("fund_code") == code and row.get("constraints_current") and row.get("forecast_adopted_at")
            and datetime.fromisoformat(row["forecast_adopted_at"]) == adopted_at
            and set(row.get("forecast_cutoffs", {})) == HORIZONS
            and all(datetime.fromisoformat(stamp) == cutoff for stamp in row["forecast_cutoffs"].values())
            for row in advice
        ):
            raise ValueError("DAILY_ADVICE_RELEASE_MISMATCH")
        if code == "017437":
            check_disclosed_portfolio(directory, frozen["data"], cutoff)
        market = _check_release(state, code, cutoff, frozen, cases)
        analysis = readback_analysis(frozen["data"], cases, result.get("ledger", {}))
        if "f03_preparation" in state or "f03_research" in frozen["data"]:
            from app.services.fund_daily_prediction import supplement_run_id
            from app.services.fund_f03_impact import readback, require, verify_execution, verify_rating
            from app.services.fund_f03_preparation import scope_of

            scope_hash = digest(scope_of(state).keys())
            require(frozen["data"]["f03_research"]["binding"] == scope_hash, "RELEASE_ACCOUNT")
            assessment = readback(frozen["data"], cases, job_id=supplement_run_id(state))
            analysis["f03"] = assessment
            verify_rating(result["rating"], assessment)
            execution = business["advice"]["f03_execution"]
            if code == "008888" and "published_view" in frozen:
                # 预测和建议分开报告。只有同批四个方向、发布正文、账户身份均已逐项核对才能展示。
                # 账户执行条件仍由下方独立核验；该摘要绝不充当 release 或结束凭据。
                bound = release_binding(state, business, release_id, frozen["published_view"], adopted_at, analysis)
                item, = business["advice"]["items"]
                result["forecast_readback"] = dict(
                    release_id=release_id, periods=sorted(HORIZONS), batch_hash=bound["batch_hash"],
                    period_hash=bound["period_hash"], view_hash=bound["view_hash"],
                    advice_body=any(
                        row.get("fund_code") == code and row.get("company_release_id") == release_id
                        and row.get("report_id") == item["report_id"] and row.get("read_back") is True
                        and row.get("advice_body_current") is True and row.get("inputs_current") is True
                        and row.get("announcement_evidence_current") is True for row in advice),
                    position_pending=execution.get("status") == "PENDING"
                    and "POSITION_REVIEW" in (execution.get("missing") or []))
            verify_execution(execution, scope_hash, code, cutoff, assessment)
            if execution["status"] == "ESTIMATED":
                from app.services.fund_008888_research_estimate import NOTE, verify_current
                from app.services.fund_daily_advice import reference_advice_delivered

                item, = business["advice"]["items"]
                require(item.get("fund_code") == code and reference_advice_delivered(item)
                        and item["missing"].count(NOTE) == 1, "ESTIMATE_ADVICE")
                verify_current(directory, state, execution)
        value = {"release_id": release_id, "periods": sorted(HORIZONS), "market": market, "analysis": analysis}
        if "published_view" in frozen:
            value["binding"] = release_binding(
                state, business, release_id, frozen["published_view"], adopted_at, analysis)
        return value

    check("refresh", lambda: _check_market_refresh(directory, state, code))
    check("rating", lambda: rating_breakdown(code, business["ratings"]["readback"][0], day=cutoff.date()))
    symbols = [symbol for row in advice if row.get("fund_code") == code for symbol in row.get("company_symbols", [])]
    check("ledger", lambda: check_ledger(directory, state, code, cutoff, business, company_symbols=symbols))
    check("release", release)
    return {**result, "passed": not issues}


def _f03_passed(state, result):
    assessment = result["release"]["analysis"].get("f03")
    if "f03_preparation" not in state and assessment is None:
        return True
    if not isinstance(assessment, dict) or not assessment.get("execution_hash"):
        return False
    from app.services.fund_f03_impact import verify_rating

    check = dict(assessment)
    try:
        verify_rating(result["rating"], check)
    except (KeyError, TypeError, ValueError):
        return False
    return assessment.get("rating_hash") == check["rating_hash"]


def _maintenance_passed(state, result):
    """收尾时比对本轮已读回的维护摘要。待核项目仍由各自的评分和预测规则判断。"""
    market = state.get("scheduled_market_refresh") or {}
    if not state.get("research_runtime") and "maintenance" not in market:
        return True
    from app.services.fund_f03_preparation import scope_of
    from app.services.fund_stage4_runtime import checked

    try:
        return result["refresh"]["maintenance"] == checked(scope_of(state), market)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return False


def _binding_passed(state, release):
    if "binding" not in release:
        return "f03_preparation" not in state
    from app.services.fund_daily_commander import identity

    try:
        binding = release["binding"]
        return (binding["batch_hash"] == digest(identity(state)) and binding["release_id"] == release["release_id"]
                and binding["analysis_hash"] == digest(release["analysis"])
                and datetime.fromisoformat(binding["adopted_at"]).tzinfo is not None
                and all(re.fullmatch("[a-f0-9]{64}", binding[name])
                        for name in ("view_hash", "rating_hash", "report_hash", "period_hash")))
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def quality_passed(state, result):
    code = quality_code(state)
    if not code:
        return True
    receipt = state.get("chip_rating_receipt")
    if receipt:
        local = ((result.get("ledger") or {}).get("local_rating") or {}) if isinstance(result, dict) else {}
        if (code != "008888" or not local.get("version") or local["version"] != receipt.get("digest")
                or local.get("verified") != receipt.get("verified") or local.get("published") is not False
                or (local.get("remaining") and (result.get("rating") or {}).get("kind") == "完整分")):
            return False
    return bool(isinstance(result, dict) and result.get("passed") is True and result.get("issues") == []
                and result.get("fund_code") == code and result.get("information_cutoff") ==
                scheduled_information_cutoff(state["window"], code).isoformat()
                and all(result.get(key) for key in ("rating", "refresh", "ledger", "release"))
                and result["release"].get("periods") == sorted(HORIZONS)
                and result["release"].get("release_id")
                and receipt_valid(code, result["release"])
                and _binding_passed(state, result["release"])
                and _maintenance_passed(state, result)
                and _f03_passed(state, result)
                and result["release"]["analysis"].get("cutoff") == result["information_cutoff"]
                and (code != "017437" or result["release"].get("market") and result["ledger"].get("cross_market")))
