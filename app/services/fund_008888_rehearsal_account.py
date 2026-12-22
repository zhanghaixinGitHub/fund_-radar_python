"""008888 白天核查。只读本人当前账本和原批已签收的渠道原件，不生成执行回执。"""

from datetime import datetime
from decimal import Decimal
from pathlib import Path

from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_account import CODE, CONDITIONS, trade_review_active
from app.services.fund_daily_scope import single_run_name
from app.services.fund_exposure_common import read
from app.services.fund_f03_impact import require
from app.services.fund_f03_preparation import Preparation, scope_of
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_runtime import LOCAL

_NEEDS = {
    "channel": "确认本人实际办理渠道。不能从公开销售网页或基金直销条款推定。",
    "subscription": "核对本渠道 C 类申购、暂停申购及恢复安排。",
    "redemption": "核对本渠道 C 类赎回状态及适用限制。",
    "limits": "核对单笔、单日限额、最低金额和保留份额。",
    "settlement": "核对确认、划款和渠道到账安排。划款时限不能视为承诺到账日。",
    "fees": "核对本渠道申购优惠、持有批次及对应赎回费率。",
}
_OTHER = {
    "NO_POSITIVE_POSITION": "当前没有本份额的正持仓。",
    "POSITION_REVIEW": "持仓快照或净值日期需复核。",
    "FEE_SCHEDULE_REVIEW": "本地登记费率需复核。",
    "FUNDING_REVIEW": "资金安排版本或确认状态需复核。",
    "AVAILABILITY_REVIEW": "可用份额与未确认赎回需复核。",
    "advice_ledger": "本轮凭据与当前账户版本不符，需按当前账本重新核实。",
    "disclosed_overlap": "披露持仓不足以核对重叠。",
}


def _gaps(missing):
    result = {}
    for item in missing:
        if item == "advice_conditions":
            result.update({"advice_conditions." + k: v for k, v in _NEEDS.items()})
        elif item.startswith("advice_conditions."):
            result[item] = _NEEDS[item.split(".", 1)[1]]
        else:
            result[item] = _OTHER.get(item, "按原账户核验规则复查。")
    return result


def reference_terms(stage, cutoff):
    """用户允许按公开条款估算。只读同批招募书和账本的交叉核对，不产生渠道执行回执。"""
    ledger = read(stage / "supplement-funds" / f"{CODE}.json")
    require(ledger["fund_code"] == CODE and ledger["day"] == cutoff[:10], "REHEARSAL_TERMS_SCOPE")
    rows = {r["field"]: r for r in ledger["items"] if r["field"] in {"discovery_basics", "advice_conditions"}}
    if len(rows) != 2:
        return None
    base, conditions = rows["discovery_basics"], rows["advice_conditions"]
    observed = conditions.get("observations") or {}
    terms = observed.get("prospectus")
    if not terms or observed.get("fee_terms_match") is not True:
        return None
    require(all(r["fund_code"] == CODE and r.get("auto_receipt") for r in (base, conditions))
            and base["information_cutoff"] == cutoff and observed["advice_only"] is True
            and observed.get("terms_version") == digest(base)
            and terms == base["observations"]["terms"] and terms["article_id"]
            and terms["published_date"] < cutoff[:10] and observed["registered_bands_match"] is True
            and observed["execution_approved"] is False and terms["other_channels_set_limits"] is True
            and terms["transfer_is_arrival"] is False and terms["transfer_by_t_plus"] == 7
            and tuple(Decimal(terms[k]) for k in ("subscription_pct", "redemption_lt7_pct", "redemption_ge7_pct"))
            == (0, Decimal("1.50"), 0), "REHEARSAL_TERMS_VERSION")
    return dict(platform="支付宝", share_class="C", fund_code=CODE, advice_only=True, execution_approved=False,
                source=terms["article_id"], published_date=terms["published_date"], version=digest(base),
                fees="按基金公开规则估算，申购费为零，赎回按每笔持有期分档，不足7天为1.5%，满7天为零。",
                settlement="正常情况下，赎回生效后管理人在T+7日内划款。不能据此推断支付宝到账日。",
                limits="实际开放状态、限额和每笔费用以办理时为准。直销下限不套用到支付宝。")


def inspect_account(directory, state, channel=None):
    """执行正式账户核验的只读部分。账本版本只供复查，不能授权交易或代替发布。"""
    require(channel in (None, "支付宝"), "REHEARSAL_ACCOUNT_PLATFORM")
    directory = Path(directory).absolute()
    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    require(scope.fund_code == CODE and trade_review_active(CODE, cutoff)
            and directory == LOCAL / single_run_name(cutoff, CODE), "REHEARSAL_ACCOUNT_SCOPE")
    path = directory / "run.json"
    check_object_path(LOCAL, directory, path, directory / "supplement-catalog.json",
                      directory / "supplement-funds", directory / "supplement-funds" / f"{CODE}.json")
    original = read(path)
    require(digest(original) == digest(state), "REHEARSAL_ACCOUNT_STATE")
    readers = AccountReaders(directory)
    observed = {}

    def inspect(bound):
        # 正式读取器核本人身份、持仓批次、订单和原件。本次检查不写工单，不借用样例交易凭据。
        current = readers.account_reader(bound)
        observed.update(checked_at=current["advice_as_of"], account_version=current["business_version"])
        actual = (current.get("trade_conditions") or {}).get("channel")
        observed["channel_matches"] = actual == channel if channel and actual else None
        return current

    service = Preparation(account_reader=inspect)
    trial = dict(original)
    service.bind(trial)
    execution = service.execution(trial)
    verified = execution["status"] == "VERIFIED"
    missing = list(execution.get("missing", []))
    if verified and channel and not observed["channel_matches"]:
        # 仅能按原件明确标注的同一渠道认定。一份其他销售机构的完整凭据也不能移用。
        verified = False
        missing.append("advice_conditions")
    require(verified or missing, "REHEARSAL_ACCOUNT_INCOMPLETE")
    gaps = _gaps(missing)
    if channel and "advice_conditions.channel" in gaps:
        gaps.pop("advice_conditions.channel")
        gaps["advice_conditions.platform_proof"] = "本人已确认在支付宝办理。待核交易资料中的销售机构及适用渠道。"
    evidence = dict(positive="NO_POSITIVE_POSITION" not in missing, channel_verified=verified,
                    platform=channel, platform_source="USER_CONFIRMED" if channel else None,
                    sales_institution=None, platform_note="平台信息只用于筛选凭据，不据此推定销售机构或交易条款。",
                    checks=list(CONDITIONS) if verified else [],
                    note="已按当前账本读回原批同渠道凭据和披露重叠。" if verified else
                    "当前账本与原批渠道凭据分开核对。登记费率、招募书和历史销售页不能代替实际渠道核验。")
    return dict(verified=verified, status="VERIFIED" if verified else "PENDING", missing=missing, gaps=gaps,
                evidence=evidence, **observed, read_only=True, formal=False, published=False)
