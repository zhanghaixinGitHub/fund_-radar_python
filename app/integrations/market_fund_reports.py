"""基金市场公开报告目录与原文；仅正常公开读取，缓存正文、留存失败和来源版本。"""

import json
import re
import time
from datetime import date
from pathlib import Path

import httpx

from app.integrations.dbfund_reports import bounded_get
from app.integrations.public_fund_reports import (
    BODY_URL,
    CATALOG_URL,
    announcement_body_version,
    announcement_params,
    existing_announcement,
    report_period,
)
from app.services import fund_exposure_common as exposure
from app.services.fund_exposure_common import _publish, now
from app.services.fund_materials_store import versioned_save
from app.services.material_content import content_digest, location_exists, source_bytes, source_size
from app.services.original_downloads import fetch_original

TABLE_URL = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"


def period(title: str):
    """完整报告的更正版可采集；只有更正说明、提示或摘要的公告不能冒充完整报告。"""
    return report_period(title)


class MarketReportClient:
    """每批最多500次请求、串行限速；连续失败熔断。原文成功后按哈希复用，不定期重下。"""

    def __init__(self, root: Path):
        self.root, self.count, self.last, self.failures = root, 0, 0.0, 0
        self.body_downloads = 0
        self.client = httpx.Client(
            timeout=httpx.Timeout(25, connect=5),
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"},
        )

    def close(self):
        self.client.close()

    def _get(self, url: str, params: dict) -> bytes:
        if url not in (CATALOG_URL, BODY_URL, TABLE_URL):
            raise ValueError("MARKET_REPORT_HOST")
        if self.count >= 500 or self.failures >= 5:
            raise ValueError("MARKET_REPORT_REQUEST_LIMIT_OR_SOURCE_UNAVAILABLE")
        time.sleep(max(0, 0.35 - (time.monotonic() - self.last)))
        self.count += 1
        self.last = time.monotonic()
        try:
            raw = bounded_get(self.client, url, 20_000_000, params=params)
            self.failures = 0
            return raw
        except httpx.HTTPError:
            self.failures += 1
            raise

    def _archive(self, raw: bytes, suffix: str, url: str, params: dict) -> dict:
        sha = content_digest(raw)
        p = self.root / "sources" / (sha + suffix)
        p.parent.mkdir(parents=True, exist_ok=True)
        if location_exists(p):
            if content_digest(source_bytes(p)) != sha:
                raise ValueError("MARKET_REPORT_ARCHIVE_HASH")
        else:
            # 来源正文不可覆盖；并发入口由业务锁串行执行。
            _publish(p, raw)
        return {
            "file": p.relative_to(self.root).as_posix(),
            "sha256": sha,
            "url": url,
            "params": params,
            "received_at": now().isoformat(),
        }

    def catalog(self, code: str) -> list[dict]:
        """完整翻页校验总数、身份与重复项；目录空值不能引起历史删除。"""
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("MARKET_REPORT_FUND_CODE")
        entries, seen, expected = [], set(), None
        for page in range(1, 21):
            params = {"fundcode": code, "pageIndex": page, "pageSize": 100, "type": 3}
            raw = self._get(CATALOG_URL, params)
            value = json.loads(raw)
            rows, total = value.get("Data"), value.get("TotalCount")
            if (
                value.get("ErrCode") != 0
                or not isinstance(rows, list)
                or type(total) is not int
                or not 0 <= total <= 2000
            ):
                raise ValueError("MARKET_REPORT_CATALOG_SCHEMA")
            expected = total if expected is None else expected
            if total != expected or value.get("PageIndex") != page or len(rows) > 100:
                raise ValueError("MARKET_REPORT_CATALOG_CHANGED")
            self._archive(raw, ".json", CATALOG_URL, params)
            for row in rows:
                article = row.get("ID", "")
                if row.get("FUNDCODE") != code or not re.fullmatch(r"AN\d{18}", article) or article in seen:
                    raise ValueError("MARKET_REPORT_CATALOG_IDENTITY")
                seen.add(article)
                target = period(row.get("TITLE", ""))
                if target:
                    published = date.fromisoformat(str(row["PUBLISHDATEDesc"])[:10]).isoformat()
                    if not target[0] <= published <= str(now().date()):
                        raise ValueError("MARKET_REPORT_CATALOG_DATE")
                    entries.append(
                        {
                            "id": article,
                            "title": row["TITLE"],
                            "end": target[0],
                            "kind": target[1],
                            "published": published,
                            "attachment_type": row.get("ATTACHTYPE"),
                        }
                    )
            if len(seen) == total:
                return entries
            if not rows:
                break
        raise ValueError("MARKET_REPORT_CATALOG_INCOMPLETE")

    def body(self, code: str, entry: dict, previous: dict | None = None) -> dict:
        """同一目录版本只下载一次；解析失败可复用原文，空正文允许下次重试。"""
        version = announcement_body_version(entry.get("title"), entry.get("published"))
        if previous and previous.get("source"):
            ref = previous["source"]
            if ref.get("original_version") in (None, version):
                read_source(self.root, ref)
                return ref

        def validate(raw):
            value = json.loads(raw)
            data = value.get("data") or {}
            body = data.get("notice_content")
            if (
                value.get("success") != 1 or data.get("art_code") != entry["id"]
                or code not in {s.get("stock") for s in data.get("security", [])}
                or not isinstance(body, str) or len(body) < 1500
            ):
                raise ValueError("MARKET_REPORT_BODY_UNAVAILABLE")

        _, receipt = self.announcement(code, entry, validate=validate)
        receipt.update(article_id=entry["id"], title=entry["title"], published_on=entry["published"])
        versioned_save(self.root / "receipts" / code / (entry["id"] + ".json"), receipt)
        return receipt

    def announcement(self, code, entry, *, validate):
        """公告正文由公告号和目录版本共同识别，报告、份额、消息入口共用。"""
        if not re.fullmatch(r"AN\d{18}", entry["id"]):
            raise ValueError("MARKET_REPORT_ARTICLE_ID")
        params = announcement_params(entry["id"])

        def download():
            raw = self._get(BODY_URL, params)
            self.body_downloads += 1
            return raw

        version = announcement_body_version(entry.get("title"), entry.get("published"))
        name = entry["id"] + ".json"
        local = [(self.root, self.root / category / code / name) for category in ("receipts", "body-receipts")]
        raw, shared = fetch_original(
            BODY_URL, "json", 20_000_000, download, params=params, version=version, validate=validate,
            existing=lambda: existing_announcement(params, version, code, local),
        )
        return raw, {
            "file": str(exposure.ROOT / shared["file"]), "storage": "shared-original-v1",
            "sha256": shared["sha256"], "url": BODY_URL, "params": params, "received_at": shared["received_at"],
            "original_version": version,
        }

    def table(self, code: str, end: str, kind: str) -> dict:
        """仅新报告解析需要时读取同报告期的公开持仓表；不在日常目录检查中读取行情。"""
        params = {
            "type": "jjcc" if kind == "stocks" else "zqcc",
            "code": code,
            "topline": 1000,
            "year": int(end[:4]),
            "month": int(end[5:7]),
        }
        raw = self._get(TABLE_URL, params)
        ref = self._archive(raw, ".txt", TABLE_URL, params)
        return {**ref, "fund_code": code, "kind": kind}


def read_source(root: Path, reference: dict) -> bytes:
    """按受控来源引用读库，原件迁走后继续校验库内长度和原始来源摘要。

    路径必须属于调用者的资料根目录；20MB限制先查库内原始长度，不能先stat已迁走的
    原文件。独立临时目录的显式解析仍沿用统一读取器的实体文件兼容行为。
    """
    path = (root / reference["file"]).resolve()
    if reference.get("storage") == "shared-original-v1":
        from app.services.material_file_access import original_bytes

        sha = reference["sha256"]
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("MARKET_REPORT_SOURCE_HASH")
        if path != (exposure.ROOT / "raw" / (sha + ".json")).resolve() or source_size(path) > 20_000_000:
            raise ValueError("MARKET_REPORT_SOURCE_PATH")
        return original_bytes(path, expected_hash=sha)
    if not path.is_relative_to(root.resolve()) or source_size(path) > 20_000_000:
        raise ValueError("MARKET_REPORT_SOURCE_PATH")
    raw = source_bytes(path)
    if content_digest(raw) != reference["sha256"]:
        raise ValueError("MARKET_REPORT_SOURCE_HASH")
    return raw
