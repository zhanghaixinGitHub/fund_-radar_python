"""F01 公开页小样本及权限核查。仅重演人工查看的两日美元列，不调用行情接口。"""

import json
from datetime import date
from hashlib import sha256

from app.commands.fund_daily_f01_overseas import BASE, DISCOVERY, INPUTS, _check, _fx_value, _instant, _load
from app.integrations.fund_pilot_markets import FX, PRICE
from app.services.direction_1d_protocol import ZONE, canonical, digest
from app.services.fund_exposure_common import now
from app.services.prediction_trial_v2 import storage_check

REGISTRY_SHA = "97652afa529fd120f798013868f8175ed4e90645d5cbaa959faae07c53951861"
DAYS = ("2026-12-15", "2026-12-14")
# 仅抄录外汇局公开动态表的日期和美元列，时间为查看工具的起止时间，不是网站首次发布时间。
PUBLIC = {
    "source": "国家外汇管理局网站",
    "url": "https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do",
    "units_url": "https://www.safe.gov.cn/safe/rmbhlzjj/index.html",
    "terms": "https://www.safe.gov.cn/safe/flsm/index.html",
    "mode": "MANUAL_PUBLIC_TABLE", "started_at": "2026-12-16T16:55:54+08:00",
    "observed_at": "2026-12-16T16:55:58+08:00", "published_at": None,
    "columns": ["日期", "美元"], "usd_units": 100, "unit": "CNY per 100 USD",
    "selected": [["2026-12-15", "670.66"], ["2026-12-14", "670.57"]],
    "page_count": 1, "range_attempt": "公开查询工具未能打开指定区间。只读公布列表核对所需两行。",
}


def compare(table, prior, cutoff):
    start, seen = _instant(table["started_at"]), _instant(table["observed_at"])
    _check(start <= seen and seen > _instant(cutoff), "F01_OBSERVATION_ORDER")
    _check(table["columns"] == ["日期", "美元"] and table["usd_units"] == 100
           and table["unit"] == "CNY per 100 USD", "F01_FX_HEADER")
    _check(prior["url"] == FX and prior["status"] == "SAMPLE", "F01_WRONG_SOURCE")
    _check([r[0] for r in table["selected"]] == list(DAYS), "F01_SAMPLE_DATES")
    results = []
    for day, value in table["selected"]:
        _check(date.fromisoformat(day) <= seen.astimezone(ZONE).date(), "F01_FUTURE_DATE")
        rows = [r for r in prior["rows"] if r["trade_date"] == day]
        _check(len(rows) <= 1, "F01_DUPLICATE_FX")
        normalized = _fx_value("USD/CNY", value, table["usd_units"])
        status = "MISSING_PRIOR"
        if rows:
            observed = _fx_value("USD/CNY", rows[0]["usd_cny"], 1)
            status = "MATCH" if normalized == observed else "CONFLICT"
        results.append({"day": day, "cny_per_usd": str(normalized), "comparison": status})
    return results


def review():
    path = BASE / "source-probe-161946.json"
    _check(path == path.resolve() and 0 < path.stat().st_size < 100_000)
    raw = path.read_bytes()
    _check(sha256(raw).hexdigest() == REGISTRY_SHA)
    registry = json.loads(raw)
    discovery = _load(DISCOVERY, INPUTS[DISCOVERY])
    _check(discovery["fund_code"] == "017437" and not discovery["evidence_eligible"])
    prior = discovery["details"]["samples"]["fx"]
    checks = compare(PUBLIC, prior, discovery["cutoff"])
    return {
        "fund_code": "017437", "historical_cutoff": discovery["cutoff"], "production_accepted": 0,
        "public_table": PUBLIC, "selected_fields_sha256": digest(PUBLIC), "comparison": checks,
        "prior": {"source": FX, "observed_at": prior["observed_at"], "reported_sha256": prior["response_sha256"],
                  "directory_sha256": INPUTS[DISCOVERY], "unit": "CNY per USD", "original_verified": False},
        "registry": {"observed_at": registry["observed_at"], "sha256": REGISTRY_SHA,
                     "tushare_apis": registry["registry"]["apis"]},
        "automatic_endpoint_requests": 0,
        "restrictions": [
            {"source": FX, "fields": ["USD/CNY"], "status": "WRITTEN_AUTHORIZATION_UNVERIFIED",
             "terms": "https://www.chinamoney.com.cn/chinese/legaldeclaration/",
             "basis": "中国货币网版权条款对电子抓取要求书面授权。已接入的查询地址不能证明获得授权。",
             "retry": "确认授权涵盖查询、留存、使用目的、频率及有效期后，按核定范围复验。"},
            {"source": PRICE, "fields": ["NDX", "NVDA"], "status": "AUTOMATION_PERMISSION_UNVERIFIED",
             "basis": "既有腾讯日线代码和目录未提供该接口自动取数许可。登记的 Tushare 接口也未证明美股权限。",
             "retry": "先核交易所或授权信息商的美股及指数用途、常规收盘口径、时延、限频和保存期。"
                      "获准后分别复查指数和个股的最新两个已收市交易日及实际公开时间。"},
        ],
        "scope": "外汇局两日美元列与旧中国货币网目录按同日同单位核对。仅核数值，可能同源。"
                 "摘要针对人工记录，未保存网页原件。未证实截点前可见、自动许可、整段覆盖或准点能力。",
    }


def main():
    since = now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    storage_check(since)
    raw = canonical(review()).encode("utf-8")
    path = BASE / "f01-overseas-probe.json"
    _check(path.resolve() == path and len(raw) < 10_000)
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(raw)
    _check(path.stat().st_size == len(raw) and path.read_bytes() == raw, "F01_OVERSEAS_PROBE_CHANGED")
    print(canonical({"sha256": sha256(raw).hexdigest(), "bytes": len(raw), "production_accepted": 0}))


if __name__ == "__main__":
    main()
