"""仅登记 008888 的个人公开日线用途。条款评估和本地上限不代表发布方签发了接口合同。"""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_engine
from app.integrations import fund_008888_public_quotes as public
from app.models.fund import SourceRegistry
from app.services import fund_008888_quotes as chip
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import now
from app.services.fund_ready_sources_receipts import check
from app.services.simulation_recovery import check_storage

KIND = "PERSONAL_PUBLIC_EOD"
LICENSE = "LOCAL_NONCOMMERCIAL_RESEARCH_ONLY"
# 项目自限。按来源共享，每分钟至多每个指定品种一份。保留期限制证据复用，不自动删除原件。
DAYS = 365
POLICIES = {
    "CSINDEX": ("中证指数", "index-perf", ["000300.SH", "000905.SH"]),
    "CNINDEX": ("国证指数", "getIndexDailyData", ["980017.SZ"]),
    "SZSE": ("深圳证券交易所", "1815_fund_child", ["159995.SZ"]),
}
GUIDANCE = "https://www.nda.gov.cn/sjj/zwgk/zcjd/0317/20260317163014624457168_pc.html"


def _scope(provider, owner, source_id, verified):
    _, api, symbols = POLICIES[provider]
    rule = public.RULES[provider]
    check(all(public.SOURCES[s][:2] == (provider, api) for s in symbols), "DENIED")
    # 用登记表已有的文本列保存核查依据和实际边界。条款、所属人或品种变更须重新核对。
    return canonical(dict(purpose=LICENSE, fund_code="008888", owner_hash=owner, provider=provider,
                          symbols=symbols, resource=api, source_id=str(source_id), checked_at=stamp(verified),
                          basis="PUBLIC_PERSONAL_USE_ASSESSMENT", provider_api_contract=False,
                          terms=rule["terms"], reference=rule["units"] if provider == "CNINDEX" else rule["evidence"],
                          reviewed=rule["checked_on"], rules_hash=digest(rule), guidance=GUIDANCE,
                          raw_export=False, local_days=DAYS, local_per_minute=len(symbols)))


def verify(row, symbol):
    provider = row["source_code"]
    _, api, symbols = POLICIES[provider]
    check(symbol in symbols and row["source_kind"] == KIND and row["enabled"] is True
          and row["authorized_api_names"] == [api] and row["rate_limit_per_minute"] == len(symbols)
          and row["retention_days"] == DAYS and row["authorization_verified_at"]
          and row["license_scope"] == _scope(provider, digest(chip.owner_id()), row["source_id"],
                                             row["authorization_verified_at"]), "NO_PERMISSION")


def _register(session, owner, at):
    entries = {}
    for provider, (label, api, symbols) in POLICIES.items():
        row = session.connection().execute(select(SourceRegistry.__table__).where(
            SourceRegistry.source_code == provider)).mappings().first()
        if row:
            # 不覆盖、不扩权、不重新打开已关闭的来源。整笔事务在冲突时回滚。
            verify(row, symbols[0])
            entries[provider] = "UNCHANGED"
            continue
        source_id = uuid4()
        session.add(SourceRegistry(source_id=source_id, source_code=provider,
                                   display_name=label + "（008888 个人日线）",
                                   source_kind=KIND, license_scope=_scope(provider, owner, source_id, at),
                                   rate_limit_per_minute=len(symbols), retention_days=DAYS, enabled=True,
                                   authorized_api_names=[api], authorization_verified_at=at))
        entries[provider] = "ADDED"
    session.flush()
    return entries


def register_reviewed_sources():
    """仅在本人确认个人用途且已核查官网后显式调用。收盘巡检、研究和模拟均不得自行开户或续权。"""
    check_storage()
    owner = chip._owner()
    with Session(get_engine()) as session, session.begin():
        result = _register(session, owner, now())
        check(chip._owner() == owner, "DENIED")
    return result
