"""天天基金动态栏目。只读选定字段，不执行页面脚本，不保留社区作者和原帖。"""

import json
import re
from collections import Counter
from datetime import date, datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from app.services.direction_1d_protocol import ZONE

TOPICS = {
    "002112": ("德邦鑫星", "通信网", "光通信", "光模块", "算力", "光器件", "光互连", "数据中心", "通信设备"),
    "008888": ("国证芯片", "半导体", "芯片", "集成电路", "晶圆", "光刻", "存储器", "封测", "先进制程"),
    "017437": (
        "纳斯达克",
        "纳指",
        "美股",
        "美元",
        "人民币",
        "美联储",
        "美债",
        "美国科技",
        "AI",
        "算力",
        "FOMC",
        "monetary policy",
        "interest rate",
        "discount rate",
        "Federal Open Market Committee",
    ),
}


def topics(code, text):
    return [
        t
        for t in TOPICS[code]
        if (re.search(r"(?<![a-z])ai(?![a-z])", text, re.I) if t == "AI" else t.casefold() in text.casefold())
    ]


def discussion(page, code, board):
    """只汇总同版块样本。页面上的更新时间和文章编号均不能证明首发时间。"""
    seen, removed, counts, terms = set(), Counter(), Counter(), Counter()
    for link in page.select("a[href]"):
        url = urlsplit(link["href"])
        if url.netloc == "guba.eastmoney.com" and (m := re.fullmatch(r"/news,([\w.]+),(\d+)\.html", url.path)):
            if m[1].lower() != board.lower():
                removed["other_board"] += 1
                continue
            channel, key = ("基金吧" if board.startswith("of") else "股吧"), m[2]
        elif url.netloc == "caifuhao.eastmoney.com" and re.fullmatch(r"/news/\d+", url.path):
            channel, key = "财富号", url.path
        else:
            continue
        title = (link.get("title") or link.get_text(strip=True))[:250]
        if not title or key in seen or title in seen:
            removed["duplicate_or_empty"] += 1
            continue
        seen.update((key, title))
        matches = topics(code, title)
        if re.search(r"开奖|送礼|活动|参与有奖|好礼|抽奖|领券|红包|推广|扫码|加群|开户链接", title):
            removed["promotion"] += 1
        elif any(n not in (board.removeprefix("of"), code) for n in re.findall(r"(?<!\d)\d{6}(?!\d)", title)) or (
            channel == "财富号" and not matches and code not in title
        ):
            removed["unrelated"] += 1
        else:
            counts[channel] += 1
            terms.update(matches)
    if not (counts or removed):
        return []
    return [
        {
            "board": board,
            "counts": dict(counts),
            "filtered": dict(removed),
            "topics": dict(terms),
            "publication": "UNKNOWN",
            "author_verified": False,
            "heat": "NO_COMPARABLE_BASELINE",
        }
    ]


def fund_sections(code, page):
    notices = {}
    for link in page.select("a[href]"):
        url = urlsplit(link["href"])
        match = re.fullmatch(rf"/gonggao/{code},(AN\d{{12,24}})\.html", url.path)
        if url.netloc != "fund.eastmoney.com" or not match:
            continue
        label, stamp = link.select_one(".newsTit"), link.select_one(".newsData")
        title = (link.get("title") or (label or link).get_text(strip=True))[:140]
        notices[match[1]] = {
            "article_id": match[1],
            "fund": code,
            "title_hint": title,
            "display_time": stamp.get_text(strip=True)[:16] if stamp else "",
            "url": "https://fund.eastmoney.com" + url.path,
        }
    tracking = []
    for table in page.select("table"):
        text = table.get_text(strip=True)
        if m := re.search(r"跟踪标的[：:](.{1,50}?)\s*\|年化跟踪误差[：:]([\d.]+%)", text):
            tracking.append({"benchmark_hint": m[1], "annual_tracking_error": m[2]})
            break
    return {
        "fund_notices": list(notices.values())[:15],
        "tracking": tracking,
        "community": discussion(page, "008888" if code == "159995" else code, "of" + code),
    }


def fund_series(raw, code, cutoff):
    # 只解码 JSON 字面量。忽略推荐基金、图片、脚本及未经定义的变量。
    source = raw.decode("utf-8-sig")

    def value(name):
        found = re.search(r"\bvar\s+" + name + r"\s*=\s*", source)
        if found:
            return json.JSONDecoder().raw_decode(source, found.end())[0]
        return None

    if value("fS_code") != code:
        raise ValueError("FUND_SERIES_IDENTITY")
    rows = []
    for name in ("Data_holderStructure", "Data_assetAllocation", "Data_buySedemption", "Data_fluctuationScale"):
        table = value(name) or {}
        for i, stamp in enumerate(table.get("categories", [])):
            if date.fromisoformat(stamp) >= cutoff.date():
                continue
            series = table["series"]
            if name == "Data_fluctuationScale":
                fields = {"规模(亿元)": series[i]["y"], "环比": series[i].get("mom")}
            else:
                fields = {s["name"]: s["data"][i] for s in series}
            if fields:
                rows.append({"series": name, "period_end": stamp, "values": fields})

    def day(ms):
        return datetime.fromtimestamp(ms / 1000, ZONE).date()

    accumulated = {ms: v for ms, v in (value("Data_ACWorthTrend") or [])[-40:]}
    for name in ("Data_netWorthTrend", "Data_rateInSimilarType"):
        for item in (value(name) or [])[-30:]:
            stamp = day(item["x"])
            if stamp >= cutoff.date():
                continue
            if name == "Data_netWorthTrend" and (not isinstance(item["y"], (int, float)) or item["y"] <= 0):
                raise ValueError("INVALID_SERIES_NAV")
            fields = (
                {
                    "unit_nav": item["y"],
                    "cumulative_nav": accumulated.get(item["x"]),
                    "distribution_hint": (item.get("unitMoney") or "")[:80],
                }
                if name == "Data_netWorthTrend"
                else {"rank": item["y"], "peer_count": item["sc"]}
            )
            rows.append({"series": name, "as_of": str(stamp), **fields})
    return rows


def fund_tables(raw, code, kind):
    page = BeautifulSoup(raw.decode("utf-8-sig"), "html.parser")
    if not page.title or f"({code})" not in page.title.text:
        raise ValueError("FUND_TABLE_IDENTITY")
    selectors = {
        "jjfl": ("申购状态", "申购起点", "最小赎回份额", "买入确认日", "管理费率", "适用期限", "适用金额"),
        "jjjl": ("起始期", "起始日期", "任职日期"),
        "fhsp": ("年份",),
        "jjpj": ("评级日期",),
        "jbgk": ("基金全称",),
    }
    result = []
    for table in page.select("table"):
        lines = [
            [col.get_text(" ", strip=True)[:100] for col in row.select("th,td")] for row in table.select("tr")[:15]
        ]
        if not lines or not lines[0] or lines[0][0] not in selectors[kind]:
            continue
        if kind == "jjpj" and not table.select("td"):
            continue
        if kind == "jbgk":
            lines = [
                [t.get_text(strip=True), t.find_next_sibling("td").get_text(strip=True)[:120]]
                for t in table.select("th")
                if t.find_next_sibling("td")
                and t.get_text(strip=True)
                in ("基金全称", "基金简称", "基金类型", "成立日期/规模", "基金管理人", "业绩比较基准", "跟踪标的")
            ]
        result.append({"fund": code, "table": kind, "rows": lines})
    return result
