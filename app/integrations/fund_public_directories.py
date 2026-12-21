"""公开动态目录。只读有限的索引元数据，绝不跟随文章、帖子或附件地址。"""

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from time import monotonic
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import httpx
from bs4 import BeautifulSoup

from app.integrations.fund_pilot_profiles import fund_sections
from app.services.direction_1d_protocol import ZONE

FUNDS = ("002112", "008888", "017437")
SOURCES = {
    **{code: f"https://fund.eastmoney.com/{code}.html" for code in (*FUNDS, "159995")},
    "headlines": "https://fund.eastmoney.com/a/cjjyw.html",
    "views": "https://fund.eastmoney.com/a/cjjgd.html",
    "finance": "https://finance.eastmoney.com/",
    "gov": "https://www.gov.cn/zhengce/zuixin/ZUIXINZHENGCE.json",
    "ndrc": "https://www.ndrc.gov.cn/xxgk/zcfb/tz/",
    "implementation": "https://www.ndrc.gov.cn/xwdt/xwfb/",
    "fed": "https://www.federalreserve.gov/feeds/press_all.xml",
}
MAX_BYTES = 1_000_000


def source_keys(code):
    if code not in FUNDS:
        raise ValueError("UNKNOWN_PILOT_FUND")
    return (code, *(("159995",) if code == "008888" else ()), "headlines", "views", "finance",
            *(("fed",) if code == "017437" else ("gov", "ndrc", "implementation")))


def _link(key, link):
    # 仅接受来源站的已知详情路径。去掉跟踪参数，不将任意外部链接交给后续取件。
    base = SOURCES[key]
    url = urlsplit(urljoin(base, link))
    if url.scheme not in {"https", "http"} or url.netloc != urlsplit(base).netloc:
        return None
    pattern = {
        "fed": r"/newsevents/pressreleases/[a-zA-Z0-9_-]+\.htm",
        "gov": r"/zhengce/(?:content/)?[0-9]{6}/content_[0-9]+\.htm",
        "ndrc": r"/xxgk/zcfb/tz/[0-9]{6}/t[0-9]{8}_[0-9]+\.html",
        "implementation": r"/xwdt/xwfb/[0-9]{6}/t[0-9]{8}_[0-9]+\.html",
    }.get(key, r"/a/[0-9]{14,22}\.html")
    if re.fullmatch(pattern, url.path):
        return f"https://{url.netloc}{url.path}"
    return None


def _html_rows(key, raw, sections=None):
    # 天天基金栏目使用 GB 编码，基金详情页则使用 UTF-8。
    try:
        html = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        html = raw.decode("gb18030")
    page = BeautifulSoup(html, "html.parser")
    title = page.title.get_text(strip=True) if page.title else ""
    if any(term in title for term in ("身份核实", "安全验证", "验证码", "登录验证")):
        raise PermissionError
    expected = {"views": "基金观点", "headlines": "基金要闻", "finance": "财经首页",
                "ndrc": "国家发展和改革委员会", "implementation": "新闻发布-国家发展和改革委员会"}.get(key, f"({key})")
    if expected not in title:
        raise ValueError("DIRECTORY_IDENTITY")
    if key.isdigit():
        if sections is not None:
            sections.update(fund_sections(key, page))
        for node in page.select("a[href] .newsTit"):
            anchor = node.find_parent("a")
            stamp = anchor.select_one(".newsData")
            # 基金页只给月日，文章号里的数字不能证明发布日期或时分。
            yield anchor["href"], node.get_text(strip=True), stamp.get_text(strip=True) if stamp else ""
        return
    for anchor in page.select("a[href]"):
        if key == "finance":
            yield anchor["href"], anchor.get_text(strip=True), ""
        elif (row := anchor.find_parent("li")) is not None:
            stamp = row.find("span", recursive=False)
            yield anchor["href"], anchor.get_text(strip=True), stamp.get_text(strip=True) if stamp else ""


def _rows(key, raw, sections=None):
    if key == "gov":
        for item in json.loads(raw):
            yield item["URL"], item["TITLE"], item["DOCRELPUBTIME"]
    elif key == "fed":
        if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
            raise ValueError("UNEXPECTED_XML")
        for item in ElementTree.fromstring(raw).findall("./channel/item"):
            yield item.findtext("link"), item.findtext("title"), item.findtext("pubDate")
    else:
        yield from _html_rows(key, raw, sections)


def _stamp(key, hint):
    if not hint or key.isdigit():
        return {}
    if key == "fed":
        value = parsedate_to_datetime(hint)
        if value.tzinfo is None:
            raise ValueError("FED_TIMEZONE")
        return {"published_at": value.astimezone(ZONE).isoformat()}
    if key in {"gov", "ndrc", "implementation"}:
        return {"published_date": datetime.strptime(hint.replace("/", "-"), "%Y-%m-%d").date().isoformat()}
    return {"published_at": datetime.strptime(hint, "%Y-%m-%d %H:%M").replace(tzinfo=ZONE).isoformat()}


def parse_directory(key, raw, sections=None):
    found = {}
    for href, title, hint in _rows(key, raw, sections):
        if not href or not title or not (url := _link(key, href)):
            continue
        label = " ".join(title.split())[:140]
        if not label or url in found:
            continue
        found[url] = {"url": url, "title_hint": label, "display_time": (hint or "")[:50],
                      **_stamp(key, hint)}
        if len(found) >= 120:
            break
    if not found and not (sections and any(sections.values())):
        raise ValueError("NO_RECOGNIZED_DIRECTORY_ROWS")
    return list(found.values())


def fetch_directory(client, key, deadline):
    """返回首页样本或可辨别的失败。绝不因拒访或空模板断言当天无事件。"""
    sections = {}
    result = fetch_sample(client, SOURCES[key], deadline, lambda raw: parse_directory(key, raw, sections))
    if sections and result.get("response_sha256"):
        result["sections"] = sections
    return result


def fetch_sample(client, url, deadline, parser):
    remaining = deadline - monotonic()
    if remaining <= 0:
        return {"status": "TIME_BUDGET", "rows": []}
    try:
        timeout = 8.0 if urlsplit(url).netloc == "home.treasury.gov" else 4.0
        headers = ({"Referer": "https://fundf10.eastmoney.com/"}
                   if urlsplit(url).netloc == "api.fund.eastmoney.com" else {})
        with client.stream("GET", url, headers=headers, timeout=min(timeout, remaining),
                           follow_redirects=False) as response:
            if response.status_code != 200:
                status = {401: "ACCESS_REQUIRED", 403: "ACCESS_REQUIRED", 429: "RATE_LIMITED"}
                return {"status": status.get(response.status_code, "HTTP_FAILURE"),
                        "http_status": response.status_code, "rows": []}
            data = bytearray()
            for chunk in response.iter_bytes(chunk_size=16384):
                if monotonic() >= deadline:
                    return {"status": "TIME_BUDGET", "rows": []}
                if len(data) + len(chunk) > MAX_BYTES:
                    return {"status": "RESPONSE_TOO_LARGE", "rows": []}
                data.extend(chunk)
        if any(term.encode() in data[:4096] for term in ("身份核实", "登录验证", "安全验证", "验证码验证")):
            raise PermissionError
        rows = parser(bytes(data))
        # 禁止把异常浮点数或无法编码的外部字符串带进跨批次版本库。
        json.dumps(rows, ensure_ascii=False, allow_nan=False).encode()
        return {"status": "SAMPLE" if rows else "NO_MATCH_IN_SAMPLE",
                "response_sha256": sha256(data).hexdigest(), "rows": rows}
    except PermissionError:
        return {"status": "ACCESS_REQUIRED", "rows": []}
    except httpx.HTTPError:
        return {"status": "NETWORK_FAILURE", "rows": []}
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, ArithmeticError,
            RecursionError, ElementTree.ParseError):
        return {"status": "FORMAT_CHANGED", "rows": []}
