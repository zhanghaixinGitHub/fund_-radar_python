"""三只试点的目录观察。候选、待核时间和正式证据隔离，不能自动改变评分。"""

import re
from datetime import datetime, timedelta
from hashlib import sha256
from time import monotonic

import httpx

from app.integrations.fund_pilot_profiles import topics
from app.integrations.fund_public_directories import FUNDS, SOURCES, fetch_directory, source_keys
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_budget import assert_daily_budget
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_commander import identity
from app.services.fund_daily_scope import SINGLE_HOLDING
from app.services.fund_exposure_common import now, read
from app.services.fund_materials_store import versioned_save
from app.services.material_file_access import file_write_lock
from app.services.prediction_daily_guidance import FUND_SCHEDULE_START, daily_information_cutoff
from app.services.prediction_window_v2 import is_midnight

FALLBACK = {
    "002112": "工信部通信网建设文件、会议与招标进度，交易所及巨潮原件，核对实际客户、交付和收现",
    "008888": "工信部及海内外设备管制主管机关，核芯片设备、制造、材料和存储的适用范围及落地进展",
    "017437": "美联储、美国证券交易委员会披露、公司投资者关系和出口管制原文，核美国时区、汇率及错市",
}


def discovery_requirements(code):
    if code not in FUNDS:
        return []
    links = "、".join(SOURCES[k] for k in source_keys(code) if k.isdigit())
    overseas = code == "017437"
    policy = ("https://www.federalreserve.gov/newsevents/pressreleases.htm" if overseas
              else "https://www.gov.cn/zhengce/zuixin/ 、https://www.ndrc.gov.cn/xxgk/zcfb/tz/ 、https://www.miit.gov.cn/xwfb/")
    companies = "https://www.sec.gov/edgar/search/" if overseas else "https://data.eastmoney.com/jgdy/ 、https://www.cninfo.com.cn/"
    channels = [
        ("basics", "本份额规模、份额、持有人、费用、经理和同类比较",
         f"https://fundf10.eastmoney.com/jbgk_{code}.html 、本份额管理人原件和正式净值库",
         "核对同日净值差异、分红拆分、份额及申赎。份额规模与全基金资产分列，平台排名不能代替项目评分。"),
        ("articles", "基金关联资讯、财经要闻和行业快讯",
         " 、".join([links, SOURCES["headlines"], SOURCES["finance"]]),
         "区分基金资讯与基金公告，逐条核实与披露持仓的关系、发布时间及是否重复。"),
        ("policy", "政策原文、执行进展和未来安排", policy, FALLBACK[code] + "，区分文件、落实进度和实际订单。"),
        ("companies", "重仓公司动态、机构调研和事项日历", companies,
         "按最新真实持仓逐家查，区分预告、财报、指引、交付和收款。海外按当地时间核实。"),
        ("research", "基金经理观点、行业研报和盈利预期变化", SOURCES["views"] + " 、https://data.eastmoney.com/report/industry.jshtml",
         "核作者机构、预测期、调整前后和反证。机构意见不当成已实现利润。"),
        ("flows", "行业资金、成交广度与估值", "实际市场交易所及已授权行情" if overseas else
         "已授权行情及 https://data.eastmoney.com/bkzj/hy.html",
         "同市场同口径核成交、上涨覆盖和集中度，区分大单分类与基金申赎。"),
        ("discussion", "基金吧、股吧和财富号的关联线索", f"https://guba.eastmoney.com/list,of{code}.html",
         "仅查可公开访问的相关样本，过滤活动、推广、跨基金转发。身份核验时留待办，不由评论确定方向。"),
    ]
    return [{"id": "discovery_" + key, "check_key": "discovery_" + key, "use": "四周期预测",
             "item": label, "source": source, "data_window": "本轮截点前新增或仍影响本期的已公开事项",
             "timing": "known_at_cutoff", "collection": "目录发现与原文核查", "verification": rule,
             "horizons": ["T1", "T5_V1", "T20_V1", "M6_V1"]} for key, label, source, rule in channels]


def combine(code, cutoff, samples):
    groups, sources = {}, []
    for key, sample in samples.items():
        rows = sample["rows"]
        hits = 0
        for row in rows:
            terms = topics(code, row["title_hint"])
            if not key.isdigit() and not terms:
                continue
            hits += 1
            url = row["url"]
            # 天天基金与东方财富的同一文章号可能使用不同域名，保留冲突的时间供核实。
            article = "eastmoney:" + url.rsplit("/", 1)[1] if ".eastmoney.com/a/" in url else url
            entry = groups.setdefault(article, {"key": article, "occurrences": []})
            entry["occurrences"].append({"directory": key, "topics": terms, **row})
        sources.append({k: v for k, v in sample.items() if k not in ("rows", "sections")} | {
            "directory": key, "url": SOURCES[key], "sample_size": len(rows), "matches": hits})
    result = {"sources": sources, "candidates": [], "time_pending": [], "excluded_late": []}
    for entry in groups.values():
        stamps = [r for r in entry["occurrences"] if r.get("published_at") or r.get("published_date")]
        # 未知时间不能推成已公开。任一目录有晚于截点的证据时先隔离，不能借早期转载放行。
        if any((r.get("published_at") and datetime.fromisoformat(r["published_at"]) > cutoff)
               or (r.get("published_date", "") > cutoff.date().isoformat()) for r in stamps):
            result["excluded_late"].append(entry["key"])
        elif stamps and all(public_by_cutoff(r, cutoff, overseas=r["directory"] == "fed") for r in stamps):
            result["candidates"].append(entry)
        else:
            result["time_pending"].append(entry)
    return result


def _market_hints(path, snapshot, proof_hash):
    """派工时给出本轮实际查询及原始数据，公开时点、交易日和数值仍须逐项核验。"""
    if snapshot["fund_code"] != "017437" or datetime.fromisoformat(snapshot["cutoff"]).date() < FUND_SCHEDULE_START:
        return {}
    fields = {"fx": "FX", "price_us.NDX": "CLOSE:NDX.US"}
    hints = {}
    for key, sample in snapshot.get("details", {}).get("samples", {}).items():
        field = fields.get(key)
        if not field and (match := re.fullmatch(r"price_us([A-Z]{1,6})\.OQ", key)):
            field = f"CLOSE:{match[1]}.US"
        if not field or sample["status"] in {"ACCESS_STOPPED", "TIME_BUDGET"}:
            continue
        info = {"cutoff": snapshot["cutoff"], "status": sample["status"], "available_at": sample["observed_at"]}
        proof, sha = path, proof_hash
        if sample["status"] == "SAMPLE" and sample.get("raw_path"):
            sha = sample["response_sha256"]
            if not re.fullmatch("[a-f0-9]{64}", sha):
                raise ValueError("PILOT_MARKET_RESPONSE_HASH")
            proof = path.with_name(sha + ".json")
            if (sample["raw_path"] != proof.relative_to(path.parents[3]).as_posix()
                    or sha256(proof.read_bytes()).hexdigest() != sha):
                raise ValueError("PILOT_MARKET_RESPONSE_READBACK")
            latest = max(row["trade_date"] for row in sample["rows"])
            info.update(raw_path=str(proof), raw_sha256=sha, latest_trade_date=latest)
            status = "REVIEW_REQUIRED"
            summary = f"已读回原始响应，最近候选日期为 {latest}。需核数值、时区和截点前公开证据。"
        else:
            restricted = sample["status"] in {"ACCESS_REQUIRED", "RATE_LIMITED"}
            status = "ACCESS_REQUIRED" if restricted else "TEMPORARY_FAILURE"
            summary = f"查询结果为 {sample['status']}，尚无可供核对的原始数据。"
        next_source = ("核实中国外汇交易中心在截点前公布的最近中间价、日期和实际公开时间，估值日汇率另核。"
                       if field == "FX" else "查交易所或发行机构原始记录，核当地交易日、收市、停牌及行情实际公开时刻。")
        hints[field] = {
            "status": status, "attempted_at": sample["observed_at"], "attempted_source": sample["url"],
            "summary": summary, "next_source": next_source, "observations": info,
            "evidence_ref": str(proof), "evidence_sha256": sha,
        }
    return hints


def review_hints(directory, code, binding):
    """只给确实请求过的栏目附查证起点。资金、调研和社区不能靠新闻首页报完成。"""
    path = directory / "worker-evidence" / code / "observations" / "discovery.json"
    if code not in FUNDS or not path.is_file():
        return {}
    snapshot = read(path)
    if (snapshot.get("fund_code") != code or snapshot.get("identity") != binding
            or snapshot.get("evidence_eligible") is not False):
        raise ValueError("DISCOVERY_REVIEW_IDENTITY")
    groups = {"discovery_articles": {code, "159995", "finance", "headlines"},
              "discovery_policy": {"gov", "ndrc", "fed", "implementation"}, "discovery_research": {"views"},
              "discovery_companies": set(), "discovery_flows": set(), "discovery_discussion": set(),
              "discovery_basics": set()}
    hints = {}
    proof_hash = sha256(path.read_bytes()).hexdigest()
    hints.update(_market_hints(path, snapshot, proof_hash))
    for field, keys in groups.items():
        sources = [row for row in snapshot["sources"] if row["directory"] in keys]
        for key, sample in snapshot.get("details", {}).get("samples", {}).items():
            if "discovery_" + sample["group"] == field:
                sources.append({k: v for k, v in sample.items() if k != "rows"} |
                               {"directory": key, "sample_size": len(sample["rows"])})
        sources = [r for r in sources if r["status"] not in ("ACCESS_STOPPED", "TIME_BUDGET")]
        if not sources:
            continue
        count = sum(row["status"] == "SAMPLE" for row in sources)
        status = "REVIEW_REQUIRED" if count else "TEMPORARY_FAILURE"
        if all(r["status"] in ("ACCESS_REQUIRED", "RATE_LIMITED") for r in sources):
            status = "ACCESS_REQUIRED"
        issues = [r["directory"] for r in sources if r["status"] != "SAMPLE"]
        gaps = ("。未取得或未命中 " + "、".join(issues[:6])) if issues else ""
        hints[field] = {
            "status": status,
            "attempted_at": snapshot["observed_at"],
            "attempted_source": "、".join(dict.fromkeys(row["url"].split("?")[0] for row in sources)),
            "summary": f"已读取 {count}/{len(sources)} 个目录样本{gaps}。仍需核实原文、时间和持仓关联。",
            "observations": {"directory_samples": sources, "cutoff": snapshot["cutoff"]},
            "evidence_ref": str(path), "evidence_sha256": proof_hash,
        }
    return hints


def _observe(client, key, folder, deadline, clock, guard):
    # 跨基金短时共用公共目录。失败也短暂复用，避免三只基金同时重试限流来源。
    path = folder / (key + ".json")
    with file_write_lock(folder / (key + ".lock"), timeout_error="DISCOVERY_BUSY"):
        guard()
        instant = clock()
        if path.is_file():
            old = read(path)
            age = instant - datetime.fromisoformat(old["observed_at"])
            if old["url"] == SOURCES[key] and timedelta(0) <= age < timedelta(minutes=10):
                return {**old, "shared_cache_hit": True}
        result = fetch_directory(client, key, deadline)
        value = {**result, "observed_at": clock().isoformat(), "url": SOURCES[key]}
        if result["status"] != "TIME_BUDGET":
            guard()
            versioned_save(path, value)
            if read(path) != value:
                raise ValueError("DISCOVERY_CACHE_READBACK")
        return value


def collect(directory, state, *, client=None, clock=now, check_budget=assert_daily_budget):
    selection = state.get("scope_selection") or {}
    code = selection.get("fund_code")
    if (code not in FUNDS or selection.get("policy") != SINGLE_HOLDING or state.get("scope") != [code]
            or state.get("status") != "READY_FOR_DISPATCH" or not is_midnight(state.get("window"))):
        return None
    cutoff = daily_information_cutoff(state["window"], datetime.fromisoformat(state["checked_at"]), code)
    binding = identity(state)
    check_budget(directory, clock())
    path = directory / "worker-evidence" / code / "observations" / "discovery.json"
    if path.is_file():
        old = read(path)
        if old["identity"] != binding or old["cutoff"] != cutoff.isoformat():
            raise ValueError("DISCOVERY_ORIGINAL_BINDING_CHANGED")
        return old
    folder = directory.parent / "daily-directory-samples" / cutoff.date().isoformat()
    if cutoff.date() >= FUND_SCHEDULE_START:
        # 迟到的凌晨任务与早七点的任务可能重叠，目录不能跨截点复用。
        folder /= cutoff.strftime("%H%M")
    deadline = monotonic() + 28
    samples = {}
    owned = client is None
    from app.services.fund_daily_guard import collection_deadline

    collection_end = collection_deadline(directory, state["window"])

    class CollectionClosed(Exception):
        pass

    def guard():
        instant = clock()
        check_budget(directory, instant)
        if collection_end and instant >= collection_end:
            raise CollectionClosed

    profile_path = directory / "fund-profiles.json"
    portfolio = None
    if code == "017437" and profile_path.is_file():
        profile = read(profile_path).get(code, {})
        if profile.get("market_cutoff") == cutoff.isoformat():
            portfolio = profile.get("market_portfolio")
    if code == "008888" and cutoff.date() >= FUND_SCHEDULE_START:
        from app.services.fund_008888_document_watch import active_book, as_portfolio

        # 原有报告沿用原核验。换季后只查本批已冻结、再次核对相符的新名单。
        if current := active_book(cutoff):
            portfolio = as_portfolio(current, cutoff)
            profile = read(profile_path).get(code, {})
            frozen = profile.get("market_portfolio") or {}
            if (profile.get("market_cutoff") != cutoff.isoformat()
                    or any(frozen.get(k) != v for k, v in portfolio.items())):
                raise ValueError("DOCUMENT_DISCOVERY_SCOPE")
    if owned:
        client = httpx.Client(trust_env=False, follow_redirects=False)
    try:
        keys = source_keys(code)
        order = keys
        if code == "008888" and cutoff.date() >= FUND_SCHEDULE_START:
            # 各自先查本基金和目标基金，共用目录从相反两端开始，减少同步等锁。
            order = tuple(k for k in keys if k.isdigit()) + tuple(k for k in reversed(keys) if not k.isdigit())
        for key in order:
            guard()
            samples[key] = _observe(client, key, folder, deadline, clock, guard)
        samples = {key: samples[key] for key in keys}
        from app.integrations.fund_pilot_authorized import domestic_sample
        from app.services.fund_pilot_collection import gather

        details = gather(client, code, cutoff, samples, folder, clock, guard,
                         provider=domestic_sample if owned else None, observations=path.parent, portfolio=portfolio)
    except CollectionClosed:
        # 已保存的样本继续保留，不把半份目录拼成完整的发现回执。
        return None
    finally:
        if owned:
            client.close()
    check_budget(directory, clock())
    if identity(read(directory / "run.json")) != binding:
        raise ValueError("DISCOVERY_RUN_CHANGED")
    cache_hits = sum(s.get("shared_cache_hit") is True
                     for group in (samples, details.get("samples", {})) for s in group.values())
    output = {"identity": binding, "fund_code": code, "cutoff": cutoff.isoformat(),
              "observed_at": clock().isoformat(), "status": "REVIEW_REQUIRED",
              "next_check": FALLBACK[code], "evidence_eligible": False,
              "shared_cache_hits": cache_hits, "details": details, **combine(code, cutoff, samples)}
    versioned_save(path, output)
    if digest(read(path)) != digest(output):
        raise ValueError("DISCOVERY_READBACK")
    return output
