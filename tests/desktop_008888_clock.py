"""008888 桌面隔离演练专用。只向前模拟下一次派发，不改系统时间、首收、来源授权和真实限频。"""

import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ZONE = timezone(timedelta(hours=8))
PROJECT = Path(__file__).resolve().parents[1]


def wall():
    return datetime.now(ZONE)


def check(ok, label):
    if not ok:
        raise ValueError("FORWARD_" + label)


def offset(anchor, dispatch):
    check(anchor.utcoffset() == dispatch.utcoffset() == timedelta(hours=8)
          and ((dispatch.date() == anchor.date() + timedelta(days=1) and anchor.hour >= 17)
               or (dispatch.date() == anchor.date() and anchor.hour == 0 and remaining(dispatch, anchor) >= 120))
          and (dispatch.hour, dispatch.minute) == (0, 32), "WINDOW")
    return dispatch - anchor


def next_dispatch(anchor):
    """以真实预检时刻确定下一场。跨过零点后仍指向同一个 00:30 截点。"""
    dispatch = anchor.replace(hour=0, minute=32, second=42, microsecond=32000)
    if anchor.hour >= 17:
        dispatch += timedelta(days=1)
    offset(anchor, dispatch)
    return dispatch


def admit(report, anchor, dispatch):
    """不模拟或提前采集首份行情。等后台取得十四份当日的真正原件。"""
    offset(anchor, dispatch)
    quotes = report.get("quotes") or {}
    check(report.get("fund_code") == "008888" and report.get("formal") is False
          and report.get("calendar") == "TRADING_DAY" and report.get("status") == "PENDING_CUTOFF"
          and report.get("blockers") == []
          # 净值晚披露不等于越权。是否可继续由同一套正式业务规则判断，不代填价格或分红。
          and set(report.get("gaps", [])) <= {"DIVIDEND_COVERAGE_UNVERIFIED", "NAV_MISSING"}
          and report["cutoff"] == dispatch.replace(minute=30, second=0, microsecond=0).isoformat()
          and quotes.get("trade_date") == str(dispatch.date() - timedelta(days=1))
          and quotes.get("status") == "FIRST_RECEIPTS"
          and not quotes.get("missing") and len(set(quotes["expected"])) == 14
          and set(quotes["expected"]) == set(quotes["receipts"]), "FIRST_RECEIPTS")


def check_live(projection, prices, here, audit):
    """逐项核对真实首收、模拟查变和实际网络记录，禁止把截点以前的资料处理成当批查变。"""
    anchor = datetime.fromisoformat(projection["wall_anchor"])
    dispatch = datetime.fromisoformat(projection["dispatch"])
    quotes = projection["preflight"]["quotes"]
    daytime = projection.get("mode") == "TODAY_DISPATCH"
    shift = timedelta() if daytime else offset(anchor, dispatch)
    first_open = (datetime.fromisoformat(quotes["opens_at"]) if daytime else
                  (dispatch - timedelta(days=1)).replace(hour=17, minute=0, second=0, microsecond=0))
    if daytime:
        deadline = datetime.fromisoformat(quotes["first_cutoff"])
        check(anchor.date() == dispatch.date() and first_open.date().isoformat() == quotes["trade_date"]
              and first_open < deadline <= anchor and projection["shift_seconds"] == 0, "TODAY_WINDOW")
    rows = prices["rows"]
    check(prices["verified"] and len(rows) == 14
          and {row["field"] for row in rows} == {"CLOSE:" + code for code in quotes["expected"]}, "ROWS")
    for row in rows:
        first = datetime.fromisoformat(row["received_at"])
        checked = datetime.fromisoformat(row["observed_at"]) - shift
        check(row["required_date"] == quotes["trade_date"] and not row.get("replay")
              and first_open <= first <= anchor and (not daytime or first < deadline)
              and anchor <= checked <= wall(), "OBSERVATION")
    wire = [json.loads(line) for line in (here / "wire.jsonl").read_text("utf8").splitlines()]
    counts = Counter(event["host"] for event in wire if event["status"] == 200)
    if daytime:
        check(all(anchor <= datetime.fromisoformat(event["start"]) <= datetime.fromisoformat(event["end"]) <= wall()
                  for event in wire) and counts["eid.csrc.gov.cn"] >= 6, "TODAY_HTTP")
    check(counts["www.csindex.com.cn"] >= 2 and counts["hq.cnindex.com.cn"] >= 1
          and counts["www.szse.cn"] >= 1 and audit["requests-initialize"]["sent"].get("daily", 0) >= 10
          and sum(v for host, v in counts.items() if host == "tushare.pro" or host.endswith(".tushare.pro")) >= 10,
          "WIRE")


def match_firsts(projection, prices, root):
    """查变必须指向预检实际读到的同一份首收，不能只比日期与数量。"""
    from app.services.direction_1d_protocol import digest
    from app.services.fund_evidence_index import hashed
    from app.services.fund_exposure_common import read

    receipts = projection["preflight"]["quotes"]["receipts"]
    for row in prices["rows"]:
        symbol = row["field"].removeprefix("CLOSE:")
        path = root / (hashed(row["check"]) + ".check")
        check(path.resolve() == path, "ORIGIN_PATH")
        record = read(path)
        check(digest(record) == row["check"] and record["original_receipt"] == receipts[symbol]
              and record["received_at"] == row["received_at"] and record["observed_at"] == row["observed_at"],
              "ORIGIN_CHANGED")


def remaining(dispatch, current):
    # 模拟时刻是派发日 00:32:42。真实 00:20 前结束，避免跨入原任务提前唤醒的区间。
    limit = dispatch.replace(minute=20, second=0, microsecond=0)
    return (limit - current).total_seconds()


def bind(anchor, dispatch):
    """只替换隔离 Python 进程的业务时钟。HTTP 访问、共享配额、拒绝冷却、耗时仍按真实时间。"""
    from app.services import fund_008888_eid as eid
    from app.services import fund_008888_free_close as free
    from app.services import fund_exposure_common as common

    shift = offset(anchor, dispatch)

    class Clock:
        @staticmethod
        def now(zone):
            return datetime.now(zone) + shift

    common.datetime = Clock
    free.now = wall
    fetch, request, notices = free.download, eid._request, eid.check_dividends

    def public_quote(*args, **kwargs):
        raw, seen, parsed = fetch(*args, **kwargs)
        return raw, seen + shift, parsed

    def disclosure(*args, **kwargs):
        with patch.object(eid, "now", wall):
            raw, status, seen = request(*args, **kwargs)
        return raw, status, seen + shift

    def check_to_real_day(pages, through):
        return notices(pages, min(through, wall().date()))

    free.download, eid._request, eid.check_dividends = public_quote, disclosure, check_to_real_day
    return shift


def check_scratch(here, target):
    work = here.parent
    check(here.resolve() == here and here.name == "03-python" and work.parent == PROJECT / ".test-tmp"
          and work.drive.upper() == "D:" and (work / ".trial-root").read_text("utf8") == "008888 isolated"
          and os.environ["CODEX_HOME"] == str(work / "home") and os.environ["ISOLATED_IMPORT"] == str(PROJECT)
          and target in [PROJECT / "app/services" / ("fund_008888_desktop_" + s + ".py")
                         for s in ("start", "business")] and target.resolve() == target, "CHILD")


def child(target, argv):
    here = Path.cwd()
    check_scratch(here, target)
    sys.path.insert(0, str(PROJECT))
    from app.services import fund_008888_desktop_start as start

    launch = json.loads((here.parent / "projection.json").read_text("utf8"))
    anchor = datetime.fromisoformat(launch["wall_anchor"])
    dispatch = datetime.fromisoformat(os.environ["SIMULATED_DISPATCH"])
    daytime = launch.get("mode") == "TODAY_DISPATCH"
    check(dispatch.isoformat() == launch["dispatch"] and launch["trial"] == os.environ["FUND_TRIAL"]
          and anchor <= wall() < anchor + timedelta(hours=2), "TIME")
    if daytime:
        check(launch["shift_seconds"] == 0 and dispatch.date() == anchor.date() == wall().date()
              and dispatch <= anchor and dispatch.hour == 0, "TODAY_TIME")
    else:
        check(remaining(dispatch, wall()) > 0, "TIME")
        shift = bind(anchor, dispatch)
        start.DAY = dispatch.date()
        start.time = SimpleNamespace(time=lambda: time.time() + shift.total_seconds(),
                                     perf_counter=time.perf_counter, sleep=time.sleep)
    if target.stem == "fund_008888_desktop_start":
        execute = start.main
    else:
        from app.services.fund_008888_desktop_business import main as execute

    # 只记来源域名、状态及真实时钟，不记录带参数的 URL、请求头、个人信息或回包。
    import httpx

    original = httpx.HTTPTransport.handle_request

    def send(client, req):
        at = wall()
        check(at.date() == anchor.date() if daytime else remaining(dispatch, at) > 0, "STOP_BEFORE_ORIGINAL")
        status = None
        try:
            response = original(client, req)
            status = response.status_code
            return response
        finally:
            item = dict(host=req.url.host, status=status, start=at.isoformat(), end=wall().isoformat())
            with (here / "wire.jsonl").open("a", encoding="utf8") as out:
                out.write(json.dumps(item) + "\n")

    with patch.object(httpx.HTTPTransport, "handle_request", send):
        return execute(argv)


if __name__ == "__main__":
    raise SystemExit(child(Path(sys.argv[1]), sys.argv[2:]))
