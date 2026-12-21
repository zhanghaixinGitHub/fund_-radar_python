"""只读复核华宝官方开放日公告、C 类概要和转载全文。不推算估值日。"""

import json
import re
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from pypdf import PdfReader

from app.commands.fund_daily_f01_bond_calendar import BASE, FUND, MIRROR, ROOT
from app.commands.fund_daily_inventory_audit import DAY, _load
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_exposure_common import now
from app.services.original_downloads import lookup_original
from app.services.prediction_daily_guidance import scheduled_information_cutoff
from app.services.prediction_trial_v2 import storage_check

FOLDER = ROOT / "daily-prediction-20261216-fund-017437"
NOTICE = "关于" + FUND + "2027年开放日的提示性公告"


def _cached(url, kind, cutoff):
    found = lookup_original(url, kind, 256 * 1024)
    if found is None:
        raise ValueError("HUABO_CACHE_MISS")
    raw, meta = found
    key = digest(dict(url=url, kind=kind, params=None, version=None))
    old = _load(FOLDER / "supplement-original-receipts" / (key + ".json"))
    if (meta["request_hash"] != key or sha256(raw).hexdigest() != meta["sha256"] or len(raw) != meta["byte_count"]
            or any(old[k] != meta[k] for k in ("request_hash", "file", "sha256", "byte_count"))):
        raise ValueError("HUABO_RECEIPT_CHANGED")
    proof = {k: meta[k] for k in ("request_hash", "sha256", "byte_count", "received_at")}
    proof.update(url=url, received_by_cutoff=datetime.fromisoformat(meta["received_at"]) <= cutoff)
    if kind == "pdf":
        doc = PdfReader(BytesIO(raw))
        if "2027" in unquote(url) and len(doc.pages) != 1:
            raise ValueError("HUABO_NOTICE_PAGES")
        body = re.sub(r"\s+", "", doc.pages[0].extract_text()).removeprefix("1")
    else:
        soup = BeautifulSoup(raw.decode("gb18030"), "html.parser")
        body = re.sub(r"\s+", "", "".join(soup.stripped_strings))
    return body, proof


def _compare(official, product, mirror):
    if (not product.startswith(FUND + "（C类份额）基金产品资料概要（更新）")
            or not all(v in product for v in ("基金主代码017436", "下属基金代码017437", "送出日期：2026年12月02日",
                                              "基金管理人华宝基金管理有限公司", "开放频率每个开放日"))):
        raise ValueError("HUABO_SHARE_CHANGED")
    if (not official.startswith(NOTICE) or not official.endswith("华宝基金管理有限公司2026年12月10日")
            or not all(v in official for v in ("上海证券交易所、深圳证券交易所", "美国市场", "同时开放交易的工作日",
                                               "非开放日", "临时休市", "申购和赎回"))):
        raise ValueError("HUABO_NOTICE_CHANGED")
    heading, _, content = mirror.partition("信息全文")
    if "流水号5766826基金代码017436公告日期2026-12-10" not in heading:
        raise ValueError("HUABO_MIRROR_CHANGED")
    dates = re.findall(r"(2027-\d\d-\d\d)\*", official)
    if len(dates) != 9 or dates != sorted(set(dates)):
        raise ValueError("HUABO_DATES_CHANGED")
    return dict(notice_non_open_dates=dates, c_code_printed="017437" in official,
                normalized_body_matches=content.partition("基金信息类型")[0] == official,
                normalized_body_sha256=sha256(official.encode()).hexdigest())


def review():
    ledger = _load(FOLDER / "supplement-funds/017437.json")
    index = BASE / "inventory-audit.json"
    cutoff = scheduled_information_cutoff(ledger["window"], "017437")
    if (index.absolute() != index.resolve() or index.stat().st_size > 200_000
            or digest(ledger) != json.loads(index.read_bytes())["inputs"]["017437"]["receipt_hash"]
            or ledger["fund_code"] != "017437" or ledger["day"] != DAY
            or cutoff.isoformat() != DAY + "T00:30:00+08:00"):
        raise ValueError("HUABO_BATCH_CHANGED")

    def source(field, day):
        url, = [s["url"] for i in ledger["items"] if i["field"] == field for s in i["public_sources"]
                if urlsplit(s["url"]).netloc == "www.fsfund.com" and s["published_date"] == day]
        return url

    url = source("VALUATION_CALENDAR", "2026-12-10")
    if url != source("NOTICES", "2026-12-10"):
        raise ValueError("HUABO_REFERENCES_DIFFER")
    official, notice = _cached(url, "pdf", cutoff)
    product, summary = _cached(source("NOTICES", "2026-12-02"), "pdf", cutoff)
    mirror, copy = _cached(MIRROR.format("5766826"), "html", cutoff)
    return dict(day=DAY, code="017437", cutoff=cutoff.isoformat(), published_date="2026-12-10",
                official=notice, product_summary=summary, mirror=copy, comparison=_compare(official, product, mirror),
                scope="公告适用于本基金。官网 C 类概要列明主代码 017436、C 类 017437。比对正文只去页码及空白。",
                limits="合并沪深休市和临时暂停后核申赎。公告不证明估值日、限额及所有渠道可交易。"
                       "未重新检查线上更正，未据接收时间认定截点可用。",
                verified_t20=None, production_accepted=0, downloads=0)


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    result = review()
    path = BASE / "f01-huabo-notice.json"
    if path.absolute() != path.resolve():
        raise ValueError("HUABO_REPORT_PATH")
    raw = canonical(result).encode()
    storage_check(since)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    if path.read_bytes() != raw:
        raise ValueError("HUABO_REPORT_CHANGED")
    print(canonical(result["comparison"]))


if __name__ == "__main__":
    main()
