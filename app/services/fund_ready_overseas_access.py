"""只消费已核来源登记及独立回执，不以接口存在或目录可读推定授权。"""

import json
from pathlib import Path

from sqlalchemy import inspect, select

from app.models.fund import SourceRegistry
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_index import hashed, stamp
from app.services.fund_exposure_common import PROJECT, ROOT, read
from app.services.fund_f03_sources import Unavailable
from app.services.fund_ready_overseas_sources import CODE, LIMIT, identity, require
from app.services.original_downloads import read_original_receipt

DOMAIN = "LOCAL_FUND_RADAR_OVERSEAS_V1"
FORMATS = {"TENCENT": "json", "CFETS": "json", "UST": "xml", "FSFUND": "html", "SINA_FUND": "html",
           "EASTMONEY_FUND": "json", "NASDAQ_TRADER": "json"}


def registered_grant(scope, source, fact, purpose, row):
    """只读登记表内明确的结构化使用范围。旧自由文本、未核来源和未知有效期均不推断许可。"""
    try:
        permission = json.loads(row["license_scope"])
        expected = {"fund_code": CODE, "purpose": purpose, "resource": source["resource"],
                    **{k: fact[k] for k in ("entity", "market", "field", "basis")}}
        if (not isinstance(permission, dict) or permission.get("use") != "AUTHORIZED_RESEARCH_REPLAY"
                or permission.get("store_original") is not True or permission.get("recheck") is not True
                or permission["owner_hash"] != scope.owner_hash or expected not in permission["permissions"]
                or not permission["period_from"] <= fact["period"] <= permission["period_through"]):
            return None
        valid_from, expires_at = stamp(permission["valid_from"]), stamp(permission["expires_at"])
        version = digest([source["provider"], str(row["source_id"]), stamp(row["authorization_verified_at"]),
                          row["retention_days"], row["rate_limit_per_minute"], permission])
        grant = {**expected, "domain_key": source["domain_key"], "provider": source["provider"],
                 "owner_hash": scope.owner_hash, "period": fact["period"], "version": version, "allowed": True,
                 "valid_from": valid_from, "expires_at": expires_at, "retention_days": row["retention_days"]}
        if source["provider"] == "UST":
            # 读取已存证据与自动整月收取分开授权，不从 CC0 或可访问性推断本机许可。
            grant.update(collection=permission.get("collection"), period_from=permission["period_from"],
                         period_through=permission["period_through"], rate=row["rate_limit_per_minute"])
        return grant
    except (ValueError, TypeError, KeyError):
        return None


def registry_coverage(conn):
    """只返回来源层的初筛结果，不含账户、合同、目录或连接信息。"""
    codes = set()
    table = SourceRegistry
    rows = conn.execute(select(table.source_code, table.enabled, table.authorized_api_names,
                               table.authorization_verified_at, table.retention_days, table.rate_limit_per_minute)
                        .where(table.source_code.in_(FORMATS)))
    for provider, enabled, apis, verified, retention, rate in rows:
        if enabled is True and verified and retention > 0 and rate > 0 and isinstance(apis, list):
            codes.update((provider, name) for name in apis if isinstance(name, str))
    fields = ("CLOSE:NDX.US", "FX", "US_REAL_YIELD", "OVERSEAS_NAV", "US_VALUATION_RULE", "US_EXCHANGE",
              "US_DISCLOSED_REPORT", "VALUATION_CALENDAR")
    return {field: identity(field)[:2] in codes for field in fields}


class OverseasAccess:
    """授权必须同时来自来源登记和有时间、用途、份额、字段限制的真实授权读取器。"""

    def __init__(self, conn, *, directory, clock, budget, grant_reader=None):
        self.conn, self.clock, self.budget = conn, clock, budget
        self.grant_reader = grant_reader or registered_grant
        self.root = Path(directory).absolute() / "overseas"
        require(self.root.resolve() == self.root and self.root.drive.lower() == PROJECT.drive.lower(),
                "OVERSEAS_PATH")

    def permitted(self, field):
        if self.conn.dialect.name == "sqlite" and not inspect(self.conn).has_table(SourceRegistry.__tablename__):
            return False
        provider, resource = identity(field)[:2]
        row = self.conn.execute(select(SourceRegistry.enabled, SourceRegistry.authorized_api_names,
                                       SourceRegistry.authorization_verified_at)
                                .where(SourceRegistry.source_code == provider)).first()
        return bool(row and row.enabled and row.authorization_verified_at
                    and isinstance(row.authorized_api_names, list) and resource in row.authorized_api_names)

    def capture(self, scope, *, field, required_date, original, refreshed, read_publication):
        from app.services.fund_ready_overseas_capture import capture

        return capture(self, scope, field=field, required_date=required_date, original=original,
                       refreshed=refreshed, read_publication=read_publication)

    def maintain_treasury(self, scope, *, budget, clock):
        from app.services.fund_stage4_treasury import maintain_access

        return maintain_access(self, scope, budget=budget, clock=clock)

    def authorize(self, scope, source, fact, purpose):
        if scope.fund_code != CODE or purpose != "PREDICTION" or source["domain"] != DOMAIN:
            return None
        provider, resource, url, entity, market, basis, kind = identity(fact["field"])
        if ((source["provider"], source["resource"], source["url"]) != (provider, resource, url)
                or (fact["entity"], fact["market"], fact["basis"], fact["kind"]) != (entity, market, basis, kind)):
            return None
        row = self.conn.execute(select(SourceRegistry.__table__)
                                .where(SourceRegistry.source_code == provider)).mappings().first()
        if (not row or not row["enabled"] or not row["authorization_verified_at"] or not row["license_scope"]
                or row["rate_limit_per_minute"] <= 0 or row["retention_days"] <= 0
                or not isinstance(row["authorized_api_names"], list) or resource not in row["authorized_api_names"]
                or not self.grant_reader):
            return None
        grant = self.grant_reader(scope, source, fact, purpose, dict(row))
        if grant and stamp(row["authorization_verified_at"]) <= stamp(grant["valid_from"]) <= stamp(self.clock()):
            return grant
        return None

    @staticmethod
    def _original(source):
        suffix = FORMATS[source["provider"]]
        raw, meta = read_original_receipt(hashed(source["locator"]), suffix, LIMIT)
        require(meta["sha256"] == source["raw_sha256"] and meta["byte_count"] == source["size"],
                "OVERSEAS_ORIGINAL_CHANGED")
        return raw, meta

    def raw_path(self, source):
        return ROOT / self._original(source)[1]["file"]

    def read_raw(self, source):
        return self._original(source)[0]

    def _path(self, section, key):
        path = self.root / section / (hashed(key) + ".json")
        require(path.resolve() == path, "OVERSEAS_PATH")
        return path

    def _proof(self, section, key):
        path = self._path(section, key)
        require(0 < path.stat().st_size <= 16_384)
        payload = read(path)
        require(digest(payload) == key, "OVERSEAS_PROOF_CHANGED")
        return payload

    def has_check(self, key):
        return self._path("checks", key).is_file()

    def read_check(self, key):
        value = self._proof("checks", key)
        _, fresh = read_original_receipt(hashed(value["observation_locator"]), FORMATS[value["provider"]], LIMIT)
        require(fresh["sha256"] == value["raw_sha256"] and stamp(fresh["received_at"]) == value["observed_at"]
                and value["binding"]["cutoff"] <= value["observed_at"] <= value["checked_at"],
                "OVERSEAS_PROOF_CHANGED")
        return canonical(value).encode()

    def read_publication(self, source, key):
        value = self._proof("publication", key)
        require(value["raw_sha256"] == source["raw_sha256"], "OVERSEAS_PROOF_CHANGED")
        return canonical(value).encode()

    def recheck(self, scope, version, source):
        """仅消费已授权采集器本批观察到的同版回执。缺少回执时不凭旧证据签发。"""
        self.budget()
        path = self._path("observations", digest([scope.keys(), version]))
        if not path.is_file():
            raise Unavailable("UNVERIFIED")
        require(0 < path.stat().st_size <= 4096)
        key = hashed(read(path)["check_locator"])
        check = self._proof("checks", key)
        _, meta = self._original(source)
        require(stamp(meta["received_at"]) == stamp(check["received_at"])
                and scope.keys()["cutoff"] <= stamp(check["observed_at"]) <= stamp(check["checked_at"])
                and check["source_locator"] == source["locator"] and check["raw_sha256"] == source["raw_sha256"],
                "OVERSEAS_PROOF_CHANGED")
        return {**check, "check_sha256": key, "check_locator": key}, self.read_check(key)
