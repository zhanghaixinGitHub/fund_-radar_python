"""一次性隔离发布。数据库只读重开后复算评分和预测输出，不注册到线上发布表。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from app.services import prediction_review_v2_publication as publication
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_daily_analysis import before_adoption
from app.services.fund_daily_commander import identity
from app.services.fund_daily_prediction_v2 import verify_outputs
from app.services.fund_daily_quality import quality_code, rating_breakdown
from app.services.fund_daily_quality_readback import DirectionUnavailable, _check_release, _release_id
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_f03_rating import calculate_rating, check_readback
from app.services.fund_prediction_snapshot_compat import materials_input_identity
from app.services.fund_rating_reviewed_snapshot import KEYS, archive_root
from app.services.fund_ready_account_rating import dossier
from app.services.prediction_window_v2 import publication_deadline


class Storage:
    """仅建立全新库。归档和建议分别插入，运行中只信任已回读且与本次内容摘要相符的行。"""

    def __init__(self, batch, state, *, expected=None):
        self.batch, self.state = Path(batch), state
        bound(self.batch, state)
        self.hashes = {} if expected is None else dict(expected)
        self.read_only = expected is not None
        self.allow_advice = False
        self.path = self.batch / "isolated-delivery.sqlite3"
        self._check()
        if self.read_only:
            require(self.path.is_file(), "STORE_MISSING")
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                require({r[0] for r in conn.execute("SELECT kind FROM delivery")} == set(expected), "STORE_ROWS")
            return
        with self.path.open("xb"):
            pass
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE delivery (kind TEXT PRIMARY KEY, body TEXT NOT NULL, sha TEXT NOT NULL)")

    def _check(self):
        bound(self.batch, self.state)
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = Path(str(self.path) + suffix)
            require(path.resolve() == path and (not path.exists() or path.stat().st_nlink == 1), "STORE_LINK")
            if suffix:
                require(not path.exists(), "STORE_BUSY")

    def insert(self, kind, value):
        require(not self.read_only or (self.allow_advice and kind == "advice"
                and set(self.hashes) == {"rating", "forecast", "presentation"}), "STORE_READ_ONLY")
        self.allow_advice = False
        self._check()
        data = dict(isolation="FRESH_V1", scope=identity(self.state), body=value)
        checksum = digest(data)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("INSERT INTO delivery VALUES (?,?,?)",
                         (kind, json.dumps(data, ensure_ascii=False), checksum))
        self.hashes[kind] = checksum
        return self.load(kind)

    def load(self, kind):
        self._check()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            row = conn.execute("SELECT body,sha FROM delivery WHERE kind=?", (kind,)).fetchone()
        require(row and self.hashes.get(kind) == row[1], "STORE_READBACK")
        data = json.loads(row[0])
        require(digest(data) == row[1] and data["isolation"] == "FRESH_V1"
                and data["scope"] == identity(self.state), "STORE_CHANGED")
        return data["body"]


def _check_nav(cases):
    from app.db.session import get_engine

    with get_engine().connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        publication._check_live_reference_nav(conn, cases)


def _frozen(stored, *, clock):
    archive = stored["archive"]
    require(archive["publication_type"] == "STRICT_V2_TRIAL" and digest(archive) == stored["contentHash"]
            and archive["policy_hash"] == stored["policyHash"], "STRICT_ARCHIVE")
    frozen = json.loads(archive["source_packets"][CODE]["canonical_json"])
    at = datetime.fromisoformat(stored["adopted_at"])
    frozen["published_view"] = publication.public_view(stored["views"][CODE], at, clock=clock())
    return frozen, archive["cases"], at


def _periods(stored, state, frozen, cases, adopted, at):
    """按正式 daily_records 的规则投影本次事务，交回原 verify_outputs 判定是否有方向。"""
    materials = read(Path(frozen["data"]["materials_path"]))
    require(digest(materials) == frozen["data"]["materials_hash"], "MATERIAL_CHANGED")
    records = []
    for item in cases:
        row, binding = item["case"], item["workflow_identity"]
        deadline = publication_deadline(binding)
        require(not item.get("carried_forward") and binding["owner_hash"] == identity(state)["owner_hash"]
                and adopted <= at < deadline and row["fund_code"] == CODE, "RELEASE_WINDOW")
        review = item["analysis"]["review"]
        end = (review.get("estimated_target") or {}).get("day")
        estimated = (review.get("output_kind") == "ESTIMATED_OUTLOOK" and end and not binding.get("end_date")
                     and row["decision"] in {"UP", "DOWN"})
        eligible = binding.get("ex_ante_eligible") is True
        kind = ("ESTIMATED_OUTLOOK" if estimated else "CONDITIONAL_OUTLOOK"
                if row["horizon"] == "M6_V1" and not binding.get("end_date")
                and review.get("output_kind") != "ESTIMATED_OUTLOOK"
                else "DATED_FORECAST" if eligible else "RETROSPECTIVE")
        records.append(dict(binding, id=f"{stored['release_id']}:{CODE}:{row['horizon']}", fund_code=CODE,
                            horizon=row["horizon"], source_decision=row["decision"],
                            decision="ABSTAIN" if row["decision"] == "BLOCKED" else row["decision"],
                            source_reason=item["analysis"].get("summary"),
                            estimated_end_date=end if estimated else None,
                            owner_verified=True, analysis_version=stored["version"], record_kind=kind,
                            policy_hash=stored["policyHash"], review_complete=binding["snapshot_verified"]))
    rows = verify_outputs(CODE, state["window"], records, materials_input_hash=materials_input_identity(materials),
                          materials_ready=True)["horizons"]
    try:
        identifier = _release_id(rows, CODE)
    except DirectionUnavailable as error:
        # 已审阅、尚未判定也可留档。正式质量复核仍会按原规则退回这些周期。
        identifier = error.release_id
    require(identifier == stored["release_id"], "RELEASE_PERIODS")
    return rows


def publish(store, trial, clock):
    from app.services.fund_008888_sandbox_freeze import inventory

    batch, state = store.batch, store.state
    scope = scope_of(state)
    cutoff = datetime.fromisoformat(scope.cutoff)
    folder = batch / "analysis" / CODE / digest(scope.keys())[:12]
    trial = Path(trial)
    require(quality_code(state) == CODE and trial == trial.resolve() == folder / "trial", "STRICT_PATH")
    prepared = publication.prepare_trial_release(trial, holdings=inventory(), clock=clock())
    archive = prepared["archive"]
    require(set(prepared["views"]) == {CODE} and archive["owner_audit"]["owner_hash"] == scope.owner_hash
            and digest(archive) == prepared["contentHash"], "TRIAL_CHANGED")
    started = datetime.fromisoformat(state["created_at"])
    captured = datetime.fromisoformat(archive["manifest"]["captured_at"])
    require(started <= captured <= datetime.fromisoformat(archive["summary"]["checked_at"]) <= clock()
            and all(captured <= datetime.fromisoformat(c["analysis"]["evaluated_at"]) for c in archive["cases"]),
            "TRIAL_TIME")
    for result in archive["summary"]["results"]:
        path = Path(result["result_path"])
        require(path == path.resolve() and path.parent == trial / "results" / CODE / result["horizon"],
                "TRIAL_RESULT_PATH")
    before_adoption(batch, state, prepared)
    packet = json.loads(archive["source_packets"][CODE]["canonical_json"])
    data = packet["data"]
    require(data["batch_id"] == scope.batch_id and data["f03_research"]["binding"] == digest(scope.keys())
            and data["materials_path"] == str(folder / "materials.json"), "TRIAL_BATCH")
    has_directions = all(item["case"]["decision"] in {"UP", "DOWN"} for item in archive["cases"])
    if has_directions:
        _check_release(state, CODE, cutoff, packet, archive["cases"])
    publication._verify_sources(archive)
    _check_nav(archive["cases"])
    adopted = clock()
    require(adopted < datetime.fromisoformat(state["window"]["deadline_at"]), "RELEASE_EXPIRED")
    if store.read_only:
        stored = store.load("forecast")
        require(all(stored[k] == v for k, v in prepared.items()), "STRICT_READBACK")
    else:
        stored = store.insert("forecast", dict(prepared, release_id=str(uuid4()), adopted_at=adopted.isoformat()))
    frozen, cases, adopted = _frozen(stored, clock=clock)
    if has_directions:
        _check_release(state, CODE, cutoff, frozen, cases)
    rows = _periods(stored, state, frozen, cases, adopted, clock())
    return stored["release_id"], rows, frozen["published_view"], cases


def read_release(store, code, expected_id, clock):
    stored = store.load("forecast")
    require(code == CODE and expected_id == stored["release_id"], "RELEASE_BINDING")
    publication._verify_sources(stored["archive"])
    _check_nav(stored["archive"]["cases"])
    return _frozen(stored, clock=clock)


def publish_rating(store, supplied, clock):
    cutoff = datetime.fromisoformat(scope_of(store.state).cutoff)
    ref, source = dossier(CODE, cutoff)
    require(ref and source and source["raw_input_id"] == ref["sha256"], "RATING_SOURCE")
    bundle = source["bundle"]
    computation = calculate_rating(CODE, cutoff.date(), bundle, frozen_at=cutoff, root=archive_root())
    original = read(store.batch / "rating-public.json")
    require((supplied is None or supplied == original) and original == computation["public"], "RATING_CHANGED")
    rating_breakdown(CODE, original, day=cutoff.date())
    expiry = min(datetime.fromisoformat(bundle["verified_at"]) + timedelta(days=31),
                 datetime.combine(date.fromisoformat(bundle["holding_date"]), time.min, UTC) + timedelta(days=210))
    require(clock() < expiry, "RATING_EXPIRED")
    stored = store.load("rating") if store.read_only else None
    ref = stored.get("recalculation", stored)["batch_id"] if stored else str(uuid4())
    rating = dict(original, validUntil=expiry.isoformat(), ratingRef=ref)
    calc = computation["calculation"]
    computed = dict(status="PUBLISHED", batch_id=ref, bundle=bundle, rating=rating, valid_until=expiry.isoformat(),
                    raw_score=calc["partial_score"],
                    dimension_values={KEYS[k]: v["candidate"] for k, v in calc["dimensions"].items()})
    # 月评已发布时，重算结果独立留存。Java 和业务读回只用运行中服务返回的原版月评。
    live = cutoff.date() >= date(2026, 12, 24)
    if live:
        from app.services.fund_008888_sandbox_http import check_monthly, monthly

        rating = stored["rating"] if store.read_only else monthly()
        check_monthly(original, rating, cutoff)
        require(clock() < datetime.fromisoformat(rating["validUntil"]), "MONTHLY_EXPIRED")
        computed = dict(recalculation=computed, rating=rating)
    saved = stored if store.read_only else store.insert("rating", computed)
    require(saved == computed, "RATING_STORE_CHANGED")
    record = saved["recalculation"] if live else saved
    checked = check_readback(computation, record)
    require(checked["read_back"] and record["rating"]["ratingRef"] == checked["batch_id"], "RATING_READBACK")
    return saved["rating"]
