"""只在新演练首次签收时接收已审阅的本人支付宝原件。无投递时不发请求、不改工单。"""

import re
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.services import fund_008888_auto_receipts as auto
from app.services import fund_ready_account_execution as execution
from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_account import CODE, CONDITIONS, CONFIRMED_PLATFORM
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_008888_sandbox_terms import NAME
from app.services.fund_daily_commander import identity
from app.services.fund_daily_evidence import _original_path, _raw_bytes
from app.services.fund_daily_profiles import VERIFIED_SOURCE_RESULTS
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_preparation import scope_of
from app.services.fund_ready_account import AccountReaders
from app.services.simulation_recovery import check_storage

DOMAINS = ("alipay.com", "antfortune.com", "fund123.cn")
TOPICS = {
    "subscription": "申购|买入", "redemption": "赎回|卖出", "limits": "限额|上限|起购|最低",
    "settlement": "到账|到帐", "fees": "费率|申购费|赎回费|手续费",
}


def _inbox(batch):
    worker = batch / "worker-evidence"
    root = worker / CODE / "advice"
    path = root / "channel-review.json"
    check_object_path(batch, worker, worker / CODE, root, path, root / "originals")
    return path


def _channel(review, root, start, at):
    require(review["submit"] is True and review["channel"] == CONFIRMED_PLATFORM
            and set(review["checks"]) == set(CONDITIONS), "TRADE_REVIEW")
    sources = {}
    for source in review["public_sources"]:
        url = urlsplit(source["url"])
        host = url.hostname or ""
        require(url.scheme == "https" and not url.username and not url.password and url.port in (None, 443)
                and any(host == d or host.endswith("." + d) for d in DOMAINS)
                and source["channel"] == CONFIRMED_PLATFORM and source["fund_code"] == CODE
                and source["share_class"] == "C" and start <= datetime.fromisoformat(source["received_at"]) <= at,
                "TRADE_SOURCE")
        path, sha = _original_path(source)
        require(path.parent == root / "originals" and sha not in sources, "TRADE_PATH")
        check_object_path(root, path.parent, path)
        raw = _raw_bytes(path, sha)
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = raw.decode("gb18030")
        if content.lstrip().startswith("<"):
            content = BeautifulSoup(content, "html.parser").get_text(strip=True)
        text = re.sub(r"\s+", "", content)
        require(CODE in text and NAME in text, "TRADE_PRODUCT")
        sources[sha] = text
    rows = {}
    for key, item in review["checks"].items():
        quote = re.sub(r"\s+", "", item["result"])
        require(item.get("status") == "VERIFIED" and item.get("channel", CONFIRMED_PLATFORM) == CONFIRMED_PLATFORM
                and item.get("fund_code", CODE) == CODE and item.get("share_class", "C") == "C"
                and start <= datetime.fromisoformat(item["checked_at"]) <= at
                and re.search(TOPICS[key], quote) and quote in sources.get(item["source_ref"], "")
                and not re.search("待核|未核|待补|未确认|暂无数据", quote), "TRADE_QUOTE")
        rows[key] = dict(item, fund_code=CODE, share_class="C", channel=CONFIRMED_PLATFORM)
    require({item["source_ref"] for item in rows.values()} == sources.keys(), "TRADE_ORIGINALS")
    last = max(datetime.fromisoformat(row["checked_at"]) for row in rows.values())
    return dict(fund_code=CODE, channel=CONFIRMED_PLATFORM, share_class="C", checked_at=last.isoformat(),
                verified=True, checks=rows, source_ref=rows["subscription"]["source_ref"])


def stage_if_available(batch, state, rows, *, guard):
    """只认同一轮、同一账户、当次实收并已审阅的工单。既有公开估算和历史批次一概不接收。"""
    batch = Path(batch)
    path = _inbox(batch)
    if not path.is_file():
        return rows
    guard()
    saved = bound(batch)
    scope = scope_of(saved)
    start = datetime.fromisoformat(saved["created_at"])
    end = min(start + timedelta(minutes=30), datetime.fromisoformat(saved["window"]["deadline_at"]))
    # 自动签收会先在内存更新检查时间和组摘要，持久化在本函数之后。
    require(saved["formal"] is False and saved["published"] is False and not saved.get(auto.MARKER)
            and state == dict(saved, **{auto.MARKER: state[auto.MARKER], "checked_at": state["checked_at"]})
            and identity(state) == identity(saved) and start <= now() < end, "TRADE_BATCH")
    packet = read(path)
    if packet.get("trade_review", {}).get("submit") is not True:
        return rows
    source_row, = [r for r in rows if r["field"] == "advice_conditions"]
    require(source_row.get("auto_receipt") == auto.VERSION and source_row["status"] not in VERIFIED_SOURCE_RESULTS
            and packet["identity"] == identity(saved) and packet["fund_code"] == CODE
            and packet["reviewed_by"].strip(), "TRADE_INBOX")
    reader = AccountReaders(batch, clock=now)
    owner, cutoff = reader._bound(scope)
    held = reader._execution_holdings(scope, owner, cutoff)
    require(packet["account_version"] == digest(held), "TRADE_LEDGER")
    at = now()
    require(datetime.fromisoformat(source_row["attempted_at"]) < at < end, "TRADE_TIME")
    review = packet["trade_review"]
    channel = _channel(review, path.parent, start, at)
    receipt = dict(identity=identity(saved), fund_code=CODE, reviewed_by=packet["reviewed_by"], items=rows)
    result, proof, raw, target = execution._reviewed_conditions(
        batch, scope, held, cutoff, now, at, receipt=receipt, terms={"trade_conditions": channel},
        public_sources=review["public_sources"], summary=review["summary"])
    guard()
    check_storage()
    require(bound(batch) == saved and target.parent == path.parent and read(path) == packet
            and reader._execution_holdings(scope, owner, cutoff) == held and now() < end, "TRADE_CHANGED")
    execution._save_conditions(target, proof, raw)
    state["checked_at"] = max(at, datetime.fromisoformat(state["checked_at"])).isoformat()
    return result["items"]


def readback_if_staged(batch, state, rows):
    """从刚写入的台账重走正式读取器。缺口、账户变化及原件变化均不能转成已核。"""
    batch = Path(batch)
    row, = [r for r in rows if r["field"] == "advice_conditions"]
    if row["status"] not in VERIFIED_SOURCE_RESULTS:
        return None
    scope = scope_of(bound(batch, state))
    packet = read(_inbox(batch))
    original = read(batch / "supplement-funds/008888.json")
    require(original["items"] == rows and packet["identity"] == identity(state)
            and packet["fund_code"] == CODE and packet["reviewed_by"].strip(), "TRADE_READBACK")
    review = packet["trade_review"]
    expected = _channel(review, _inbox(batch).parent, datetime.fromisoformat(state["created_at"]),
                        datetime.fromisoformat(row["attempted_at"]))
    result = AccountReaders(batch, clock=now).account_reader(scope)
    proof = read(Path(row["evidence_ref"]))
    require(not result.get("pending") and result.get("trade_conditions") == expected
            and row["public_sources"] == review["public_sources"]
            and proof["ledger_hash"] == packet["account_version"], "TRADE_EXECUTION")
    return dict(verified=True, channel=CONFIRMED_PLATFORM, version=result["business_version"],
                checks=expected["checks"], formal=False, execution_approved=False)
