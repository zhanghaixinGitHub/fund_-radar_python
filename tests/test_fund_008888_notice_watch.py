"""隔离本机样本与巨潮索引，不连接行情接口或实际账户。"""

import json
from datetime import datetime
from functools import partial
from hashlib import sha256
from urllib.parse import urlencode

import pytest
from app.services import fund_008888_notice_watch as notices
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import read
from app.services.fund_exposure_common import save as save_local

save = partial(save_local, share_materials=False)
AT = datetime.fromisoformat("2026-12-20T08:00:00+08:00")
CTX = dict(fund_code="008888", owner_hash=digest("isolated-user"), purpose="ROLLING_RESEARCH_ONLY")
STOCKS = [dict(code=f"68800{i}.SH", name=f"样本{i}", combined_pct="4.5") for i in range(10)]
SYMBOLS = [s["code"][:6] for s in STOCKS]
REPORTS = {k: dict(version=digest(k), published_on="2026-10-28") for k in ("008888", "159995")}
BOOK = dict(top10=STOCKS, as_of="2026-09-30", reports=REPORTS)
MID = "AN202612161234567890"
TITLE = "样本0:涉及订单交付及验收回款的公告，金额7654321"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(notices, "verified_book", lambda *_: (
        BOOK, {"storage": {"checked_at": "2026-12-04T10:00:00+08:00"}}))
    monkeypatch.setattr(notices.company, "ROOT", tmp_path / "receipts")
    return tmp_path


def batch(root, day):
    folder = root / f"daily-prediction-202612{day}-fund-008888"
    window = dict(window_open_at=f"2026-12-{day}T00:00:00+08:00")
    state = dict(scope=["008888"], owner_user_id="isolated-user", checked_at=f"2026-12-{day}T00:31:00+08:00",
                 supplement_run_id="job-" + str(day), scope_selection=dict(policy="SINGLE_HOLDING", fund_code="008888"),
                 window=window)
    save(folder / "run.json", state)
    return folder / "worker-evidence/008888/observations", notices.company.identity(state)


def discovery(root, day=19, *, single=False, title=TITLE, public="2026-12-16T12:00:00+08:00"):
    obs, identity = batch(root, day)
    cutoff = f"2026-12-{day}T00:30:00+08:00"
    received = f"2026-12-{day}T00:32:00+08:00"
    reports = {k: dict(endDate=BOOK["as_of"], publishedDate=v["published_on"], id=v["version"])
               for k, v in REPORTS.items()}
    watch = [dict(symbol=s["code"][:6], name=s["name"], combined_pct="4.5", security=s["code"]) for s in STOCKS]
    url = notices.NOTICE + urlencode(dict(stock_list="688000" if single else ",".join(SYMBOLS),
                                          page_size=10 if single else 100, page_index=1, ann_type="A"))
    row = dict(symbol="688000", article_id=MID, title_hint=title, published_at=public,
               url=f"https://data.eastmoney.com/notices/detail/688000/{MID}.html")
    sample = dict(rows=[row], response_sha256=digest(row), observed_at=received, status="SAMPLE", url=url)
    cache = root / "daily-directory-samples" / cutoff[:10] / "0030"
    source = cache / (digest([url, [cutoff, ""], "pilot-v3"])[:32] + ".json")
    save(source, sample)
    sample.update(rows=[dict(row, timing="CANDIDATE")], group="companies", excluded_late=0)
    samples = {"notices_688000" if single else "notices": sample}
    details = dict(samples=samples, evidence_eligible=False, sample_only=True,
                   portfolio=dict(basis="DISCLOSED_ONLY", reports=reports, watch=watch))
    path = obs / "discovery.json"
    save(path, dict(details=details, fund_code="008888", identity=identity, cutoff=cutoff,
                    observed_at=received, evidence_eligible=False))
    return path, source


def test_discovery_without_checked_events_deduplicates_and_never_discloses_title(root):
    discovery(root, 18)
    discovery(root, 19, single=True)
    reply = notices.scan(CTX, AT, root=root)
    assert reply["status"] == "REVIEW_REQUIRED" and not reply["evidence_eligible"]
    assert reply["latest_checked_at"] == "2026-12-19T00:32:00+08:00"
    assert {v["category"] for v in reply["candidates"]} == {"ORDER", "DELIVERY", "ACCEPTANCE", "COLLECTION"}
    assert len(reply["candidates"]) == 4 and "7654321" not in json.dumps(reply, ensure_ascii=False)
    assert all(set(v) == {"id", "code", "date", "category", "sha256"} and v["code"] == "688000.SH"
               and v["id"] == MID and v["date"] == "2026-12-16" for v in reply["candidates"])


@pytest.mark.parametrize("change", ["owner", "fund", "cutoff", "late", "future", "name", "weight", "sha", "cached",
                                     "changed", "invalid", "report", "eligible"])
def test_no_candidates_for_wrong_scope_or_changed_sample(root, change):
    path, source = discovery(root, public=("2026-12-19T00:30:01+08:00" if change == "late"
                                           else "2026-12-16T12:00:00+08:00"))
    data = read(path)
    details = data["details"]
    sample = details["samples"]["notices"]
    action = {
        "owner": lambda: data["identity"].update(owner_hash=digest("other")),
        "fund": lambda: data.update(fund_code="002112"),
        "cutoff": lambda: data.update(cutoff="2026-12-19T07:00:00+08:00"),
        "late": lambda: None,
        "future": lambda: data.update(observed_at="2026-12-21T00:32:00+08:00"),
        "name": lambda: details["portfolio"]["watch"][0].update(name="错误公司"),
        "weight": lambda: details["portfolio"]["watch"][0].update(combined_pct="0"),
        "sha": lambda: sample.update(response_sha256=digest("wrong")),
        "cached": lambda: save(source, dict(read(source), rows=[]), replace=True),
        "changed": lambda: sample["rows"][0].update(title_hint="更正第三季度报告"),
        "invalid": lambda: source.write_bytes(b"{}"),
        "report": lambda: details["portfolio"]["reports"]["159995"].update(id=digest("other")),
        "eligible": lambda: data.update(evidence_eligible=True),
    }
    action[change]()
    save(path, data, replace=True)
    assert notices.scan(CTX, AT, root=root)["status"] == "UNAVAILABLE"


def test_only_newer_usable_notices_and_conflicting_ids_are_isolated(root):
    discovery(root, 17, public="2026-12-04T09:50:00+08:00")
    assert notices.scan(CTX, AT, root=root)["status"] == "NO_MATCH_IN_SAMPLE"
    discovery(root, 18, title="三季度报告更正公告")
    assert notices.scan(CTX, AT, root=root)["candidates"][0]["category"] == "REPORT_REVISION"
    discovery(root, 19, title="订单变更")
    reply = notices.scan(CTX, AT, root=root)
    assert not reply["candidates"] and any("版本差异" in g for g in reply["gaps"])


def test_cninfo_verified_without_discovery_or_signed_packet(root):
    obs, _ = batch(root, 19)
    key, day, cutoff = "1225727429", "2026-12-16", "2026-12-19T00:30:00+08:00"
    title = "关于销售合同终止的公告"
    row = dict(secCode="688000", secName="样本0", announcementId=key, announcementTitle=title,
               adjunctUrl=f"finalpage/{day}/{key}.PDF",
               announcementTime=int(datetime.fromisoformat(day + "T00:00:00+08:00").timestamp() * 1000))
    raw = json.dumps(dict(announcements=[row], totalAnnouncement=1, hasMore=False)).encode()
    version = sha256(raw).hexdigest()
    original = notices.company.ROOT / "raw" / (version + ".json")
    original.parent.mkdir(parents=True)
    original.write_bytes(raw)
    receipt = dict(url="https://www.cninfo.com.cn/new/hisAnnouncement/query", sha256=version,
                   file=f"raw/{version}.json", received_at="2026-12-19T00:35:00+08:00", training_eligible=False,
                   source="CNINFO_PUBLIC_DISCLOSURE", checked_period=cutoff + "-company-check",
                   params=dict(stock="688000,001", pageNum=1, seDate="2026-12-08~2026-12-19"))
    listing = dict(id=key, title=title, url=notices.company.CNINFO + row["adjunctUrl"],
                   listed_at=day + "T00:00:00+08:00")
    save(obs / "company-disclosure-catalog.json",
         dict(cutoff=cutoff, companies={"688000": dict(receipt=receipt, rows=[listing], complete=True)}))
    result = notices.scan(CTX, AT, root=root)
    assert result["candidates"][0]["category"] == "ORDER_REVISION"
    assert result["candidates"][0]["id"] == key
    original.write_bytes(b"{}")
    assert not notices.scan(CTX, AT, root=root)["candidates"]
