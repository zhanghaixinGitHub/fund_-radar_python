"""F04 按本人单只原批次核对 Python、Java 和重开后的界面。只读，不调用生成接口。"""

import json
import re
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_advice import VERSION, _complete_advice_body, read_saved_advice
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_daily_commander import identity
from app.services.fund_daily_quality import CODES, CROSS_MARKET_FIELDS, quality_code, rating_breakdown
from app.services.fund_daily_quality_readback import _release_id, quality_passed, release_binding, verify_quality
from app.services.fund_daily_scope import SINGLE_HOLDING
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.prediction_daily_guidance import scheduled_information_cutoff

ROOT = PROJECT / ".local-runs"
LABELS = dict(zip(PERIODS, ("一日", "五日", "二十日", "半年"), strict=True))
SUPPORTED = {"HOLD": "继续持有", "REDUCE": "建议减仓", "AVOID": "不建议买入"}


def _require(condition, key):
    if not condition:
        raise ValueError("F04_RELEASE_" + key)


def _at(value):
    at = datetime.fromisoformat(value)
    _require(at.tzinfo is not None, "TIMEZONE")
    return at.astimezone(ZONE)


def _value(text):
    _require(isinstance(text, str) and text.strip(), "TEXT")
    return re.sub(r"\s+", "", text)


def _once(text, parts, *, ordered=False):
    """匹配可见文字，允许浏览器折行，不能靠另一列或另一个周期的文字补足。"""
    parts = list(map(_value, parts))
    _require(len(set(parts)) == len(parts), "MISSING_OR_REPEATED")
    cursor = 0
    for part in parts:
        # 摘要里可以提及同一个理由，但不可用摘要中出现的文字冒充其后的独立依据。
        _require(text.count(part) == sum(value.count(part) for value in parts), "MISSING_OR_REPEATED")
        if ordered:
            index = text.find(part, cursor)
            _require(index >= cursor, "ORDER")
            cursor = index + len(part)


def _company_rows(brief, rows, panel, cutoff):
    companies = brief["companies"]
    _require(len(rows) == len(companies) == 10, "COMPANIES")
    _require(len({_value(c["stockCode"]) for c in companies}) == 10, "COMPANY_ID")
    _require(date.fromisoformat(brief["holdingAsOf"]) <= cutoff.date(), "HOLDING_DATE")
    last = Decimal("100")
    blocks = []
    for company, visible in zip(companies, rows, strict=True):
        weight = Decimal(str(company["weightPct"]))
        _require(weight.is_finite() and 0 < weight <= last, "WEIGHT")
        last = weight
        fields = [company["name"], f"{company['weightPct']}%"]
        if company.get("publishedAt"):
            at = _at(company["publishedAt"])
            _require(at <= cutoff, "LATE_NOTICE")
            fields.append(f"{at.month}月{at.day}日{at:%H:%M}")
        fields.extend((company["impact"], company["reason"]))
        expected = "".join(map(_value, fields))
        _require(_value(visible) == expected, "COMPANY_ROW")
        blocks.append(expected)
    _once(panel, blocks, ordered=True)
    _require(panel.index(blocks[0]) > panel.index("约占基金净资产"), "COMPANY_ORDER")


def _domestic(report, page, cutoff):
    code = report["fundCode"]
    brief = report["adviceBrief"]
    panel = _value(page["panel"])
    changed = report["decision"] in {"REDUCE", "AVOID"}
    reason = {"HOLD": "为什么先持有", "REDUCE": "为什么考虑减仓", "AVOID": "为什么暂缓操作"}[report["decision"]]
    title = "近期公告与前十大公司影响" if code == "002112" else "前十家公司对基金的影响"
    overlap = report["diagnosisSnapshot"]["disclosedOverlap"]
    overlap_text = "当时的持仓重叠仍待核实。"
    if overlap["checked"]:
        amount = overlap["additionalAmount"]
        overlap_text = (f"你持有的其他基金约有{amount}元也投向同一批股票" if Decimal(amount) else
                        "按当时可比的已披露持仓，未查到其他基金持有同一批股票。")
    parts = [brief["action"], reason, *brief["reasons"]]
    if code == "008888":
        parts.append(overlap_text)
    parts.extend(("什么情况下重新评估" if changed else "什么时候考虑减仓", brief["reconsider"],
                  f"依据截至{cutoff.year}/{cutoff.month}/{cutoff.day}{cutoff:%H:%M:%S}"))
    if brief.get("estimatedEndDate"):
        parts.append(f"二十日预计到期{brief['estimatedEndDate']}，正式估值日待确认")
    if code == "002112":
        # 待核说明本身也含“持仓重叠”。用完整区块核对，不能把正常说明误判为第二个标题。
        if not overlap["checked"]:
            parts.append("持仓重叠" + overlap_text)
        else:
            parts.extend(("持仓重叠", overlap_text))
    parts.extend((title, brief["holdingAsOf"], "合并基金直接持股与底层ETF间接持股" if code == "008888"
                  else "披露的前十大股票", f"约占基金净资产{brief['coveragePct']}%"))
    _once(panel, parts, ordered=True)
    _require(not page.get("limits") and not page.get("periods") and not any(
        label in panel for label in ("操作限制", "操作前需要留意", "操作前留意", "公告时间线", "公告入口")),
        "UNEXPECTED_BLOCK")
    if code == "002112":
        _require(panel.count("近期公告") == 1, "DUPLICATE_NOTICE")
    else:
        _require("近期公告与前十大公司影响" not in panel, "DUPLICATE_NOTICE")
    _company_rows(brief, page["companies"], panel, cutoff)


def _us(report, page, cutoff):
    panel = _value(page["panel"])
    brief = report.get("adviceBrief")
    _require(len(page["periods"]) == 4 and not page.get("companies"), "PERIODS")
    if brief:
        _once(panel, [brief["action"], *brief["reasons"], brief["reconsider"], "操作限制与复查条件"], ordered=True)
        limits = _value(page["limits"])
    else:
        _once(panel, [SUPPORTED[report["decision"]], report["summary"]], ordered=True)
        limits = panel
    missing = ["本次缺少什么", *report["missingOptionalFactors"]] if report["missingOptionalFactors"] else []
    _require(bool(missing) == ("本次缺少什么" in limits), "MISSING_SECTION")
    _once(limits, [*missing, "操作前需要留意", *report["executionConstraints"], "什么变化后需要再看",
                   *report["reassessmentConditions"]], ordered=True)
    if not brief:
        _require(panel.index(_value(report["summary"])) <
                 panel.index("本次缺少什么" if missing else "操作前需要留意"), "ORDER")
    _require(tuple(r["horizonId"] for r in report["periodAssessments"]) == PERIODS, "PERIOD_ORDER")
    for visible, row in zip(page["periods"], report["periodAssessments"], strict=True):
        stamp = f"资料截至{cutoff.year}/{cutoff.month}/{cutoff.day}{cutoff:%H:%M:%S}"
        estimated = row.get("estimatedEndDate")
        end = f"预计{estimated}（待确认）" if estimated else row["endDate"]
        _require(row["decision"] in {"UP", "DOWN"} and _at(row["sourceCutoff"]) == cutoff, "PERIOD")
        direction = "偏上" if row["decision"] == "UP" else "偏下"
        heading = LABELS[row["horizonId"]] + "·" + ("参考" if estimated else "") + direction
        parts = [heading, row["startDate"] + "→" + end, row["summary"], row["primaryReason"],
                 "反对因素与取舍：" + row["counterReason"], *row["limitations"], stamp]
        _require(_value(visible) == "".join(map(_value, parts)), "PERIOD_TEXT")


def check_pages(report, pages, *, cutoff, checked_at):
    """页面观察只在内存中比较，输出仅保留两次观察的摘要。不接收账号凭据。"""
    _require(len(pages) == 2, "REOPEN_REQUIRED")
    previous = None
    hashes = []
    for page in pages:
        at = _at(page["captured_at"])
        _require(_at(report["generatedAt"]) <= at <= checked_at and at < _at(report["validUntil"])
                 and (previous is None or at > previous), "PAGE_TIME")
        previous = at
        url = urlsplit(page["url"])
        args = parse_qs(url.query, keep_blank_values=True)
        code = report["fundCode"]
        # Vue 会将原建议链接重定向到持仓详情。两种入口都只认本基金的当前建议页。
        entry = (url.path == "/portfolio/advice" and args.get("fund") == [code]
                 and args.get("section", ["latest"]) == ["latest"] and set(args) <= {"section", "fund"})
        detail = url.path == "/portfolio/" + code and args == {"tab": ["advice"]}
        _require(url.scheme == "http" and url.netloc in {"127.0.0.1:5173", "localhost:5173"}
                 and not url.fragment and (entry or detail), "PAGE_SCOPE")
        _require("已有建议需重新评估" not in _value(page["panel"])
                 and page.get("report_id", report.get("reportId")) == report.get("reportId"), "STALE_PAGE")
        (_us if report["fundCode"] == "017437" else _domestic)(report, page, cutoff)
        hashes.append(digest([_value(page["panel"]), page.get("companies"), page.get("periods"), page.get("limits")]))
    _require(hashes[0] == hashes[1], "PAGE_CHANGED")
    return dict(views=2, visible_hash=hashes[0], reopened_at=previous.isoformat())


def _context(directory):
    directory = Path(directory).resolve()
    _require(directory.parent == ROOT.resolve() and directory.name.startswith("daily-prediction-"), "DIRECTORY")
    run = directory / "run.json"
    _require(run.resolve() == run, "DIRECTORY")
    state = read(run)
    owner = json.loads((ROOT / "automation-owner/account.json").read_bytes())["owner_user_id"]
    selection = state["scope_selection"]
    code = selection["fund_code"]
    _require(code in CODES and selection["policy"] == SINGLE_HOLDING and owner and state["owner_user_id"] == owner
             and state["scope"] in ([], [code]) and digest(state["scope"]) == state["scope_hash"]
             and [r["fund_code"] for r in selection["ranked"]] == state["scope"], "OWNER_SCOPE")
    cutoff = scheduled_information_cutoff(state["window"], code)
    _require(cutoff.date() == _at(state["checked_at"]).date() and identity(state)["job_id"], "BATCH")
    return directory, state, code, cutoff


def _business(directory, state, code):
    path = directory / "fund-business" / code / "business-status.json"
    _require(path.resolve() == path, "DIRECTORY")
    business = read(path)
    _require(business["identity"] == identity(state) and business["fund_code"] == code
             and not business.get("inputs_changed") and business["ratings"]["scope"] == [code], "RECEIPT")
    item, = business["advice"]["items"]
    rating, = business["ratings"]["readback"]
    _require(item["fund_code"] == rating["fundCode"] == code and item["read_back"]
             and item["report_id"] and code in business["ratings"]["checklist_month_covered"], "BUSINESS_SCOPE")
    return business, item, rating


def _historical(state, business, item, rating, cutoff):
    code = business["fund_code"]
    result = dict(fund_code=code, batch_hash=digest(identity(state)), cutoff=cutoff.isoformat(),
                  rating_status=rating["status"], role="HISTORICAL" if not quality_code(state) else "SCHEDULED",
                  period_states={p["horizon"]: p["status"] for p in business["periods"]},
                  report_hash=digest(item["report_id"]), evidence_eligible=False)
    try:
        result["release_hash"] = digest(_release_id(business["periods"], code))
    except ValueError:
        result["release_hash"] = None
    try:
        result["rating"] = rating_breakdown(code, rating, day=cutoff.date())
    except ValueError:
        result["rating"] = None
    return result


def replay_history(directory):
    """仅还原原轮身份和交付状态，不访问实时账户或要求历史轮次遵循新的截点。"""
    directory, state, code, cutoff = _context(directory)
    if not state["scope"]:
        return dict(fund_code=code, status="SKIPPED", evidence_eligible=False)
    return _historical(state, *_business(directory, state, code), cutoff)



def _compare(state, business, report, forecast, quality, *, checked_at):
    """复用正式核验的原件与四期结果，再独立比较 Java 当前适用性、版本和页面字段。"""
    code = business["fund_code"]
    cutoff = scheduled_information_cutoff(state["window"], code)
    release_id = _release_id(business["periods"], code)
    _require(state["scope"] == [code] and state["scope_hash"] == digest([code])
             and business["identity"] == identity(state) and not business.get("inputs_changed")
             and business["ratings"]["scope"] == [code] and code in business["ratings"]["checklist_month_covered"],
             "BUSINESS_IDENTITY")
    _require(quality_code(state) == code and quality_passed(state, quality)
             and quality["release"]["release_id"] == release_id, "QUALITY")
    item, = business["advice"]["items"]
    rating, = business["ratings"]["readback"]
    _require(report["fundCode"] == item["fund_code"] == code and item["read_back"] is True
             and item.get("inputs_current", True) is True and report["reportId"] == item["report_id"]
             and _value(report["reportId"])
             and ("generated_at" not in item or _at(item["generated_at"]) == _at(report["generatedAt"]))
             and ("daily_reference_advice" not in item
                  or item["daily_reference_advice"] is (report.get("dailyReferenceAdvice") is True))
             and report.get("generationStatus", "SUCCEEDED") == "SUCCEEDED"
             and report["strategyVersion"] == VERSION and report["applicability"] == "CURRENT"
             and report["decision"] in SUPPORTED and report["decision"] == item["decision"]
             and report["adviceState"] == item["advice_state"] and report["adviceState"] in {"READY", "QUALIFIED"}
             and report["executionConstraints"] == item["execution_constraints"]
             and report["missingOptionalFactors"] == item["missing"]
             and report["reassessmentConditions"] == item["reassessment_conditions"]
             and report["reassessmentConditions"] and all(
                 isinstance(report[key], list) and all(map(_value, report[key])) for key in
                 ("executionConstraints", "missingOptionalFactors", "reassessmentConditions")), "ADVICE")
    position = report["personalSnapshot"]["position"]
    shares = Decimal(str(position["shares"]))
    _require(position["fundCode"] == code and shares.is_finite() and shares > 0
             and report["positionSnapshot"] == position, "POSITION")
    _require(rating["fundCode"] == code and rating["ratingRef"] and digest(report["ratingSnapshot"]) == digest(rating)
             and rating.get("ownerHash", digest(state["owner_user_id"])) == digest(state["owner_user_id"])
             and ("validUntil" not in rating or _at(rating["validUntil"]) > checked_at)
             and quality["rating"] == rating_breakdown(code, rating, day=cutoff.date()), "RATING")
    snapshot = report["predictionSnapshot"]
    review = forecast["review"]
    window = state["window"]
    for part in (report, position, report["personalSnapshot"], forecast, review, snapshot):
        _require(part.get("ownerHash", digest(state["owner_user_id"])) == digest(state["owner_user_id"])
                 and part.get("releaseId", release_id) == release_id, "CROSS_BINDING")
    if "binding" in quality["release"]:
        binding = release_binding(state, business, release_id, review, _at(review["adoptedAt"]),
                                  quality["release"]["analysis"])
        original = quality["release"]["binding"]
        _require(_at(original["adopted_at"]) == _at(binding["adopted_at"])
                 and original == dict(binding, adopted_at=original["adopted_at"]), "RELEASE_BINDING")
    _require(forecast["fundCode"] == review["fundCode"] == code
             and forecast["window"]["targetNavDate"] == window["target_nav_date"]
             and forecast["window"]["baseNavDate"] == window["base_nav_date"]
             and ("calendar_version" not in window
                  or forecast["window"].get("calendarVersion") == window["calendar_version"])
             and ("next_window_open_at" not in window
                  or forecast["window"].get("nextWindowOpenAt") == window["next_window_open_at"])
             and cutoff <= _at(review["adoptedAt"]) <= _at(report["generatedAt"]) <= checked_at
             and checked_at < min(_at(report["validUntil"]), _at(window["deadline_at"])), "WINDOW")
    # Java 保存的 review 加了展示窗口及境内公告，比较完整投影，不能只比较一个方向。
    expected = dict(review, currentForecastWindow=forecast["window"])
    if code != "017437":
        evidence = forecast["adviceEvidence"]
        _require(evidence["releaseId"] == release_id and evidence["fundCode"] == code
                 and _at(evidence["sourceCutoff"]) == cutoff
                 and _complete_advice_body(report, evidence), "ANNOUNCEMENT")
        brief = report["adviceBrief"]
        _require(brief.get("fundCode", code) == code and brief.get("releaseId", release_id) == release_id
                 and date.fromisoformat(brief["holdingAsOf"]) <= cutoff.date()
                 and all(not row.get("publishedAt") or _at(row["publishedAt"]) <= cutoff
                         for row in (*brief["companies"], *(brief.get("recentEvents") or []))), "ANNOUNCEMENT_TIME")
        expected["adviceEvidence"] = evidence
    if code == "017437" or "f03_preparation" in state:
        from app.services.fund_f03_impact import verify_execution
        from app.services.fund_f03_preparation import scope_of

        execution = business["advice"].get("f03_execution")
        _require(execution and _at(execution["checked_at"]) <= checked_at, "PERIOD_EXECUTION")
        assessment = deepcopy(quality["release"]["analysis"].get("f03"))
        _require(assessment and assessment.get("execution_hash") == execution["receipt_hash"], "EXECUTION_HASH")
        verify_execution(execution, digest(scope_of(state).keys()), code, cutoff, assessment)
    if code == "017437":
        # 通用台账只有六项总状态，正式三端核验还须核四个周期各自的六项同账户凭据。
        cross = quality["ledger"]["cross_market"]
        _require(set(cross) == set(CROSS_MARKET_FIELDS) and set(cross.values()) <= {"VERIFIED", "PENDING"}
                 and report["executionConstraints"], "CROSS_MARKET")
        if "PENDING" in cross.values():
            _require(report["adviceState"] == "QUALIFIED" and report["missingOptionalFactors"], "RESTRICTION")
    rows = report["periodAssessments"]
    _require(digest(expected) == digest(snapshot) and digest(rows) == digest(review["periods"])
             and tuple(row["horizonId"] for row in rows) == PERIODS, "SNAPSHOT")
    for row in rows:
        kind = row["kind"]
        _require(_at(row["sourceCutoff"]) == cutoff and row["decision"] in {"UP", "DOWN"}
                 and row.get("fundCode", code) == code and row.get("releaseId", release_id) == release_id
                 and row.get("baseNavDate", window["base_nav_date"]) == window["base_nav_date"]
                 and ("analysisAt" not in row or cutoff <= _at(row["analysisAt"]) <= _at(review["adoptedAt"]))
                 and row["decision"] == quality["release"]["analysis"]["periods"][row["horizonId"]]["decision"]
                 and _value(row["primaryReason"]) and _value(row["counterReason"]) and _value(row["summary"])
                 and isinstance(row["conditions"], list) and row["conditions"] and all(map(_value, row["conditions"]))
                 and isinstance(row["limitations"], list) and all(map(_value, row["limitations"]))
                 and row["startDate"] == window["target_nav_date"], "PERIOD")
        if kind == "ESTIMATED_OUTLOOK":
            _require(not row.get("endDate") and row["estimatedEndDateBasis"]
                     and row["excludedFromAccuracy"] is True and row["estimatedEndDate"], "ESTIMATE")
        else:
            _require(kind == "DATED_ANALYSIS" and row["endDate"] and not row.get("estimatedEndDate"), "DATED")
        _require(date.fromisoformat(row.get("estimatedEndDate") or row["endDate"])
                 >= date.fromisoformat(row["startDate"]), "DATE")
    return dict(release_hash=digest(release_id), rating_hash=digest(rating), report_hash=digest(report["reportId"]),
                periods_hash=digest(rows), dated=sum(row["kind"] == "DATED_ANALYSIS" for row in rows),
                estimated=sum(row["kind"] == "ESTIMATED_OUTLOOK" for row in rows))


def _load_current(backend, owner, code):
    report = backend.get(backend.settings.core_service_base_url
                         + f"/internal/v1/holding-advice/users/{owner}/funds/{code}/current")
    rating = backend.get(f"http://127.0.0.1:8000/internal/v1/funds/{code}/rating")
    url = f"http://127.0.0.1:8000/internal/v1/multi-predictions/funds/{code}/review-v2/current-window"
    forecast = backend.get(url if code == "017437" else url + "?include_advice=true")
    return report or {}, rating, forecast


def _inspect(directory, state, code, cutoff, pages, backend, held_codes):
    owner = state["owner_user_id"]
    if not state["scope"] or code not in held_codes:
        return dict(fund_code=code, status="SKIPPED", evidence_eligible=False, passed=False)
    business, item, rating = _business(directory, state, code)
    row = _historical(state, business, item, rating, cutoff)
    report, current_rating, forecast = _load_current(backend, owner, code)
    matching = report.get("reportId") == item["report_id"] and report.get("fundCode") == code
    applicable = report.get("applicability")
    row.update(status="PENDING", passed=False, captured_at=now().isoformat(),
               java_report_matches=matching, java_applicability=applicable if applicable in
               {"CURRENT", "EXPIRED", "CHANGED", "LEGACY", "UNVERIFIED"} else "UNAVAILABLE",
               rating_matches=current_rating == rating, java_rating_matches=matching
               and report.get("ratingSnapshot") == rating, current_forecast=bool(forecast.get("review")),
               vue="NOT_OBSERVED" if not pages else "UNVERIFIED")
    reasons = []
    for key, ok in [("LEGACY_WINDOW", quality_code(state) == code), ("NO_RELEASE", row["release_hash"]),
                    ("RATING_NOT_USABLE", row["rating"]), ("REPORT_CHANGED", matching),
                    ("NOT_CURRENT", applicable == "CURRENT"), ("RATING_CHANGED", row["rating_matches"]
                     and row["java_rating_matches"]), ("NO_CURRENT_FORECAST", row["current_forecast"])]:
        if not ok:
            reasons.append(key)
    row["issues"] = reasons
    if reasons:
        return row
    advice = read_saved_advice(owner, business["advice"], backend=backend, announcement_date=str(cutoff.date()))
    _require(len(advice) == 1 and advice[0]["read_back"] and advice[0]["inputs_current"], "SAVED_ADVICE")
    quality = verify_quality(directory, state, business, advice)
    checked = now()
    row["backend"] = _compare(state, business, report, forecast, quality, checked_at=checked)
    if not pages:
        reasons.append("REOPEN_REQUIRED")
        return row
    row["observation"] = check_pages(report, pages, cutoff=cutoff, checked_at=checked)
    _require((report, current_rating, forecast) == _load_current(backend, owner, code)
             and _business(directory, state, code)[0] == business
             and read(directory / "run.json") == state, "INPUT_CHANGED")
    row.update(vue="REOPEN_VERIFIED", status="MATCHED", passed=True)
    return row


def inspect_live(directory, pages=()):
    """固定到项目内原运行目录和唯一绑定账户。遇归档、接口或页面问题不生成新结果。"""
    from app.commands.fund_prediction_followthrough import owner_scope
    from app.services.fund_daily_runtime import LocalDailyBackend

    directory, state, code, cutoff = _context(directory)
    if not state["scope"]:
        return dict(fund_code=code, status="SKIPPED", passed=False, evidence_eligible=False)
    backend = LocalDailyBackend(directory)
    try:
        held = owner_scope(backend.settings, state["owner_user_id"])
        return _inspect(directory, state, code, cutoff, pages, backend, held)
    except (httpx.HTTPError, SQLAlchemyError):
        return dict(fund_code=code, status="READ_FAILED", passed=False, evidence_eligible=False)
    finally:
        backend.close()


def self_check():
    """只在隔离数据上演练错账户范围、错周期和少一次页面观察均被阻止。"""
    invalid = []
    for rows in ([], [{"horizon": "T1"}] * 4):
        try:
            _release_id(rows, "002112")
        except ValueError:
            invalid.append("PERIODS")
    try:
        check_pages({}, [], cutoff=None, checked_at=None)
    except ValueError:
        invalid.append("REOPEN")
    skipped = _inspect(None, {"scope": ["008888"], "owner_user_id": "fixture"}, "008888", None, (), None, [])
    _require(len(invalid) == 3 and skipped["status"] == "SKIPPED", "SELF_CHECK")
    return dict(fixture_only=True, production_accepted=0, rejected=len(invalid), skipped=1, evidence_eligible=False)
