"""受控的境内指数日线复用入口。必须显式提供事务、授权和本基金的查变读取器。"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy.engine import Connection

from app.repositories import fund_evidence_index as repo
from app.repositories.fund_evidence_index import require
from app.services import fund_daily_evidence as evidence
from app.services import fund_evidence_index as index
from app.services.direction_1d_protocol import ZONE, canonical, digest

FIELDS = ("ts_code", "trade_date", "close", "pre_close", "pct_chg", "amount")
SYMBOL = re.compile(r"(?:[0-9]{6}\.(?:SH|SZ|CSI)|H[0-9]{5}\.CSI)")
PILOT_FIELDS = frozenset({"CLOSE:000300.SH", "CLOSE:000905.SH"})
CSI_KEY, CSI_CODE = "000171.SH", "000171.CSI"
CSI_CODEC = ("INDEX_DAILY_CSI_V2", "PRICE_000171_V1")


def provider_symbol(symbol):
    """仅对已核市场和全名的这一条建立对照，不对 .SH 普遍替换后缀。"""
    return CSI_CODE if symbol == CSI_KEY else symbol


def business_symbol(symbol):
    return CSI_KEY if symbol == CSI_CODE else symbol


def _unique(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "DUPLICATE_KEY")
    return value


def _quote(raw):
    require(isinstance(raw, bytes) and 0 < len(raw) <= 512 * 1024, "INDEX_SIZE")
    response = json.loads(raw, object_pairs_hook=_unique, parse_float=Decimal)
    require(isinstance(response, dict) and type(response.get("code")) is int and response["code"] == 0,
            "INDEX_RESPONSE")
    data = response.get("data")
    require(isinstance(data, dict) and data.get("has_more") is False and data.get("fields") == list(FIELDS)
            and isinstance(data.get("items"), list) and len(data["items"]) == 1, "INDEX_SCHEMA")
    values = data["items"][0]
    require(isinstance(values, list) and len(values) == len(FIELDS), "INDEX_ROW")
    symbol, trade_date, close, previous, change, amount = values
    require(isinstance(symbol, str) and SYMBOL.fullmatch(symbol) and isinstance(trade_date, str)
            and re.fullmatch("[0-9]{8}", trade_date), "INDEX_IDENTITY")
    day = date.fromisoformat(trade_date)
    require(day.weekday() < 5, "INDEX_WEEKEND")
    require(all(type(v) in (int, Decimal) and Decimal(v).is_finite() for v in values[2:]), "INDEX_NUMBER")
    require(close > 0 and previous > 0 and amount >= 0
            and abs(100 * (Decimal(close) / Decimal(previous) - 1) - change) <= Decimal("0.0002"), "INDEX_VALUE")
    return symbol, day.isoformat(), dict(zip(FIELDS, map(str, values), strict=True))


def parse_index_response(raw):
    """仅解析登记的单日单指数响应，以十进制文本绑定原始数值，交易日不代表公开时间。"""
    symbol, period, value = _quote(raw)
    key = digest(["index:" + symbol, "CN", "CLOSE:" + symbol, "PRICE", period])
    return {key: value}


def parse_csi_response(raw):
    """独立解析版本。业务键沿用基金档案，原始数值及供应商代码全部原样保存。"""
    symbol, period, value = _quote(raw)
    require(symbol == CSI_CODE, "INDEX_IDENTITY")
    return {digest(["index:" + CSI_KEY, "CN", "CLOSE:" + CSI_KEY, "PRICE", period]): value}


@dataclass(frozen=True)
class QuoteConsumer:
    """调用方显式持有事务。读取器、路径映射、权限和查变接口均由服务端注入。"""

    conn: Connection
    domain: str
    read_raw: Callable
    raw_path: Callable
    authorize: Callable
    recheck: Callable
    read_publication: Callable
    clock: Callable
    provider: str = "TUSHARE_PRO_FUND"
    resource: str = "index_daily"
    parser: str = "INDEX_DAILY_V1"
    rule: str = "PRICE_V1"
    purpose: str = "PREDICTION"

    @staticmethod
    def supports(code, field):
        return code in {"002112", "008888"} and field in PILOT_FIELDS

    def consume(self, task, *, scope):
        keys = scope.keys()
        field = task["field"]
        require(self.supports(scope.fund_code, field) and task["fund_code"] == scope.fund_code
                and index.stamp(task["information_cutoff"]) == keys["cutoff"], "QUOTE_SCOPE")
        require(self.conn.in_transaction() and self.purpose == "PREDICTION", "QUOTE_TRANSACTION")
        period = index.day(task["required_date"])
        symbol = field.split(":", 1)[1]
        lookup = dict(domain=self.domain, provider=self.provider, resource=self.resource, entity="index:" + symbol,
                      market="CN", field=field, basis="PRICE", period=period, kind="INDEX")
        cutoff = datetime.fromisoformat(keys["cutoff"])
        require(date.fromisoformat(period) < cutoff.astimezone(ZONE).date(), "QUOTE_PERIOD")
        # 未区分更正链的并存版本绝不能取其一。核准后再写使用回执，后续验收失败一并回滚。
        with self.conn.begin_nested():
            versions = index.candidates(self.conn, **lookup)
            eligible = [v for v in versions if not repo.changed_inputs(self.conn, v)]
            require(len(eligible) == 1, "QUOTE_MISSING_OR_AMBIGUOUS")
            version = eligible[0]
            receipt = index.certify(
                self.conn, scope, version, domain=self.domain, purpose=self.purpose,
                read_raw=self.read_raw, parsers={(self.parser, self.rule): parse_index_response,
                                                  CSI_CODEC: parse_csi_response},
                authorize=self.authorize, recheck=self.recheck, read_publication=self.read_publication,
                clock=self.clock(),
            )
            ref, check = index.inspect_use(self.conn, scope, receipt)
            require(ref["fact_version_id"] == version, "QUOTE_RECEIPT")
            fact = repo.read_node(self.conn, version, "FACT")["data"]
            source = repo.read_node(self.conn, ref["source_version_id"], "SOURCE")["data"]
            require(source["url"] == "https://api.tushare.pro"
                    and all(lookup[k] == source[k] for k in ("provider", "domain", "resource"))
                    and all(lookup[k] == fact[k] for k in ("entity", "market", "field", "basis", "period", "kind")),
                    "QUOTE_IDENTITY")
            close_at = datetime.combine(date.fromisoformat(period), time(15), ZONE)
            require(index.stamp(fact["happened_at"]) == index.stamp(close_at), "QUOTE_SESSION")
            return self._result(scope, ref, check, source, fact, cutoff)

    def _result(self, scope, ref, check, source, fact, cutoff):
        # 再核补件将要交付的真实路径。授权读取器核过的字节和下游能读回的文件必须是同版。
        path, checksum = evidence._original_path(
            {"raw_path": str(self.raw_path(source)), "raw_sha256": check["raw_sha256"]})
        require(0 < path.stat().st_size == source["size"] <= 512 * 1024, "QUOTE_PATH_SIZE")
        raw = evidence._raw_bytes(path, checksum)
        supplied, period, facts = _quote(raw)
        symbol = business_symbol(supplied)
        require(fact["value"] == facts and fact["value_hash"] == digest(facts)
                and supplied == provider_symbol(symbol)
                and fact["field"] == "CLOSE:" + symbol and fact["period"] == period, "QUOTE_REPLAY")
        # 事实索引使用十进制文本。原验收接口要求同原始 JSON 的数字类型。
        values = dict(zip(FIELDS, json.loads(raw)["data"]["items"][0], strict=True))
        body = canonical(values)
        published = datetime.fromisoformat(check["published_at"]).astimezone(ZONE)
        public = {
            "id": "reference-quote:" + symbol + ":" + checksum, "url": source["url"], "kind": "MARKET_DATA",
            "raw_path": str(path), "raw_sha256": checksum, "source_hash": checksum, "body": body,
            "body_hash": digest(body), "body_scope": "VERIFIED_SOURCE_TRANSFORM",
            "published_date": published.date().isoformat(), "published_at": check["published_at"],
            "received_at": check["received_at"], "available_at": check["available_at"],
            "publication_proof": check["publication_proof"],
        }
        quote = {"source_ref": public["id"], "date": period, "close": values["close"],
                 "previous_close": values["pre_close"], "change_pct": values["pct_chg"],
                 "turnover_thousand_cny": values["amount"]}
        result = {
            "status": "REUSED_VERIFIED", "fund_code": scope.fund_code, "field": fact["field"], "required_date": period,
            "summary": f"{symbol} {period} 收盘已核原件、当轮授权、公开时间及查变回执。",
            "attempted_source": source["url"], "evidence_ref": str(path), "evidence_sha256": checksum,
            "evidence_index_ref": ref, "public_sources": [public],
            "observations": {"quote": quote, "source": {k: v for k, v in public.items() if k != "body"}},
        }
        evidence.validate_supplement_sources(result, scope.fund_code, cutoff, path, raw)
        return result
