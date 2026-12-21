"""002112 披露股债仓位与四周期压力测试。只重放冻结原文和署明依据的假设。"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext

from app.services.direction_1d_protocol import ZONE
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_evidence import validate_reading_evidence
from app.services.fund_quality_v2_disclosures import report_period
from app.services.fund_rating_active_execution import MONEY, _assets, _section

CODE = "002112"
HORIZONS = ("T1", "T5_V1", "T20_V1", "M6_V1")
ZERO = Decimal(0)
STEP = Decimal("0.05")


def _display(value):
    rounded = value.quantize(Decimal("0.000001"))
    return format(rounded if rounded else abs(rounded), "f")


def _number(value):
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("ALLOCATION_RETURN_INVALID") from exc
    if not result.is_finite() or result < -100 or result.adjusted() > 12:
        raise ValueError("ALLOCATION_RETURN_INVALID")
    return result


def _component(table, name, maximum):
    match = re.search(r"其中[：:]\s*" + name + r"\s+(" + MONEY + r"|-)\s+([\d.]+|-)", table)
    if not match or (match[1] == "-") != (match[2] == "-"):
        raise ValueError("ALLOCATION_COMPONENT_MISSING")
    amount = ZERO if match[1] == "-" else Decimal(match[1].replace(",", ""))
    if not ZERO <= amount <= maximum:
        raise ValueError("ALLOCATION_COMPONENT_MISMATCH")
    return amount


def _amounts(body):
    # 估值口径分开保留，不能把行业表的净资产占比混入资产组合表。
    assets, total = _assets(body)
    table = _section(body, r"\d\.1\s*(?:报告)?期末基金资产组合情况", r"\d\.2\s*报告期末按行业")
    stock = _component(table, "股票", Decimal(assets["权益投资"]["amount_cny"]))
    bond = _component(table, "债券", Decimal(assets["固定收益投资"]["amount_cny"]))
    deposits = Decimal(assets["银行存款和结算备付金合计"]["amount_cny"])
    if "资产负债表" in body and "净资产合计" in body:
        balance = _section(body, r"[67]\.1\s*资产负债表", r"[67]\.2\s*利润表")
        match = re.search(r"净资产合计\s+(" + MONEY + r")", balance)
    else:
        # 季报主表分列 A/C 两份额。不能只拿 C 份额净资产当全组合分母。
        match = re.search(r"4\.\s*期末基金资产净值\s+(" + MONEY + r")\s+(" + MONEY + r")\s*(?:\n|$)", body)
    if not match:
        raise ValueError("ALLOCATION_NAV_MISSING")
    nav = sum(Decimal(v.replace(",", "")) for v in match.groups())
    if not ZERO < nav <= total:
        raise ValueError("ALLOCATION_NAV_INVALID")
    return total, nav, stock, bond, deposits


def _snapshot(data, cutoff):
    report = data.get("report") or {}
    if not report.get("endDate") or not report.get("publishedDate"):
        return None
    end, published = (date.fromisoformat(report[k]) for k in ("endDate", "publishedDate"))
    if not end <= published <= cutoff.astimezone(ZONE).date():
        raise ValueError("ALLOCATION_REPORT_DATE_INVALID")
    found = {}
    for doc in data.get("documents", []):
        if (doc.get("kind") != "REPORT" or CODE not in doc.get("codes", [])
                or doc.get("published_date") != str(published) or doc.get("body_scope") != "FULL_TEXT"
                or doc.get("body_truncated") or not public_by_cutoff(doc, cutoff)):
            continue
        body = doc.get("body") or ""
        if CODE not in body or "德邦鑫星价值" not in re.sub(r"\s+", "", body):
            continue
        try:
            if report_period(body)[1] != end:
                continue
            values = _amounts(body)
        except ValueError:
            continue
        validate_reading_evidence(data, [{"kind": "DOCUMENT", "ref": doc["id"]}], cutoff)
        found.setdefault(values, doc["id"])
    if len(found) > 1:
        raise ValueError("ALLOCATION_REPORT_CONFLICT")
    if not found:
        return None
    amounts, ref = next(iter(found.items()))
    return end, published, ref, amounts


def _scenarios(amounts):
    total, nav, stock, bond, deposits = amounts
    # 5 个百分点仅是测试步长。加股票先减债券，再动用扣除观察缓冲后的存款备付金。
    # 存款备付金合计不能当合同认可现金。两种分母都守住上限，不能据此认定合规。
    reduction = min(stock, STEP * total)
    available = bond + max(ZERO, deposits - STEP * total)
    increase = max(ZERO, min(STEP * total, available, Decimal("0.95") * min(total, nav) - stock))
    rows = {"disclosed": (stock, bond, deposits)}
    if reduction:
        rows["lower"] = (stock - reduction, bond + reduction, deposits)
    if increase:
        rows["higher"] = (stock + increase, max(ZERO, bond - increase), deposits - max(ZERO, increase - bond))
    return rows


def _exposure(values, total):
    stock, bond, deposits = values
    return {
        "equity_pct": _display(stock * 100 / total),
        "bond_pct": _display(bond * 100 / total),
        "deposits_and_reserves_pct": _display(deposits * 100 / total),
        "other_pct": _display((total - stock - bond - deposits) * 100 / total),
        # 股债贡献相抵时，股票涨跌幅 = 该系数 × 债券涨跌幅。纯债时此阈值不存在。
        "equity_break_even_per_bond_pct": _display(-bond / stock) if stock else None,
        "rate_shock_pp_per_year_per_100bp": _display(-bond / total),
        # 信用券占债券组合的实际比例未知。给出占比 0% 到 100% 的压力区间，不猜评级或到期日。
        "credit_shock_pp_per_1pct_loss_range": [_display(-bond / total), _display(ZERO)],
        "deposit_buffer_above_5pct_pp": _display(deposits * 100 / total - 5),
    }


def _impact(weights, total, equity_return, bond_return):
    stock, bond, _ = weights
    equity, debt = stock * equity_return / total, bond * bond_return / total
    change = equity + debt
    return {"equity_pp": _display(equity), "bond_pp": _display(debt), "combined_pp": _display(change),
            "equity_break_even_pct": _display(-bond * bond_return / stock) if stock else None,
            "direction": "UP" if change > 0 else "DOWN" if change < 0 else "FLAT"}


def _period(row, scenarios, total):
    if not isinstance(row, dict) or not isinstance(row.get("basis"), str) or not row["basis"].strip():
        raise ValueError("ALLOCATION_ASSUMPTION_BASIS_REQUIRED")
    refs = row.get("refs")
    if not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref.strip() for ref in refs):
        raise ValueError("ALLOCATION_ASSUMPTION_SOURCE_REQUIRED")
    stock, bond = (_number(row.get(k)) for k in ("equity_return_pct", "bond_return_pct"))
    results = {k: _impact(values, total, stock, bond) for k, values in scenarios.items()}
    unstable = len({v["direction"] for v in results.values()}) > 1
    if not unstable and len(results) < 3:
        unstable = None
    return {"basis": row["basis"].strip(), "refs": list(dict.fromkeys(refs)), "hypothetical": True,
            "equity_return_pct": str(stock), "bond_return_pct": str(bond), "scenarios": results,
            "direction_unstable": unstable, "confidence_cap": "LOW" if unstable is not False else None}


def analyze(data, cutoff, *, analysis=None):
    """只比较股债组合贡献的方向，不以局部压力测试代替基金净值或正式预测。"""
    if data.get("fund_code") != CODE or cutoff.tzinfo is None:
        raise ValueError("ALLOCATION_FUND_OR_CLOCK_INVALID")
    snapshot = _snapshot(data, cutoff)
    pending = {"direction_unstable": None, "confidence_cap": "LOW", "scenarios": {}}
    if not snapshot:
        return {**pending, "status": "PENDING", "source_refs": [], "report": None,
                "horizons": {h: dict(pending) for h in HORIZONS}, "gaps": ["ALLOCATION_REPORT_REQUIRED"]}
    end, published, report_ref, amounts = snapshot
    total, nav, stock, bond, deposits = amounts
    inputs = analysis if analysis is not None else data.get("daily_analysis_inputs") or {}
    assumptions = inputs.get("allocation", {})
    if not isinstance(assumptions, dict) or not set(assumptions) <= set(HORIZONS):
        raise ValueError("ALLOCATION_ASSUMPTION_HORIZON_INVALID")
    gaps, horizons, refs = [], {}, set()
    with localcontext() as context:
        context.prec = 40
        rows = _scenarios(amounts)
        exposed = {k: _exposure(v, total) for k, v in rows.items()}
        for name in ("lower", "higher"):
            if name not in rows:
                gaps.append("ALLOCATION_" + name.upper() + "_BOUND")
        for horizon in HORIZONS:
            if not assumptions.get(horizon):
                gaps.append("ALLOCATION_ASSUMPTION_" + horizon)
                horizons[horizon] = dict(pending)
                continue
            horizons[horizon] = _period(assumptions[horizon], rows, total)
            refs.update(horizons[horizon]["refs"])
        if refs - {report_ref}:
            validate_reading_evidence(data, [{"kind": "DOCUMENT", "ref": ref}
                                            for ref in sorted(refs - {report_ref})], cutoff)
        if bond:
            gaps.append("ALLOCATION_BOND_DURATION_CREDIT")
        effects = [r["direction_unstable"] for r in horizons.values()]
        unstable = True if True in effects else None if None in effects else False
        return {
            "status": "PARTIAL" if gaps else "COMPLETE", "gaps": gaps,
            "source_refs": [report_ref, *sorted(refs - {report_ref})],
            "report": {"end_date": str(end), "published_date": str(published),
                       "age_days": (cutoff.astimezone(ZONE).date() - end).days, "source_ref": report_ref,
                       "total_assets_cny": str(total), "net_assets_cny": str(nav),
                       "equity_nav_pct": _display(stock * 100 / nav), "bond_nav_pct": _display(bond * 100 / nav),
                       "deposits_and_reserves_cny": str(deposits), "qualified_cash_pct": None},
            "scenarios": exposed, "horizons": horizons, "direction_unstable": unstable,
            "confidence_cap": "LOW" if unstable is not False else None,
            "assumptions": "披露日总资产口径。股票最多上下调5个百分点，减股转债，加股先减债再减存款及备付金。"
                           "按总资产留5%观察缓冲，股票按总资产和净资产较小者的95%封顶。"
                           "仅测股债贡献，未计其他资产、负债、费用和交易成本，不能当作实时仓位或净值预测。",
            "risk_notes": {
                "rates": "利率上升100个基点时，按每年修正久期估算债券价格对总资产的影响，单位为百分点。"
                         "久期衡量债券价格对利率变动的敏感程度。该冲击单列，不能重复计入收益假设。",
                "credit": ("逐券补期限、发行人、信用利差和违约风险，不能用利率指数代替实际债券。"
                           if bond else "披露期末债券为零，减股转债仅为假设。后续买债需另核期限、信用及利率风险。"),
                "credit_stress": "假设信用债额外损失1%，按其占债券组合的比例从零到全部给出影响区间，不估实际违约率。",
                "cash": "存款及结算备付金不等于可动用现金。另核合同认可的现金、短期政府债及申赎资金需求。",
            },
        }
