"""全市场基金公告采集；公开转载与管理人原件区分，失败不伪装为无公告。

复用已有公开来源、限速和内容寻址归档。这里仅提供原文与候选事项，
不会根据公告标题直接判断利好利空、整改完成或改变正式评级。
"""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import text

from app.core.config import get_settings
from app.core.logging import get_logger
from app.db.session import get_engine
from app.integrations.market_fund_reports import MarketReportClient, read_source
from app.integrations.public_fund_reports import CATALOG_URL, report_period
from app.services.fund_exposure_common import now, read
from app.services.fund_materials_store import versioned_save

_EVENT = re.compile("基金经理|投资策略|基金合同|费率|管理费|托管费|销售服务费|监管|处罚|警示|暂停|赎回|清算|清盘|合并")
logger = get_logger(__name__)


def directory() -> Path:
    return Path(get_settings().fund_insight_directory) / "market-workflow" / "news"


class MarketNewsClient(MarketReportClient):
    """全部公告目录使用type=0，不能把仅含定期报告的type=3当作完整近期消息。"""

    def news_catalog(self, code: str, lower: str) -> list[dict]:
        if not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("MARKET_NEWS_FUND_CODE")
        entries, seen, expected, previous_day = [], set(), None, None
        # 最后一页可能只有窗口外的行。另存轻量指针，避免丢掉跨页终点及空目录证据。
        self.catalog_pages = []
        for page in range(1, 21):
            params = {"fundcode": code, "pageIndex": page, "pageSize": 100, "type": 0}
            raw = self._get(CATALOG_URL, params)
            value = json.loads(raw)
            rows, total = value.get("Data"), value.get("TotalCount")
            if value.get("ErrCode") != 0 or not isinstance(rows, list) or type(total) is not int:
                raise ValueError("MARKET_NEWS_CATALOG_SCHEMA")
            expected = total if expected is None else expected
            if total != expected or value.get("PageIndex") != page or total < 0 or len(rows) > 100:
                raise ValueError("MARKET_NEWS_CATALOG_CHANGED_OR_LIMIT")
            catalog_source = self._archive(raw, ".json", CATALOG_URL, params)
            self.catalog_pages.append(catalog_source)
            dates = []
            for row in rows:
                article = row.get("ID", "")
                published = str(row.get("PUBLISHDATEDesc", ""))[:10]
                # 栏目公开日期独立保存；同日只有日期精度，后续预测仍须验证盘中可用时间。
                datetime.strptime(published, "%Y-%m-%d")
                if (
                    row.get("FUNDCODE") != code
                    or not re.fullmatch(r"AN\d{18}", article)
                    or article in seen
                    or published > now().date().isoformat()
                ):
                    raise ValueError("MARKET_NEWS_CATALOG_IDENTITY_DATE")
                seen.add(article)
                dates.append(published)
                if published >= lower:
                    entries.append(
                        {"id": article, "title": row["TITLE"], "published": published, "catalog_source": catalog_source}
                    )
            # 任务要求核验最近30日，不应因为基金多年历史公告超过两千条而失败。
            # 只有确认页内及跨页日期倒序、总数稳定后，才可在越过下界时提前结束；
            # 若顺序异常或窗口内仍超过20页，继续明确失败，不把截断当成覆盖完整。
            if dates != sorted(dates, reverse=True) or (previous_day and dates and dates[0] > previous_day):
                raise ValueError("MARKET_NEWS_CATALOG_ORDER")
            if len(seen) > total or (len(seen) < total and len(rows) < 100 and not (dates and dates[-1] < lower)):
                raise ValueError("MARKET_NEWS_CATALOG_CHANGED_OR_LIMIT")
            if len(seen) == total or dates and dates[-1] < lower:
                return entries
            if not rows:
                raise ValueError("MARKET_NEWS_CATALOG_INCOMPLETE")
            previous_day = dates[-1]
        raise ValueError("MARKET_NEWS_CATALOG_LIMIT")

    def news_body(self, code: str, entry: dict, old: dict | None = None) -> dict:
        """已取得的同一公告版本复用原文；目录标题或日期变化时重新取得并保留旧版。"""
        minimum = 1500 if report_period(entry["title"]) else 50

        def extract(raw, *, minimum_length=50):
            value = json.loads(raw)
            data = value.get("data") or {}
            body = data.get("notice_content", "")
            if (
                value.get("success") != 1 or data.get("art_code") != entry["id"]
                or not isinstance(body, str) or len(body.strip()) < minimum_length
            ):
                raise ValueError("MARKET_NEWS_BODY_UNVERIFIED")
            return data, body

        # 身份核验失败时正文回执仍已归档，不能因为尚未进入items就重复下载。
        # 只以原响应中的公告号、标题和公开日期重新绑定；身份仍由下方逐篇核验。
        receipt = self.root / "body-receipts" / code / (entry["id"] + ".json")
        if (
            not old or any(old.get("entry", {}).get(key) != entry.get(key) for key in ("id", "title", "published"))
        ) and receipt.exists():
            archived = read(receipt)
            data = json.loads(read_source(self.root, archived)).get("data") or {}
            identity_matches = all(
                data.get(field, "") == entry.get(key) for field, key in (("art_code", "id"), ("notice_title", "title"))
            )
            same_publication_day = str(data.get("notice_date", ""))[:10] == entry.get("published")
            reviewed_directory_link = False
            if identity_matches and not same_publication_day:
                # 正文日期与份额目录收录日可能不同。只有已经逐篇核实并同时绑定
                # 当前目录和该原文摘要的适用凭据，才能复用首次原件；日期变化没有
                # 对应凭据时仍重取并重新审阅，不能用此兼容跳过修订或身份冲突。
                from app.services.fund_news_identity import checked_applicability

                reviewed_directory_link = checked_applicability(self.root, code, entry, archived) is not None
            if identity_matches and (same_publication_day or reviewed_directory_link):
                old = {"entry": entry, "source": archived}
        # 本轮目录核验编号、标题及公开日期未变时，复用真实原件与原取得时刻。
        # 目录有修订信号才重新取得；不宣称能发现来源未提示的原地改写。
        if (
            old
            and all(old.get("entry", {}).get(key) == entry.get(key) for key in ("id", "title", "published"))
            and old.get("source")
            and datetime.fromisoformat(old["source"]["received_at"]) <= now()
        ):
            raw = read_source(self.root, old["source"])
            received = old["source"]["received_at"]
            source = old["source"]
        else:
            raw, source = self.announcement(
                code, entry, validate=lambda content: extract(content, minimum_length=minimum),
            )
            received = source["received_at"]
        # 即便后续身份核验失败，也保存真实取得回执，避免只剩原始字节而丢失取得时间。
        versioned_save(self.root / "body-receipts" / code / (entry["id"] + ".json"), source)
        data, body = extract(raw)
        identity = None
        if code not in {s.get("stock") for s in data.get("security", [])}:
            from app.services.fund_news_identity import checked_applicability

            identity = checked_applicability(self.root, code, entry, source)
            if identity is None:
                raise ValueError("MARKET_NEWS_BODY_UNVERIFIED")
        return {
            "entry": entry,
            "source": source,
            "body": body,
            "received_at": received,
            "source_kind": "PUBLIC_REPRINT",
            "publication_precision": "DAY",
            "requires_review": True,
            "candidate_material_event": bool(_EVENT.search(entry["title"])),
            "applicability_review": identity,
        }


def collect(code: str, *, client=None, root: Path | None = None, progress=lambda *args: None) -> dict:
    """采集一只基金的30日公告，目录完整才可记录检查成功；既有失败和旧公告留档。"""
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("MARKET_NEWS_FUND_CODE")
    root = root or directory()
    state_path = root / "funds" / (code + ".json")
    old = read(state_path) if state_path.exists() else {}
    current = now()
    if old.get("status") == "SUCCEEDED" and old.get("finished_at"):
        cutoff = current.replace(hour=7 if code == "017437" else 0, minute=0 if code == "017437" else 30,
                                 second=0, microsecond=0)
        cross_cutoff = (code in {"002112", "008888", "017437"} and current >= cutoff and
                        (not old.get("started_at") or datetime.fromisoformat(old["started_at"]) < cutoff))
        if (not cross_cutoff and old.get("coverage", {}).get("end") == current.date().isoformat()
                and 0 <= (current - datetime.fromisoformat(old["finished_at"])).total_seconds() < 600):
            return {**old, "reused": True}
    owned = client is None
    client = client or MarketNewsClient(root)
    result = {
        "fund_code": code,
        "started_at": current.isoformat(),
        "status": "RUNNING",
        "items": old.get("items", {}),
        "errors": [],
        # 候选事项必须一直等待有原文依据的审阅，不能因第二次下载内容相同就自动消失。
        "candidate_events": list(old.get("candidate_events", [])),
        "catalog_complete": False,
    }
    try:
        lower = (current.date() - timedelta(days=30)).isoformat()
        entries = client.news_catalog(code, lower)
        pages = getattr(client, "catalog_pages", None)
        if pages:
            result["catalog_pages"] = list(pages)
        present = {entry["id"] for entry in entries}
        # 窗口内原来存在、现被撤掉的公告需要人工查明，保留旧版，不把它算作本次仍命中。
        for key, old_item in result["items"].items():
            if key not in present and old_item["entry"]["published"] >= lower:
                result["errors"].append({"article_id": key, "reason": "CATALOG_REVISION_PENDING"})
        result["catalog_complete"] = True
        result["coverage"] = {"start": lower, "end": current.date().isoformat()}
        for i, entry in enumerate(entries, 1):
            progress(i - 1, len(entries), code, "正在核验基金公告原文")
            try:
                item = client.news_body(code, entry, result["items"].get(entry["id"]))
                previous = result["items"].get(entry["id"])
                result["items"][entry["id"]] = item
                if item["candidate_material_event"] and (
                    not previous or previous["source"]["sha256"] != item["source"]["sha256"]
                ):
                    event = {"fund_code": code, "article_id": entry["id"], "source_hash": item["source"]["sha256"]}
                    if event not in result["candidate_events"]:
                        result["candidate_events"].append(event)
            except (ValueError, OSError, KeyError, TypeError, httpx.HTTPError) as error:
                logger.exception(
                    "fund_market_news.collect >>> 公告原文核验未完成, fund_code=%s, article_id=%s", code, entry["id"]
                )
                result["errors"].append({"article_id": entry["id"], "reason": type(error).__name__})
        result["status"] = "PARTIAL_SUCCESS" if result["errors"] else "SUCCEEDED"
    except Exception as error:
        logger.exception("fund_market_news.collect >>> 公告目录或来源访问失败, fund_code=%s", code)
        result["status"] = "FAILED"
        result["errors"].append({"reason": type(error).__name__})
    finally:
        if owned:
            client.close()
    result["finished_at"] = now().isoformat()
    versioned_save(state_path, result)
    return result


def synchronize(code: str, *, progress=lambda *args: None, client=None, root=None) -> dict:
    """独立和批量入口共用跨进程锁；同一基金不会由两个任务同时改写公告游标。"""
    if not re.fullmatch(r"[0-9]{6}", code):
        raise ValueError("MARKET_NEWS_FUND_CODE")
    key = "market-fund-news:" + code
    with get_engine().connect() as connection:
        if not connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key,0))"), {"key": key}):
            raise ValueError("MARKET_NEWS_BUSY")
        try:
            return collect(code, progress=progress, client=client, root=root)
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key,0))"), {"key": key})


def refresh_material_news_link(code: str, *, root=None) -> dict:
    """仅衔接已核验公告，不重复持仓检查或公司采集，不设置综合就绪或评级。

    初始资料及旧缺口继续由内容寻址历史保留。新的公告正文、适用凭据和候选事项
    参与来源摘要，旧综合批准及旧事项用途回执不会静默沿用到新来源。
    """
    from app.services.direction_1d_protocol import digest

    root = Path(root) if root is not None else directory().parent
    news_root = root / "news"
    state = read(news_root / "funds" / (code + ".json"))
    if state.get("fund_code") != code or state.get("status") != "SUCCEEDED" or not state.get("catalog_complete"):
        raise ValueError("MARKET_NEWS_LINK_INCOMPLETE")
    manifest = {}
    for article, item in state["items"].items():
        # items保留全部历史原文；本轮30日覆盖只绑定本轮窗口。不能让窗口外
        # 旧机构资料的凭据过期阻断新公告，也不删除这些旧原文或未结事项。
        published = item.get("entry", {}).get("published", "")
        coverage = state.get("coverage", {})
        if coverage.get("start") and published < coverage["start"]:
            continue
        if coverage.get("end") and published > coverage["end"]:
            raise ValueError("MARKET_NEWS_LINK_FUTURE_ITEM")
        raw = json.loads(read_source(news_root, item["source"]))
        data = raw.get("data") or {}
        if raw.get("success") != 1 or data.get("art_code") != article or data.get("notice_content") != item["body"]:
            raise ValueError("MARKET_NEWS_LINK_SOURCE_MISMATCH")
        identity = None
        if code not in {s.get("stock") for s in data.get("security", [])}:
            from app.services.fund_news_identity import checked_applicability

            identity = checked_applicability(news_root, code, item["entry"], item["source"])
            if identity is None:
                raise ValueError("MARKET_NEWS_BODY_UNVERIFIED")
        manifest[article] = {"source_hash": item["source"]["sha256"], "identity_hash": digest(identity)}
    path = root / "materials" / (code + ".json")
    material = read(path)
    if material.get("fund_code") != code:
        raise ValueError("MARKET_NEWS_LINK_FUND_MISMATCH")
    basis = material.get("news_link_base_source_hash", material["source_hash"])
    material.update(
        news_link_base_source_hash=basis,
        news_link_manifest=manifest,
        news_link_checked_at=now().isoformat(),
        source_hash=digest({"original_materials_source_hash": basis, "reviewed_news": manifest}),
        candidate_events=state["candidate_events"],
        prediction_ready=False,
        rating_ready=False,
    )
    material["gaps"] = [g for g in material["gaps"] if g != "本次公告目录或原文尚未核验完整"]
    material["status"] = "PARTIAL_SUCCESS" if material["gaps"] else "SUCCEEDED"
    versioned_save(path, material)
    return material
