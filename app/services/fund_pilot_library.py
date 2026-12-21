"""三只基金的长期资料索引。核验的是原件身份及正文完整性，不推断投资影响。"""

import json
import re
import time
import unicodedata
from datetime import date
from pathlib import Path

import httpx

from app.integrations.dbfund_reports import bounded_get
from app.integrations.fund_public_directories import FUNDS
from app.integrations.public_fund_reports import announcement_body_version, announcement_params, existing_announcement
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import ROOT, now, read
from app.services.fund_market_news import MarketNewsClient, directory
from app.services.fund_materials_store import versioned_save
from app.services.material_content import content_digest, extract, repository
from app.services.material_file_access import file_write_lock, original_bytes
from app.services.original_downloads import fetch_original

STOCK_URL = "https://np-cnotice-stock.eastmoney.com/api/content/ann"
METHOD = "PILOT_ORIGINAL_V1"


def library():
    return directory().parent / "pilot-evidence"


def store_material(path, value):
    """使用现有不可变提取内容表和位置索引，逐份从数据库独立读回。"""
    path = Path(path)
    if not path.is_file() or read(path) != value:
        versioned_save(path, value, share_materials=False)
    db = repository()
    stored = db.ingest(path)
    checked = db.get(path, fresh=True)
    if not checked or not checked.complete or checked.source_hash != stored.source_hash or read(path) != value:
        raise ValueError("PILOT_MATERIAL_READBACK")
    return checked.source_hash


def compact(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def key_for(item):
    return (item.get("fund") or item["symbol"]) + "-" + item["article_id"]


def documents(details):
    result = {}
    for key, sample in details["samples"].items():
        if not (key.startswith("notice_catalog_") or key.startswith("notices")):
            continue
        for row in sample["rows"]:
            if re.fullmatch(r"AN\d{18}", row.get("article_id","")) and re.fullmatch(
                    r"\d{6}", row.get("fund") or row.get("symbol", "")):
                result[key_for(row)] = row
    return result


def fingerprint(item):
    return digest([METHOD, key_for(item), item["title_hint"], item.get("published_date"), item.get("notice_date")])


def check_body(raw, item):
    doc = json.loads(raw)
    data = doc.get("data") or {}
    if doc.get("success") != 1 or data.get("art_code") != item["article_id"]:
        raise ValueError("ARTICLE_MISMATCH")
    body = data.get("notice_content") or ""
    if len(body.strip()) < 50:
        raise ValueError("NO_READABLE_BODY")
    pages = int(data.get("page_size") or 1)
    if pages > 1 and len(body) <= (pages-1)*5000:
        raise ValueError("INCOMPLETE_TEXT")
    notice = str(data.get("notice_date", ""))[:10]
    date.fromisoformat(notice)
    attached = {x.get("stock") for x in (data.get("security") or [])}
    subject = item.get("fund") or item["symbol"]
    issues = []
    if compact(data.get("notice_title") or "") != compact(item["title_hint"]):
        issues.append("TITLE_DIFFERENT")
    if notice != (item.get("published_date") or item.get("notice_date")):
        issues.append("DATE_DIFFERENT")
    if subject in attached:
        relation = "SECURITY_LIST"
    elif subject in re.findall(r"(?<!\d)\d{6}(?!\d)", body):
        relation = "BODY_CODE_REVIEW"
    else:
        relation = "APPLICABILITY_REVIEW"
    return {"notice_date":notice,"body_chars":len(body),"body_sha256":digest(body),"vendor_pages":pages,
            "relation":relation,"issues":issues,"title":data["notice_title"][:180]}


def _retrieve(client, item):
    if code := item.get("fund"):
        entry = {"id":item["article_id"],"title":item["title_hint"],"published":item["published_date"]}
        # 旧回执可能指向已迁移的资料。沿用原登记位置和已校验的原件，不尝试重建旧磁盘路径。
        prior=existing_announcement(announcement_params(entry["id"]),
                                    announcement_body_version(entry["title"],entry["published"]),code)
        if prior:
            path,sha,received=prior
            return original_bytes(path,expected_hash=sha),path,received
        raw, source = client.announcement(code,entry,validate=lambda b: check_body(b,item))
        return raw, Path(source["file"]),source["received_at"]
    params={"art_code":item["article_id"],"client_source":"web","show_all":1}
    def download():
        time.sleep(max(0,0.45-(time.monotonic()-client.last)))
        client.last=time.monotonic()
        return bounded_get(client.client, STOCK_URL, 20_000_000, params=params)
    raw,receipt=fetch_original(STOCK_URL,"json",20_000_000,download,params=params,validate=lambda b:check_body(b,item))
    return raw,ROOT/receipt["file"],receipt["received_at"]


def ingest_document(client,item):
    raw, path, received = _retrieve(client,item)
    checked = check_body(raw,item)
    db=repository()
    sha=content_digest(raw)
    previous=db.metadata(path=path)
    if previous is None or previous.source_hash != sha:
        db.put(path,extract(raw,".json"))
    stored=db.get(path,fresh=True)
    if stored is None or stored.source_hash!=sha or not stored.complete or check_body(stored,item)!=checked:
        raise ValueError("PILOT_BODY_READBACK")
    return {**checked,"article_id":item["article_id"],"fund":item.get("fund"),"symbol":item.get("symbol"),
            "url":item["url"],"fingerprint":fingerprint(item),"received_at":received,"file":str(path),
            "source_hash":sha,"checked_at":now().isoformat(),"status":"SOURCE_CHECKED","evidence_eligible":False}


def sync_documents(code, details, guard, *, limit=40, seconds=120, progress=None):
    if code not in FUNDS:
        raise ValueError("UNKNOWN_PILOT_FUND")
    path=library()/code/"documents.json"
    wanted=documents(details)
    with file_write_lock(path.with_suffix(".lock"),timeout_error="PILOT_DOCUMENT_BUSY"):
        saved=read(path) if path.is_file() else {"fund_code":code,"items":{}}
        if saved["fund_code"]!=code:
            raise ValueError("PILOT_LIBRARY_CODE")
        db=repository()
        items=saved["items"]
        updated=0
        started=time.monotonic()
        stopped=set()
        client=MarketNewsClient(directory())
        try:
            for key,item in wanted.items():
                previous=items.get(key,{})
                version=fingerprint(item)
                if previous.get("status")=="SOURCE_CHECKED" and previous.get("fingerprint")==version:
                    meta=db.metadata(path=Path(previous["file"]))
                    if meta and meta.complete and meta.source_hash==previous["source_hash"]:
                        continue
                kind="fund" if item.get("fund") else "stock"
                if kind in stopped or updated>=limit or time.monotonic()-started>=seconds:
                    continue
                guard()
                try:
                    value=ingest_document(client,item)
                except httpx.HTTPStatusError as exc:
                    reason="HTTP_"+str(exc.response.status_code)
                    if exc.response.status_code in {401,403,429}:
                        stopped.add(kind)
                except FileNotFoundError:
                    reason="ORIGINAL_UNAVAILABLE"
                except httpx.HTTPError:
                    reason="NETWORK_FAILURE"
                except (KeyError,TypeError,ValueError) as exc:
                    reason=str(exc) if re.fullmatch("[A-Z_]{3,75}",str(exc)) else "SCHEMA_OR_BODY"
                    if reason=="PILOT_BODY_READBACK":
                        raise
                else:
                    reason=None
                if reason:
                    value={"status":"RETRY","article_id":item["article_id"],"url":item["url"],
                           "fingerprint":version,"reason":reason,"checked_at":now().isoformat()}
                items[key]=value
                updated+=1
                if updated%25==0:
                    versioned_save(path,saved,share_materials=False)
                    if progress:
                        progress(code,updated,len(wanted))
        finally:
            client.close()
        guard()
        if updated or not path.exists():
            sha=store_material(path,saved)
        else:
            meta=db.metadata(path=path)
            sha=meta.source_hash if meta and meta.source_hash==content_digest(path.read_bytes()) else store_material(path,saved)
        ok=[key for key,item in wanted.items() if items.get(key,{}).get("status")=="SOURCE_CHECKED"
            and items[key]["fingerprint"]==fingerprint(item)]
        return {"path":str(path),"source_hash":sha,"checked":len(ok),"requested":len(wanted),"attempted":updated,
                "unresolved":[k for k in wanted if k not in ok]}
