"""008888 后台只查公开目录。每个范围独立续查，不取正文、不签收、不依赖正式派发。"""

import json
import math
import re
from contextlib import nullcontext
from functools import partial
from time import monotonic, sleep
from urllib.parse import urlencode, urlsplit

import httpx

from app.integrations import fund_pilot_events as events
from app.integrations import fund_public_directories as directories
from app.integrations.public_fund_reports import CATALOG_URL, report_period

_SIZE = {"EASTMONEY_FUND": 100, "EASTMONEY_STOCK": 100, "BIS": 15}
_LIMITED = {"ACCESS_REQUIRED", "RATE_LIMITED", "ACCESS_STOPPED"}
_CORRECTION = re.compile(
    r"更正|纠正|修订|修正|勘误|补充|更新|撤销|撤回|作废|取消|变更|废止|"
    r"\b(?:corrections?|correcting|revised|amendments?|withdrawal)\b", re.I
)
_REPORT = re.compile(r"季度报告|[一二三四1234]季报|中期报告|半年报|年度报告|年报|财务报告|财务报表")
_ORDER = re.compile(
    r"订单|中标|签约|签订.{0,12}合同|采购|销售合同|重大合同|购销合同|供货|合同履行|合同进展|"
    r"交付|交货|发货|送样|验收|回款|收款|货款到账|收到.{0,8}(?:货款|预付款|合同款)"
)
_TERMS = re.compile(r"招募说明书|产品资料概要|基金合同|托管协议|费率|申购|赎回|转换|限额|开放日|交易安排")


def groups(symbols):
    """证券代码来自外部已核实的披露名单。单家公司不能挤占其他公司的公告页。"""
    codes = tuple(symbols)
    if (len(codes) > 10 or any(not isinstance(s, str) or not re.fullmatch(
            r"(?:6[0-9]{5}\.SH|[03][0-9]{5}\.SZ|[489][0-9]{5}\.BJ)", s) for s in codes)
            or len(set(codes)) != len(codes)):
        raise ValueError("DOCUMENT_CATALOG_STOCK_SCOPE")
    return ("EASTMONEY_FUND:008888", "EASTMONEY_FUND:159995",
            *(f"EASTMONEY_STOCK:{s}" for s in sorted(codes)),
            "GOV:gov", "NDRC:ndrc", "NDRC:implementation", "BIS:bis")


def _url(source, key, page):
    if source == "EASTMONEY_FUND":
        return CATALOG_URL + f"?fundcode={key}&pageIndex={page}&pageSize=100&type=0"
    if source == "EASTMONEY_STOCK":
        return events.NOTICE + urlencode(dict(stock_list=key[:6], page_size=100, page_index=page, ann_type="A"))
    if source == "BIS":
        return events.BIS + (f"&page={page}" if page > 1 else "")
    return directories.SOURCES[key]


def accounting_notice(source, title):
    """识别编报准则及审计机构公告。更正、具体报告或多事项标题仍按原规则核件。"""
    compact = re.sub(r"\s+", "", title)
    return bool(source == "EASTMONEY_STOCK" and not _CORRECTION.search(compact)
                and not re.search(r"重述|重编|差错|调整|追溯|改正|补正|20[0-9]{2}年", compact)
                and _REPORT.findall(compact) == ["财务报告"]
                and re.fullmatch(r"(?:[^:：]{1,80}[:：])?[^:：]{0,80}?关于(?:统一)?(?:采用|执行)(?:中国)?企业会计准则"
                                 r"编制财务报告(?:及(?:境外)?(?:审计机构|会计师事务所|核数师)辞任)?的公告", compact))


def _classify(source, title):
    # 只标注目录线索。更正公告与报告全文分别保留原编号，不能将提示性公告当成新持仓。
    compact = re.sub(r"\s+", "", title)
    if source not in {"EASTMONEY_FUND", "EASTMONEY_STOCK"}:
        return "POLICY", None
    fund = source == "EASTMONEY_FUND"
    if fund and _TERMS.search(compact):
        return "TERMS", None
    if accounting_notice(source, compact):
        return "NOTICE", None
    if _REPORT.search(compact) and not re.search(r"摘要|提示性公告|披露提示|预约披露|业绩说明会|业绩预告", compact):
        normalized = re.sub(r"([一二三四1234])季报", r"\1季度报告", compact.replace("半年报", "半年度报告"))
        normalized = re.sub(r"(?<!半)年报(?!告)", "年度报告", normalized)
        # 修订通知可以指出报告所属期间，但它本身不能顶替报告。多期合并更正不猜单一报告期。
        period = report_period(re.sub(r"(?:更正|修订)公告", "", normalized))
        if len(set(re.findall(r"20[0-9]{2}年", normalized))) > 1 or len(_REPORT.findall(normalized)) > 1:
            period = None
        return ("FUND_REPORT" if fund else "COMPANY_REPORT"), period[0] if period else None
    if not fund and _ORDER.search(compact):
        return "ORDER", None
    return "NOTICE", None


def _row(source, key, item, identifier, title, version=None):
    if not isinstance(title, str) or not title.strip() or len(title) > 1024 or not identifier.isascii():
        raise ValueError("CATALOG_TITLE_OR_ID")
    if source.startswith("EASTMONEY_") and not re.fullmatch(r"AN[0-9]{18}", identifier):
        raise ValueError("CATALOG_ARTICLE_ID")
    if version is not None and (type(version) not in {int, str} or not re.fullmatch(r"[\w.-]{1,80}", str(version))):
        raise ValueError("CATALOG_VERSION")
    kind, period = _classify(source, title)
    return dict(source=source, entity="POLICY" if kind == "POLICY" else key, doc_id=identifier, title=title,
                published_on=item.get("published_date", item.get("notice_date")), published_at=item.get("published_at"),
                url=item["url"], kind=kind, revision=bool(_CORRECTION.search(title)), period=period,
                version=str(version) if version is not None else None, evidence_eligible=False,
                **({"section": key} if kind == "POLICY" else {}))


def _domestic(raw, source, key):
    # 正文重读要核对完整标题。沿用首页解析器的来源身份、网址和日期校验，不能截成 140 字提示。
    found = {}
    for href, title, hint in directories._rows(key, raw):
        if not href or not title or not (url := directories._link(key, href)):
            continue
        identifier = url.rsplit("/", 1)[-1].split(".")[0]
        item = {"url": url, **directories._stamp(key, hint)}
        row = _row(source, key, item, identifier, " ".join(title.split()))
        if identifier in found and found[identifier] != row:
            raise ValueError("CATALOG_POLICY_CONFLICT")
        found[identifier] = row
        if len(found) >= 120:
            break
    if not found:
        raise ValueError("CATALOG_EMPTY")
    return list(found.values())


def _parse(raw, *, source, key, page, meta):
    if source in {"GOV", "NDRC"}:
        return _domestic(raw, source, key)
    doc = json.loads(raw)
    if source == "EASTMONEY_FUND":
        if type(doc["PageIndex"]) is not int or doc["PageIndex"] != page:
            raise ValueError("FUND_PAGE")
        # 原解析器仅接受首页。先核对真实页码，再复用其基金、公告编号、日期与链接校验。
        data = raw if page == 1 else json.dumps({**doc, "PageIndex": 1}).encode()
        items = events.fund_announcements(data, key)
        total, entries = doc["TotalCount"], doc["Data"]
        rows = [_row(source, key, item, item["article_id"], entry["TITLE"], entry.get("VERSION"))
                for item, entry in zip(items, entries, strict=True)]
    elif source == "EASTMONEY_STOCK":
        data = doc["data"]
        if data.get("page_index", page) != page or data.get("page_size", 100) != 100:
            raise ValueError("STOCK_PAGE")
        items = events.announcements(raw, [key[:6]])
        total, entries = data.get("total_hits"), data["list"]
        rows = [_row(source, key, item, item["article_id"], entry["title"], entry.get("version"))
                for item, entry in zip(items, entries, strict=True)]
    else:
        total, entries = doc.get("count"), doc["results"]
        rows = []
        for item, entry in zip(events.restrictions(raw), entries, strict=True):
            identifier = item["document_id"]
            prefix = "https://www.federalregister.gov/documents/" + item["published_date"].replace("-", "/") + "/"
            if (not re.fullmatch(r"[0-9]{4}-[0-9]{4,6}", identifier)
                    or not re.fullmatch(re.escape(prefix + identifier) + r"/[a-zA-Z0-9_-]+/?", item["url"])):
                raise ValueError("BIS_DETAIL")
            rows.append(_row(source, key, item, identifier, entry["title"], entry.get("version")))
    if not isinstance(entries, list) or len(rows) > _SIZE[source] or len({row["doc_id"] for row in rows}) != len(rows):
        raise ValueError("CATALOG_COUNT")
    if total is not None and (type(total) is not int or total < 0 or len(rows) > total):
        raise ValueError("CATALOG_TOTAL")
    meta["total"] = total
    return rows


def _fetch(client, url, parser, deadline, guard, blocked, last):
    host = urlsplit(url).netloc
    if host in blocked:
        return {"status": "ACCESS_STOPPED", "rows": []}
    guard()
    now = monotonic()
    wait = max(0, last.get(host, now - 1) + 0.35 - now)
    if now + wait >= deadline:
        return {"status": "TIME_BUDGET", "rows": []}
    if wait:
        sleep(wait)
        guard()
    last[host] = monotonic()
    sample = directories.fetch_sample(client, url, deadline, parser)
    if sample["status"] in _LIMITED:
        blocked.add(host)
    elif monotonic() >= deadline:
        return {**sample, "status": "TIME_BUDGET", "rows": []}
    return sample


def _pages(client, group, anchor, deadline, guard, blocked, last, max_pages):
    source, key = group.split(":")
    previous = [anchor] if isinstance(anchor, str) else list(anchor)
    crossed = []
    seen, expected = set(), None
    for page in range(1, max_pages + 1):
        url, meta = _url(source, key, page), {}
        parser = partial(_parse, source=source, key=key, page=page, meta=meta)
        sample = _fetch(client, url, parser, deadline, guard, blocked, last)
        result = dict(group=group, source=source, scope=key, page=page, catalog_url=url,
                      response_sha256=sample.get("response_sha256"), rows=[], more=False, anchor_found=False,
                      evidence_eligible=False, coverage="UNVERIFIED")
        if sample["status"] not in {"SAMPLE", "NO_MATCH_IN_SAMPLE"}:
            yield dict(result, status="RESTRICTED" if sample["status"] in _LIMITED else "ERROR",
                       reason=sample["status"], http_status=sample.get("http_status"))
            return
        rows, total = sample["rows"], meta.get("total")
        current = {row["doc_id"] for row in rows}
        if (page > 1 and total != expected) or current & seen or (total is not None and len(seen) + len(rows) > total):
            yield dict(result, status="PARTIAL", reason="CATALOG_CHANGED_DURING_PAGING")
            return
        expected = total
        seen.update(current)
        result.update(rows=rows, total=total)
        # 读取整页后再比对旧编号。任一旧编号被提前置顶、其余编号被挤到下一页时不能提前结束。
        crossed.extend(row["doc_id"] for row in rows if row["doc_id"] in previous)
        if previous and crossed == previous:
            yield dict(result, status="OK", coverage="ANCHOR_FOUND", anchor_found=True)
            return
        if not previous and total == len(seen) and rows:
            yield dict(result, status="OK", coverage="EXHAUSTED")
            return
        # 首次只建近期目录基线。长假后必须实际翻到旧编号，不能凭“本页有数据”补签漏掉的区间。
        more = bool(previous and source in _SIZE and page < max_pages and rows and total != len(seen))
        reason = "ANCHOR_MISSING" if previous else "INITIAL_SAMPLE"
        if crossed != previous[:len(crossed)]:
            reason = "ANCHOR_REORDERED"
        if more:
            reason = "MORE_PAGES"
        yield dict(result, status="PARTIAL", coverage=reason, reason=reason, more=more)
        if not more:
            return


def discover(symbols, *, deadline, guard, client=None, only=None, anchors=None, max_pages=3):
    """逐组返回目录页。anchors 按组提供上次成功首页的公告编号，more=True 时继续读同组。"""
    available = groups(symbols)
    selected = set(available if only is None else only)
    if not selected.issubset(available) or type(max_pages) is not int or not 1 <= max_pages <= 3:
        raise ValueError("DOCUMENT_CATALOG_GROUP_OR_LIMIT")
    if not math.isfinite(deadline):
        raise ValueError("DOCUMENT_CATALOG_DEADLINE")
    blocked, last = set(), {}
    with (nullcontext(client) if client is not None else httpx.Client(trust_env=False)) as session:
        for group in available:
            if group in selected:
                yield from _pages(session, group, (anchors or {}).get(group) or (), deadline, guard, blocked, last,
                                  max_pages)
