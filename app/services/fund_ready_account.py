"""F05 本人正份额、月评与前次正式发布的只读适配器。账户快照绝不倒填到预测截点。"""

import json
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.commands.holding_advice_inventory import core_engine
from app.db.session import get_engine
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_analysis import PERIODS
from app.services.fund_evidence_index import stamp
from app.services.fund_exposure_common import PROJECT, now
from app.services.fund_f03_rating import plan_rating
from app.services.fund_f04_brief import text as short_text
from app.services.fund_prediction_outcome_calendar import is_estimated_target
from app.services.fund_ready_account_rating import options, read_rating
from app.services.prediction_release_evidence import ReleaseEvidence


def _require(condition, reason):
    if not condition:
        raise ValueError("READY_ACCOUNT_" + reason)


@contextmanager
def _session():
    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        with Session(conn, autoflush=False) as session:
            yield session


def _owner(scope):
    scope.keys()
    path = PROJECT / ".local-runs/automation-owner/account.json"
    _require(path.resolve() == path and path.stat().st_size <= 4096, "BINDING_FILE")
    owner = json.loads(path.read_bytes())["owner_user_id"]
    _require(owner and digest(owner) == scope.owner_hash, "OWNER")
    return owner


def _holdings(owner, code):
    """只读取本人。一般只看本份额，核重叠时才取本人其余正份额。"""
    engine = core_engine()
    try:
        with engine.connect() as connection:
            query = """
                SELECT fund_code,snapshot,updated_at FROM sim_position
                WHERE user_id=:owner AND (snapshot->>'shares')::numeric>0
            """
            if code is not None:
                query += " AND fund_code=:code"
            items = connection.execute(text(query), dict(owner=owner, code=code)).mappings()
            result = {}
            for item in items:
                fund, snapshot = item["fund_code"], item["snapshot"]
                units = Decimal(str(snapshot["shares"]))
                _require(fund == snapshot["fundCode"] and fund not in result and units.is_finite() and units > 0
                         and (code is None or fund == code), "POSITION")
                result[fund] = dict(shares=str(units), version=digest([fund, snapshot, item["updated_at"]]))
            return result
    finally:
        engine.dispose()


def _period(item, scope, packet_hash, packet, cutoff):
    analysis, case, identity = item["analysis"], item["case"], item["workflow_identity"]
    review = analysis["review"]
    horizon, decision = case["horizon"], case["decision"]
    _require(not item.get("carried_forward") and identity["owner_hash"] == scope.owner_hash
             and identity["snapshot_verified"] is True and analysis["review_hash"] == digest(review)
             and analysis["packet_hash"] == packet_hash and analysis["information_cutoff"] == cutoff
             and analysis["period"] == packet["periods"][horizon]
             and analysis["fund_code"] == review["fund_code"] == case["fund_code"] == scope.fund_code
             and analysis["horizon"] == review["horizon"] == horizon
             and analysis["decision"] == review["decision"] == decision
             and decision in {"UP", "DOWN", "ABSTAIN", "BLOCKED"},
             "PREVIOUS_RECORD")
    # 上轮正式存档可能是因缺证据暂不定向。仍校验原包和原因，但不能从条件性文字中提取涨跌方向。
    if decision in {"ABSTAIN", "BLOCKED"}:
        reasons, recovery = review.get("abstention_reasons"), review.get("recovery_conditions")
        _require(review.get("packet_hash") == packet_hash and review.get("dominant_factors") == []
                 and all(isinstance(group, list) and group and all(isinstance(v, str) and v.strip() for v in group)
                         for group in (reasons, recovery)), "PREVIOUS_ABSTENTION")
        return None
    factors = {f["id"]: f for f in review["factors"]}
    _require(len(factors) == len(review["factors"]) and review["dominant_factors"]
             and isinstance(review["change_conditions"], list) and review["change_conditions"], "PREVIOUS_FACTORS")
    main = factors[review["dominant_factors"][0]]
    counter = review["strongest_counter"]
    opposition = factors[counter[0]]["mechanism"] if counter else review["counter_search_result"]
    estimated = is_estimated_target(analysis) or is_estimated_target(analysis["period"])
    note = "预计目标日，仅供参考。" if estimated else ""
    return dict(direction=decision, support=short_text(note + review["summary"]), counter=short_text(opposition),
                persistence=short_text(main["window_path"]), confidence=short_text(analysis["confidence"]),
                conditions=[short_text(v) for v in review["change_conditions"]])


def _previous(session, scope, cutoff):
    # 先用轻量视图限到最近一轮，再读同一发布的原包。当前一轮不合格时不悄悄回退更早版本。
    row = session.execute(text("""
        SELECT release_id,adopted_at,archive FROM prediction_review_v2_release
        WHERE views ? :code AND adopted_at<=:cutoff ORDER BY adopted_at DESC,release_id DESC LIMIT 1
    """), dict(code=scope.fund_code, cutoff=cutoff)).mappings().first()
    if not row or str(row["release_id"]) == scope.batch_id:
        return None
    archive = row["archive"]
    if (archive.get("publication_type") != "STRICT_V2_TRIAL"
            or (archive.get("owner_audit") or {}).get("owner_hash") != scope.owner_hash):
        return None
    items = [i for i in archive["cases"] if i["case"]["fund_code"] == scope.fund_code]
    if len(items) != len(PERIODS) or {i["case"]["horizon"] for i in items} != set(PERIODS):
        return None
    evidence = ReleaseEvidence(session.connection()).read_packet(
        archive["source_packets"][scope.fund_code], archive=archive
    )
    frozen = json.loads(evidence["canonical_json"])
    previous = frozen["data"]["information_cutoff"]
    if stamp(previous) >= stamp(cutoff):
        return None
    _require(frozen["data"]["fund_code"] == scope.fund_code and stamp(previous) <= stamp(row["adopted_at"])
             <= stamp(cutoff), "PREVIOUS_SCOPE")
    packet = frozen["packet"]
    version = digest(packet)
    periods = {i["case"]["horizon"]: _period(i, scope, version, packet, previous) for i in items}
    if any(v is None for v in periods.values()):
        # 对照要求四期同轮。缺方向时不拼接、不追溯更早发布，继续独立核验当月评分。
        return None
    return dict(owner_hash=scope.owner_hash, fund_code=scope.fund_code, cutoff=previous, periods=periods,
                published_at=row["adopted_at"].isoformat(), batch_id=str(row["release_id"]), read_back=True,
                version=digest([row["release_id"], version, [i["analysis"]["review_hash"] for i in items]]))


class AccountReaders:
    """对接 Preparation 和 ShadowReview。每次取用重新核对账户绑定，日志只用 inspect 的摘要。"""

    def __init__(self, directory, *, clock=now):
        self.directory = Path(directory)
        self.clock = clock

    def _bound(self, scope):
        owner = _owner(scope)
        _require(scope.keys()["cutoff"] <= stamp(self.clock()), "FUTURE")
        return owner, datetime.fromisoformat(scope.cutoff).astimezone(ZONE)

    def positions(self, scope):
        owner, _ = self._bound(scope)
        row = _holdings(owner, scope.fund_code).get(scope.fund_code)
        return dict(binding=digest(scope.keys()), owner_hash=scope.owner_hash, fund_code=scope.fund_code,
                    checked_at=self.clock().isoformat(), positive=bool(row),
                    business_version=digest([scope.owner_hash, scope.fund_code, row]))

    def rating_options(self, scope):
        _, cutoff = self._bound(scope)
        with _session() as session:
            result = options(session, scope.fund_code, cutoff, scope=scope)
            if scope.fund_code == "008888":
                from app.services.fund_008888_applicable import REPLAY, attach

                if (cutoff == REPLAY and self.directory.parent == PROJECT.parent
                        and self.directory.name.startswith(".trial-008888-round-")
                        and self.directory.resolve() == self.directory):
                    attach(session, scope, cutoff, result, isolated=True)
                elif (cutoff == REPLAY and self.directory.name == "batch"
                      and self.directory.parent.parent.name == "008888-fresh"):
                    from app.services.fund_008888_sandbox_identity import bound
                    from app.services.fund_f03_preparation import scope_of

                    _require(scope_of(bound(self.directory)).keys() == scope.keys(), "FRESH_SCOPE")
                    attach(session, scope, cutoff, result, isolated=True)
            return result

    def references(self, scope):
        _, cutoff = self._bound(scope)
        with _session() as session:
            previous = _previous(session, scope, cutoff)
            rating = read_rating(session, scope, cutoff)
        return {key: row for key, row in (("previous", previous), ("rating", rating)) if row}

    def _execution_holdings(self, scope, owner, cutoff):
        from app.services.fund_008888_account import SETTLED_FROM, trade_review_active

        held = _holdings(owner, None if scope.fund_code in {"008888", "017437"} else scope.fund_code)
        if scope.fund_code in held and trade_review_active(scope.fund_code, cutoff):
            if scope.fund_code == "002112":
                from app.services.fund_002112_trial_account import bind
            else:
                from app.services.fund_008888_account import bind

            # 历史批次仍按其原始信息截点解释回执。新轮用到可用日的份额减实时待卖。
            args = {"settled": True} if cutoff.astimezone(ZONE).date() >= SETTLED_FROM else {}
            held, _ = bind(owner, held, self.clock(), **args)
        return held

    def account_reader(self, scope):
        from app.services.fund_ready_account_execution import execution

        owner, cutoff = self._bound(scope)
        held = self._execution_holdings(scope, owner, cutoff)
        return execution(self.directory, scope, held, cutoff, self.clock)

    def stage_conditions(self, scope, *, receipt, terms, public_sources, summary):
        """仅显式审阅时调用。生成同轮交易条件证明，返回全量待合并工单，不直接改台账。"""
        from app.services.fund_ready_account_execution import stage_conditions

        owner, cutoff = self._bound(scope)
        held = self._execution_holdings(scope, owner, cutoff)
        return stage_conditions(self.directory, scope, held, cutoff, self.clock, receipt=receipt, terms=terms,
                                public_sources=public_sources, summary=summary)

    def inspect(self, scope):
        held = self.positions(scope)
        if not held["positive"]:
            return dict(positive=False, execution_pending=["NO_POSITIVE_POSITION"])
        inputs = self.rating_options(scope)
        plan = plan_rating(scope.fund_code, scope.cutoff[:10],
                           **{k: v for k, v in inputs.items() if k != "dossier_ref"})
        references = self.references(scope)
        execution = self.account_reader(scope)
        return dict(positive=True, rating_month=plan["rating_month"], dossier=bool(inputs.get("dossier_ref")),
                    sessions=len(inputs["sessions"]), nav_days=len(inputs["available"].get("nav", [])),
                    dividend_days=len(inputs["available"].get("dividend", [])),
                    previous="previous" in references, rating="rating" in references,
                    execution_pending=execution.get("pending", []))
