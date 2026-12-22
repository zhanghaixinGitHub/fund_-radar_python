"""独立演练的支付宝公开条款。留存查询原文和日期，不进入预测、渠道工单或交易系统。"""

import json
import re
from datetime import date, datetime, timedelta
from hashlib import sha256
from html import unescape
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from app.services.daily_shared_inputs import check_object_path
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_008888_account import CODE, CONFIRMED_PLATFORM, trade_gaps
from app.services.fund_008888_rehearsal_account import reference_terms
from app.services.fund_008888_sandbox_identity import bound, require
from app.services.fund_daily_evidence import _original_path, _raw_bytes
from app.services.fund_exposure_common import now, read, save
from app.services.fund_f03_preparation import scope_of
from app.services.simulation_recovery import check_storage

NAME = "华夏国证半导体芯片ETF联接C"
AGENT = "蚂蚁（杭州）基金销售有限公司"
URLS = {
    "sales": "https://www.chinaamc.com/fund/008888/xiaoshouwangdian.shtml",
    "calendar": "https://www.chinaamc.com/ProductForWeb/getCalendar?searchName=008888",
    "ant": "https://render.alipay.com/p/c/18drvdmrbn9c",
}
HELP = {
    "fee_help": "https://cshall.alipay.com/lab/help_detail.htm?catId=238031&help_id=568934",
    "platform_help": "https://cshall.alipay.com/lab/help_detail.htm?catId=238031&help_id=574475",
    "manager_help": "https://fund.chinaamc.com/bangzhu/jiaoyi/shuhui/?type=new",
}
MAX_SIZE = 1_000_000


def _context(batch, state):
    state = bound(batch, state)
    scope = scope_of(state)
    start = datetime.fromisoformat(state["created_at"])
    end = min(start + timedelta(minutes=30), datetime.fromisoformat(state["window"]["deadline_at"]))
    require(start.astimezone(ZONE).date().isoformat() == scope.cutoff[:10]
            and state["formal"] is False and state["published"] is False, "TERMS_BATCH")
    root = batch / "public-terms"
    check_object_path(batch, batch / "supplement-funds", batch / "supplement-funds/008888.json",
                      root, root / "receipt.json", *(root / (key + ".html") for key in URLS))
    return root, scope, start, end


def _prospectus(batch, scope):
    terms = reference_terms(batch, scope.cutoff)
    if not terms:
        return None, None
    ledger = read(batch / "supplement-funds/008888.json")
    require(ledger["job_id"] == scope.batch_id and ledger["window"] == read(batch / "run.json")["window"],
            "TERMS_LEDGER")
    base, = [r for r in ledger["items"] if r["field"] == "discovery_basics"]
    source, = [s for s in base["public_sources"] if s.get("article_id") == terms["source"]]
    body = json.loads(_raw_bytes(*_original_path(source)))["data"]
    text = re.sub(r"\s+", "", body["notice_content"]).replace("＋", "+")
    require(digest(base) == terms["version"] and source["kind"] == "ANNOUNCEMENT"
            and source["published_date"] == terms["published_date"] == body["notice_date"][:10]
            and datetime.fromisoformat(source["available_at"]) <= datetime.fromisoformat(scope.cutoff)
            and body["art_code"] == terms["source"] and body["notice_title"] == source["title"]
            and any(s["stock"] == CODE and s["short_name"] == NAME for s in body["security"])
            and "投资者在申购C类基金份额时不收取申购费。" in text
            and "持有期限<7天1.50%持有期限≥7天0.00%" in text
            and "正常情况下，本基金登记机构在T+1日（包括该日）内对该交易的有效性进行确认" in text
            and "投资者赎回申请生效后，基金管理人将在T+7日" in text
            and "以各代销机构的规定为准" in text, "TERMS_PROSPECTUS")
    return terms, dict(id="prospectus", article_id=terms["source"], sha256=source["raw_sha256"],
                       published_date=source["published_date"], received_at=source["available_at"],
                       url=source["url"], params=source["params"], ledger="supplement-funds/008888.json")


def _parse(key, raw, received):
    html = raw.decode("gb18030" if key in {"sales", "fee_help", "platform_help"} else "utf-8")
    if key in {"fee_help", "platform_help"}:
        # 支付宝服务大厅将公开帮助正文放在转义的 content 字段中，不执行脚本或访问账户。
        content, = re.findall(r"content: '(.*?)'\s*,?\s*$", html, re.M)
        html = unescape(content)
    doc = BeautifulSoup(html, "html.parser")
    text = "".join(doc.stripped_strings)
    if key == "fee_help":
        require("登录支付宝客户端" in text and "基金详情页" in text
                and "【交易规则】即可查看基金相关费率" in text, "TERMS_FEE_HELP")
        return dict(scope="INSTRUCTIONS_ONLY", location="登录支付宝，进入对应基金详情页的交易规则查看费率。")
    if key == "platform_help":
        require("蚂蚁财富是一站式理财服务平台，支付宝是第三方支付平台。" in text, "TERMS_PLATFORM_HELP")
        return dict(scope="PLATFORM_ONLY", role="支付宝提供支付服务，蚂蚁财富是理财服务平台。")
    if key == "manager_help":
        require("其他普通股票型、混合型、指数型基金赎回款在T+3划出" in text
                and "还有的基金赎回款划出时间特殊" in text
                and "赎回确认日减去申购或转入的确认日对应持有天数就是持有期" in text, "TERMS_MANAGER_HELP")
        return dict(scope="GENERAL_GUIDE_ONLY", transfer="华夏对普通指数基金通常列T+3划出，特殊产品另计。",
                    holding="申购或转入的份额按赎回确认日与取得确认日之差算持有期。", channel_arrival=None)
    if key == "sales":
        code = doc.select_one("#codetext")
        status, = [n.parent.get_text(strip=True) for n in doc.find_all("div", class_="st")
                   if n.get_text(strip=True) == "交易状态"]
        require(code and code.get_text(strip=True) == "（基金代码：008888）"
                and doc.title and doc.title.get_text().startswith(NAME)
                and status in {"交易状态开放申购", "交易状态暂停申购", "交易状态限制申购"}, "TERMS_SALES")
        institutions = [n.get_text(strip=True) for n in doc.select(".middle-cont .item")]
        return dict(listed=AGENT in institutions, subscription=status.removeprefix("交易状态"))
    if key == "ant":
        require(AGENT in text and "支付宝App" in text and "风险不匹配" in text
                and "需主动对风险进行确认后方可继续" in text, "TERMS_ANT")
        return dict(scope="GENERAL_RISK_NOTICE", individual_terms=False)
    rows = [[cell.get_text(strip=True) for cell in tr.find_all(["td", "th"], recursive=False)]
            for tr in doc.find_all("tr")]
    day, = re.findall(r"更新日期[:：](\d{4}-\d\d-\d\d)", text)
    require(date.fromisoformat(day) <= received.date() and any(row[:4] == [
        "产品份额代码", "产品份额简称", "申购-当日可否交易", "赎回-当日可否交易"]
        and len(row) == 8 and row[-1] == "限制-当日可否交易" for row in rows), "TERMS_CALENDAR")
    row, = [row for row in rows if row and row[0] == CODE]
    require(len(row) == 8 and row[1] == NAME and all(row[2:4]), "TERMS_CALENDAR_ROW")
    return dict(updated=day, same_day=day == received.date().isoformat(), subscription=row[2],
                redemption=row[3], restrictions=row[7])


def _fetch(client, key):
    try:
        with client.stream("GET", (URLS | HELP)[key]) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").lower().startswith("text/html"):
                return None
            buf = bytearray()
            for chunk in response.iter_bytes():
                if len(chunk) + len(buf) > MAX_SIZE:
                    return None
                buf.extend(chunk)
            return bytes(buf)
    except httpx.HTTPError:
        return None


def _evidence(root, receipts, start, end, urls):
    require([item["id"] for item in receipts] == list(urls), "TERMS_ORDER")
    for item in receipts:
        key = item["id"]
        at = datetime.fromisoformat(item["received_at"])
        require(start <= at < end and at <= now() and item["url"] == urls[key], "TERMS_RECEIPT")
        start = at
        path = root / (key + ".html")
        if item["sha256"] is None:
            require(not path.exists(), "TERMS_UNEXPECTED")
            yield dict(item, status="UNAVAILABLE")
            continue
        raw = path.read_bytes()
        require(0 < len(raw) <= MAX_SIZE and sha256(raw).hexdigest() == item["sha256"], "TERMS_ORIGINAL")
        yield dict(item, status="OBSERVED", file=path.name, facts=_parse(key, raw, at.astimezone(ZONE)))


def _report(scope, terms, prospectus, observations):
    facts = {s["id"]: s["facts"] for s in observations if s["status"] == "OBSERVED"}
    sales = facts.get("sales", {})
    calendar = facts.get("calendar", {})
    evidence = observations + ([prospectus] if prospectus else [])
    available = list(facts) + (["prospectus"] if prospectus else [])

    def check(result, *sources):
        refs = [k for k in sources if k in available]
        return dict(status="REFERENCE_ONLY" if refs else "PENDING", result=result, sources=refs)

    purchase = "华夏销售页显示" + sales["subscription"] + "。" if sales else ""
    if "ant" in facts:
        purchase += "蚂蚁基金提示，风险不匹配时继续购买须主动确认。"
    redeem = ""
    if calendar:
        timing = "当日管理人信息" if calendar["same_day"] else "历史资料，不能推断今日状态"
        redeem = f"华夏开放表更新于{calendar['updated']}，赎回栏为“{calendar['redemption']}”。{timing}。"
    details = terms or {}
    settlement = ("正常情况下，交易时间内受理的有效申请在T+1日内确认。"
                  + details["settlement"] + "巨额赎回、系统故障等情形可能顺延。") if terms else "划款与到账均待核。"
    checks = dict(
        subscription=check(purchase + "未核支付宝当时能否申购。", "sales", "ant"),
        redemption=check(redeem + "未核支付宝当时能否赎回。", "calendar"),
        limits=check(details.get("limits", "") + "未核支付宝单笔、单日上限、最低金额和保留份额。", "prospectus"),
        settlement=check(settlement, "prospectus"),
        fees=check(details.get("fees", "") + "支付宝各批持有期及实收费用待核。", "prospectus"),
    )
    # 无一份属于个人同渠道办理凭据，不能把公开页面登记为渠道原件。
    candidate = dict(channel=CONFIRMED_PLATFORM, share_class="C", fund_code=CODE, checks=checks,
                     checked_at=observations[-1]["received_at"])
    missing = trade_gaps(candidate, {}, datetime.fromisoformat(scope.cutoff), lambda *_: False)
    return dict(verified=not missing, reference_available=bool(terms), platform=CONFIRMED_PLATFORM,
                platform_source="USER_CONFIRMED", sales_institution=None,
                listed_sales_institution=AGENT if sales.get("listed") else None,
                note="销售名单只能证明有代销资格，不能确认本人的销售机构或下单条件。",
                checked_at=candidate["checked_at"], fund_code=CODE, share_class="C", checks=checks,
                missing=missing, evidence=evidence, formal=False, execution_approved=False, advice_only=True,
                prediction_input=False, batch_binding=digest(scope.keys()))


def verify(batch, state):
    """仅重读本批，核对来源、日期、原文和五项缺口。"""
    batch = Path(batch)
    root, scope, start, end = _context(batch, state)
    receipt = read(root / "receipt.json")
    require(receipt["binding"] == digest(scope.keys()), "TERMS_SCOPE")
    observed = list(_evidence(root, receipt["requests"], start, end, URLS))
    report = _report(scope, *_prospectus(batch, scope), observed)
    require(report == receipt["report"], "TERMS_REPORT")
    from app.services.fund_008888_sandbox_trade import readback_if_staged

    rows = read(batch / "supplement-funds/008888.json")["items"]
    actual = readback_if_staged(batch, state, rows)
    if actual:
        row, = [r for r in rows if r["field"] == "advice_conditions"]
        report.update(verified=actual["verified"], checks=actual["checks"], reference_available=True,
                      missing=[], account_version=actual["version"], checked_at=row["attempted_at"],
                      channel_sources=row["public_sources"], note="已核本人当轮支付宝原件，未授权下单。")
    return report


def _download(root, urls, start, end, guard):
    guard()
    require(start <= now() < end, "TERMS_WINDOW")
    requests = []
    check_storage()
    root.mkdir(exist_ok=False)
    with httpx.Client(timeout=httpx.Timeout(10, connect=4), follow_redirects=False) as client:
        for key, url in urls.items():
            guard()
            require(start <= now() < end, "TERMS_WINDOW")
            raw = _fetch(client, key)
            received = now()
            require(start <= received < end, "TERMS_WINDOW")
            if raw:
                try:
                    _parse(key, raw, received)
                except ValueError:
                    raw = None
            if raw:
                with (root / (key + ".html")).open("xb") as stream:
                    stream.write(raw)
            requests.append(dict(id=key, url=url, received_at=received.isoformat(),
                                 sha256=sha256(raw).hexdigest() if raw else None))
    guard()
    return requests


def collect(batch, state, *, guard):
    """仅访问三个公开地址。本批已经留存时不再联网。"""
    batch = Path(batch)
    root, scope, start, end = _context(batch, state)
    if (root / "receipt.json").is_file():
        return verify(batch, state)
    terms, prospectus = _prospectus(batch, scope)
    requests = _download(root, URLS, start, end, guard)
    observed = list(_evidence(root, requests, start, end, URLS))
    report = _report(scope, terms, prospectus, observed)
    check_storage()
    save(root / "receipt.json", dict(binding=digest(scope.keys()), requests=requests, report=report),
         share_materials=False)
    return verify(batch, state)


def _help_path(batch):
    root = batch / "public-help"
    check_object_path(batch, root, root / "receipt.json", *(root / (k + ".html") for k in HELP))
    return root


def collect_help(batch, state, *, guard):
    """单独收取不涉及个人信息的办理说明。既有条款回执不变。"""
    batch = Path(batch)
    _, scope, start, end = _context(batch, state)
    root = _help_path(batch)
    if not (root / "receipt.json").is_file():
        verify(batch, state)
        requests = _download(root, HELP, start, end, guard)
        check_storage()
        save(root / "receipt.json", dict(binding=digest(scope.keys()), requests=requests), share_materials=False)
    return public_review(batch, state)


def public_review(batch, state):
    """五项可复核的基金通则与具体办理条件分列。没有渠道实况时不生成正式签收输入。"""
    batch = Path(batch)
    report = verify(batch, state)
    _, scope, start, end = _context(batch, state)
    root = _help_path(batch)
    extra = []
    if (root / "receipt.json").exists():
        receipt = read(root / "receipt.json")
        require(receipt["binding"] == digest(scope.keys()), "TERMS_HELP_SCOPE")
        extra = list(_evidence(root, receipt["requests"], start, end, HELP))
    checks = report["checks"]
    if report["reference_available"] and not report["verified"]:
        base, = [r for r in read(batch / "supplement-funds/008888.json")["items"]
                 if r["field"] == "discovery_basics"]
        ref, = [r for r in report["evidence"] if r["id"] == "prospectus"]
        src, = [r for r in base["public_sources"] if r["raw_sha256"] == ref["sha256"]]
        raw = json.loads(_raw_bytes(*_original_path(src)))["data"]["notice_content"]
        text = re.sub(r"\s+", "", raw)
        require(all(part in text for part in (
            "本基金已自2020年6月8日起开始办理日常申购、赎回业务",
            "具体办理时间为上海证券交易所、深圳证券交易所的正常交易日的交易时间",
            "公告暂停申购、赎回时除外", "销售机构对申购、赎回申请的受理并不代表该申请一定成功",
            "投资者通过其他代销机构办理本基金A类、C类基金份额的申购及赎回业务时",
            "设定单一投资者申购金额上限或基金单日净申购比例上限、拒绝大额申购",
            "C类基金份额的销售服务费按前一日C类基金资产净值的0.30%年费率计提",
        )), "TERMS_PUBLIC_RULES")
        for field in ("subscription", "redemption"):
            checks[field]["sources"].append("prospectus")
            checks[field]["result"] = ("基金自2020年6月8日起办理日常申赎，通常按沪深交易时间，"
                                       "公告暂停时除外。受理后仍需确认。" + checks[field]["result"])
            checks[field]["status"] = "REFERENCE_ONLY"
        checks["limits"]["result"] += "管理人可按公告限购或拒绝大额申购。"
        checks["fees"]["result"] += "C类销售服务费按年率0.30%从基金资产计提。"
    return dict(checks=checks, evidence=report["evidence"] + extra, platform=report["platform"],
                listed_sales_institution=report["listed_sales_institution"], sales_institution=None,
                missing=report["missing"], execution_approved=False, stage_ready=report["verified"], formal=False,
                channel_sources=report.get("channel_sources", []),
                reference_available=report["reference_available"], batch_binding=report["batch_binding"])
