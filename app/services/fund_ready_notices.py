"""逐份回读本基金当轮的公告目录和原件。只证明目录覆盖，不判断条款或影响。"""

import json
import re
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from app.integrations.market_fund_reports import read_source
from app.integrations.public_fund_reports import BODY_URL, CATALOG_URL, report_period
from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_daily_checklist_dates import public_by_cutoff
from app.services.fund_daily_evidence import validate_supplement_sources
from app.services.fund_evidence_index import day, stamp
from app.services.fund_exposure_common import PROJECT, now, read
from app.services.fund_f03_impact import VERIFIED, require
from app.services.fund_f03_preparation import scope_of
from app.services.fund_news_identity import checked_applicability
from app.services.fund_prediction_news_recovery import refresh
from app.services.fund_workflow_materials import workflow_root
from app.services.material_file_access import original_bytes

# 旧轮冻结输入沿用原目录绑定。新轮把清单定位和补件独立凭证分开。
INDEPENDENT_FROM = datetime(2026, 12, 20, tzinfo=ZONE)


def _check(ok):
    require(ok, "NOTICE_COVERAGE")


def _batch(scope, row, cutoff, *, directory=None):
    code = scope.fund_code
    _check(row["status"] in VERIFIED and row["field"] == "NOTICES" and row["fund_code"] == code)
    attempted = stamp(row["attempted_at"])
    _check(stamp(cutoff) <= attempted <= stamp(now())
           and datetime.fromisoformat(attempted).astimezone(ZONE).date() == cutoff.date())
    proof = Path(row["evidence_ref"])
    root = proof.parent.parent if directory is None else Path(directory).absolute()
    path = root / "supplement-funds" / (code + ".json")
    _check(path.is_absolute() and path.resolve() == path)
    if root.parent != PROJECT / ".local-runs":
        from app.services.fund_008888_sandbox_identity import bound

        _check(code == "008888" and directory is not None and scope_of(bound(root)) == scope)
    if proof != path:
        # 合并后 evidence_ref 指向独立核查文件。只接受同一轮同一份额的凭证，仍逐一验原始来源。
        _check(directory is not None and stamp(row["information_cutoff"]) == stamp(cutoff))
        proof = PROJECT / proof
        _check(proof.resolve() == proof and proof.is_relative_to(root / "worker-evidence" / code))
        raw = original_bytes(proof)
        _check(sha256(raw).hexdigest() == row["evidence_sha256"])
        validate_supplement_sources(row, code, cutoff, proof, raw)
    elif directory is not None:
        # 初次自动查验尚未合并，清单只作行定位；不能拿清单本身冒充独立原件。
        _check(not row.get("evidence_sha256"))
    state = read(root / "run.json")
    _check(scope_of(state).keys() == scope.keys())
    ledger = read(path)
    _check(ledger["job_id"] == scope.batch_id and ledger["window"] == state["window"]
           and ledger["fund_code"] == code and ledger["day"] == cutoff.date().isoformat()
           and row["required_date"] == state["window"]["base_nav_date"]
           and [r for r in ledger["items"] if r["field"] == "NOTICES"] == [row])
    return attempted


def _catalog(root, news, code, start, end):
    """从 type=0 的全部公告页重建清单。不能用台账中保留下来的几条标题证明完整。"""
    items, pages = {}, {}
    for article, item in news["items"].items():
        entry = item["entry"]
        if day(entry["published"]) < start:
            continue
        source = entry["catalog_source"]
        page = source["params"]["pageIndex"]
        _check(type(page) is int and 1 <= page <= 20 and article == entry["id"]
               and source["url"] == CATALOG_URL and source["params"] == {
                   "fundcode": code, "pageIndex": page, "pageSize": 100, "type": 0}
               and stamp(news["started_at"]) <= stamp(source["received_at"]) <= stamp(news["finished_at"])
               and pages.setdefault(page, source) == source)
        items[article] = item
    # 新采集把尾页和空目录也保留为引用。逐份比较，不能由老条目拼出新一轮的页。
    if "catalog_pages" in news:
        proof = news["catalog_pages"]
        _check(isinstance(proof, list) and 1 <= len(proof) <= 20)
        for n, source in enumerate(proof, 1):
            _check(source["url"] == CATALOG_URL and source["params"] == {
                   "fundcode": code, "pageIndex": n, "pageSize": 100, "type": 0}
                   and stamp(news["started_at"]) <= stamp(source["received_at"]) <= stamp(news["finished_at"])
                   and pages.setdefault(n, source) == source)
        _check(len(pages) == len(proof))
    # 旧台账没有任何命中且未保留空目录页时，无法独立确认无公告。
    _check(pages and sorted(pages) == list(range(1, len(pages) + 1)))
    seen, found, total, last = set(), set(), None, end
    for page in sorted(pages):
        source = pages[page]
        value = json.loads(read_source(root, source))
        rows = value["Data"]
        total = value["TotalCount"] if total is None else total
        _check(value["ErrCode"] == 0 and value["PageIndex"] == page and type(total) is int
               and total == value["TotalCount"] and isinstance(rows, list) and len(rows) <= 100
               and (bool(rows) or (page == 1 and total == 0 and len(pages) == 1)))
        for record in rows:
            article = record["ID"]
            published = day(str(record["PUBLISHDATEDesc"])[:10])
            _check(article not in seen and re.fullmatch(r"AN\d{18}", article)
                   and record["FUNDCODE"] == code and published <= last)
            seen.add(article)
            last = published
            if published >= start:
                entry = items[article]["entry"]
                _check(entry["published"] == published and entry["title"] == record["TITLE"]
                       and entry["catalog_source"] == source)
                found.add(article)
        _check(len(seen) <= total and (page == len(pages) or len(rows) == 100))
    _check((len(seen) == total or last < start) and found == items.keys())
    return items, [pages[i]["sha256"] for i in sorted(pages)]


def _originals(root, items, code, cutoff, finished):
    result = {}
    for article, item in items.items():
        source, entry = item["source"], item["entry"]
        _check(source["url"] == BODY_URL and source["params"]["art_code"] == article
               and source["params"]["show_all"] == 1 and item["received_at"] == source["received_at"]
               and stamp(source["received_at"]) <= finished)
        receipt = read(root / "body-receipts" / code / (article + ".json"))
        _check(receipt == source)
        value = json.loads(read_source(root, source))
        data = value["data"]
        _check(value["success"] == 1 and data["art_code"] == article and data["notice_title"] == entry["title"]
               and isinstance(item["body"], str) and item["body"] == data["notice_content"]
               and len(item["body"].strip()) >= (1500 if report_period(entry["title"]) else 50))
        if (code not in {s.get("stock") for s in data.get("security", ())}
                or str(data.get("notice_date", ""))[:10] != entry["published"]):
            review = checked_applicability(root, code, entry, source)
            _check(review is not None)
            if review.get("kind") == "JOINT_NOTICE_DIRECTORY_ONLY":
                _check(review == item.get("applicability_review"))
        # 同日只有日期或手填发布时刻并不足够，同版首次响应必须已在截点前收到。
        if entry["published"] == cutoff.date().isoformat():
            _check(stamp(source["received_at"]) <= stamp(cutoff))
        result[article] = source["sha256"]
    return result


def _rechecked_catalog(directory, scope, row, cutoff, attempted, news):
    """核实本轮实际查变与存档原响应逐字节相同。原采集时间和今天的查询时间分开保留。"""
    from app.services import fund_008888_auto_disclosures as disclosures
    from app.services import fund_008888_auto_receipts as receipts

    _check(scope.fund_code == disclosures.CODE and directory is not None and row.get("evidence_sha256")
           and row["auto_receipt"] == receipts.VERSION)
    folder = Path(directory).resolve()
    state, catalog = read(folder / "run.json"), read(folder / "supplement-catalog.json")
    marker = state[receipts.MARKER]
    group = marker["groups"]["disclosures"]
    binding = receipts._binding(state, catalog["tasks"])
    _check(scope_of(state).keys() == scope.keys() and catalog["job_id"] == scope.batch_id
           and catalog["window"] == state["window"] and marker["version"] == receipts.VERSION
           and binding == marker["binding"] and "NOTICES" in group["verified"]
           and group["hashes"]["NOTICES"] == digest(row) and stamp(group["at"]) == attempted
           and attempted <= stamp(state["checked_at"]))
    task, = [t for t in catalog["tasks"] if t["field"] == "NOTICES"]
    # 重新打开本轮发现记录和同一时刻的查询缓存，核实原始目录、每份正文及联合公告适用性。
    # 只读验收独立凭证，不允许自动重写，更不能把目录本身当作原文。
    found = disclosures.collect(folder, state, [task], guard=lambda: None)
    fresh = receipts._rows(folder, "disclosures", binding, [task], found, cutoff,
                           datetime.fromisoformat(group["at"]), write=False)
    _check(list(fresh.values()) == [row])
    observed = row["observations"]
    check, = observed["catalog_checks"]
    checked = stamp(check["checked_at"])
    _check(stamp(cutoff) <= checked <= attempted and stamp(news["finished_at"]) <= checked
           and observed["publication_time_required"] == []
           and [check["catalog_sha256"]] == [p["sha256"] for p in news["catalog_pages"]])
    return checked


def _coverage(scope, row, *, directory=None):
    code = scope.fund_code
    cutoff = datetime.fromisoformat(scope.keys()["cutoff"]).astimezone(ZONE)
    attempted = _batch(scope, row, cutoff, directory=directory)
    root = workflow_root()
    path = root / "news" / "funds" / (code + ".json")
    news = read(path)
    observed = row["observations"]
    start, end = (cutoff.date() - timedelta(days=30)).isoformat(), cutoff.date().isoformat()
    finished = stamp(news["finished_at"])
    _check(news["fund_code"] == code and news["status"] == "SUCCEEDED" and news["catalog_complete"] is True
           and news["errors"] == [] and observed["coverage"] == {"start": start, "end": end})
    if row.get("auto_receipt") and code == "008888":
        checked = _rechecked_catalog(directory, scope, row, cutoff, attempted, news)
    else:
        _check(stamp(cutoff) <= stamp(news["started_at"]) <= finished <= attempted
               and news["coverage"] == observed["coverage"])
        checked = None
    items, pages = _catalog(root / "news", news, code, start, end)
    hashes = _originals(root / "news", items, code, cutoff, finished)
    if directory is not None and row.get("evidence_sha256") and hashes:
        sources = row["public_sources"]
        # 有同批公告原件时还要核对附件列出的来源，不能用无关的有效回执替换。
        for source in sources:
            sha = source.get("raw_sha256") or (source.get("raw_source") or {}).get("sha256")
            if source.get("article_id"):
                _check(sha == hashes[source["article_id"]])
        _check({s.get("raw_sha256") or (s.get("raw_source") or {}).get("sha256") for s in sources}
               >= set(hashes.values()))
    if checked:
        # 不给存档台账补签当天日期。只能使用本轮查到、与当前窗口原件一一相符的条目。
        _check(len(row["public_sources"]) == len(hashes) == len(observed["originals"])
               and {s["article_id"]: s["raw_sha256"] for s in row["public_sources"]} == hashes
               and {s["article_id"]: s["version"] for s in observed["originals"]} == hashes
               and all(public_by_cutoff(s, cutoff) for s in row["public_sources"]))
    else:
        candidate = dict(fund_code=code, documents=[], source_manifest={}, comprehensive_coverage={})
        result = refresh(candidate, root=root, checked_at=cutoff)
        documents = candidate["documents"]
        _check(result["publication_time_required"] == []
               and len(documents) == len(items) == len(result["added_sources"])
               and all(public_by_cutoff(doc, cutoff) for doc in documents)
               and {doc["id"] for doc in documents} == {f"daily-notice:{a}:{s}" for a, s in hashes.items()})
        if "ledger" in observed:
            _check(observed["ledger"] == str(path) and observed["added_sources"] == result["added_sources"]
                   and observed["publication_time_required"] == [])
        else:
            fields = ("id", "url", "raw_path", "raw_sha256", "published_date", "available_at")
            expected = [{k: doc[k] for k in fields} for doc in documents]
            _check(sorted(map(digest, observed["originals"])) == sorted(map(digest, expected)))
    _check(read(path) == news)
    info = dict(kind="NOTICE_CATALOG_COVERAGE", fund_code=code, batch_id=scope.batch_id, cutoff=scope.cutoff,
                checked_at=checked or finished, coverage=observed["coverage"], catalog_pages=len(pages),
                original_count=len(hashes),
                catalog_sha256=digest(pages), originals_sha256=digest(hashes), terms_verified=False)
    if checked:
        info.update(catalog_basis="CURRENT_RESPONSE_MATCHED_ARCHIVE", archive_finished_at=finished,
                    archive_coverage=news["coverage"])
    limited = {key: item["applicability_review"] for key, item in items.items()
               if (item.get("applicability_review") or {}).get("kind") == "JOINT_NOTICE_DIRECTORY_ONLY"}
    if limited:
        info["scope_limits"] = limited
    verified = dict(**info, version=digest([scope.keys(), info]))
    if directory is not None and "coverage_check" in observed:
        _check(observed["coverage_check"] == verified)
    return verified


def coverage(scope, row, *, directory=None):
    """不发起网络调用。不完整的人工回执、晚到的同日公告和旧目录均继续待核。"""
    try:
        return _coverage(scope, row, directory=directory)
    except (FileNotFoundError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None
