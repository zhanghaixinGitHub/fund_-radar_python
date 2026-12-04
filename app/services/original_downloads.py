"""公开原件下载前复用。目录、净值和行情请求仍走各自的更新规则。"""

import os
import re
from urllib.parse import urlsplit

from app.services import fund_exposure_common as exposure
from app.services.direction_1d_protocol import digest
from app.services.material_content import content_digest
from app.services.material_file_access import file_write_lock, original_bytes, physical_path


def _receipt_path(group, key):
    return exposure.ROOT / group / key[:2] / (key + ".json")


def _identities(url, suffix, params, version):
    parts = urlsplit(url)
    if suffix not in exposure.RAW_KINDS or parts.scheme != "https" or not parts.hostname or parts.username:
        raise ValueError("ORIGINAL_DOWNLOAD_REQUEST_INVALID")
    source = {"url": url, "kind": suffix, "params": params}
    return digest(source), digest({**source, "version": version})


def read_original_receipt(request, suffix, limit):
    if (suffix not in exposure.RAW_KINDS or not isinstance(request, str)
            or not re.fullmatch(r"[0-9a-f]{64}", request)):
        raise ValueError("ORIGINAL_DOWNLOAD_REFERENCE_INVALID")
    path = _receipt_path("original-downloads", request)
    receipt = exposure.read(path)
    if receipt.get("request_hash") != request:
        raise ValueError("ORIGINAL_DOWNLOAD_REQUEST_CHANGED")
    return _local_original(receipt, suffix, limit), receipt


def _lookup(source, request, suffix, limit, version):
    if physical_path(_receipt_path("original-downloads", request)).is_file():
        return read_original_receipt(request, suffix, limit)
    # 没有新版证据时可以复用已知版本。不同内容的正式版本并存时，调用方先核对目录。
    index = _receipt_path("original-download-sources", source)
    if version is not None or not physical_path(index).is_file():
        return None
    known = exposure.read(index)
    if known["multiple_contents"]:
        raise ValueError("ORIGINAL_DOWNLOAD_VERSION_REQUIRED")
    raw, receipt = read_original_receipt(known["request_hash"], suffix, limit)
    if receipt["sha256"] != known["sha256"]:
        raise ValueError("ORIGINAL_DOWNLOAD_SOURCE_INDEX_CHANGED")
    return raw, {**receipt, "revision_check": "NO_NEW_VERSION_EVIDENCE"}


def lookup_original(url, suffix, limit, *, version=None, params=None):
    """仅读已登记的共用原件，供补件预查及离线核对。"""
    source, request = _identities(url, suffix, params, version)
    return _lookup(source, request, suffix, limit, version)


def _index_version(source, receipt):
    path = _receipt_path("original-download-sources", source)
    if physical_path(path).is_file():
        known = exposure.read(path)
        if known["multiple_contents"] or known["sha256"] == receipt["sha256"]:
            return
        exposure.save(path, {**known, "multiple_contents": True}, replace=True)
    else:
        exposure.save(path, {"request_hash": receipt["request_hash"], "sha256": receipt["sha256"],
                             "multiple_contents": False})


def _local_original(receipt, suffix, limit):
    sha = receipt.get("sha256", "")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("ORIGINAL_DOWNLOAD_REFERENCE_INVALID")
    if receipt.get("file") != f"raw/{sha}.{suffix}":
        raise ValueError("ORIGINAL_DOWNLOAD_REFERENCE_INVALID")
    length = receipt.get("byte_count")
    if type(length) is not int or not 0 < length <= limit:
        raise ValueError("ORIGINAL_DOWNLOAD_SIZE_INVALID")
    raw = original_bytes(exposure.ROOT / receipt["file"], expected_hash=sha)
    if len(raw) != length:
        raise ValueError("ORIGINAL_DOWNLOAD_SIZE_CHANGED")
    return raw


def _reuse_saved(suffix, existing_path, raw):
    """已核验的旧实体用同盘文件链接登记为共用原件，原路径仍能读回。"""
    sha = content_digest(raw)
    file = f"raw/{sha}.{suffix}"
    target = physical_path(exposure.ROOT / file)
    target.parent.mkdir(parents=True, exist_ok=True)
    linked = False
    try:
        os.link(physical_path(existing_path), target)
        linked = True
    except FileExistsError:
        pass
    try:
        existing = original_bytes(exposure.ROOT / file, expected_hash=sha)
        if len(existing) != len(raw):
            raise ValueError("ORIGINAL_DOWNLOAD_SIZE_CHANGED")
    except (ValueError, OSError):
        if linked:
            target.unlink(missing_ok=True)
        raise
    return sha, file


def fetch_original(url, suffix, limit, download, *, version=None, params=None, validate=None, existing=None):
    """先找这一版的原件，缺记录时才执行调用方的公开下载。"""
    # 来源参数只参与摘要，不写入公共记录。调用方另外保存允许展示的来源网址。
    source, request = _identities(url, suffix, params, version)
    path = _receipt_path("original-downloads", request)
    lock = _receipt_path("original-download-sources", source).with_suffix(".lock")
    with file_write_lock(lock, timeout_error="ORIGINAL_DOWNLOAD_ALREADY_IN_PROGRESS"):
        found = _lookup(source, request, suffix, limit, version)
        if found is not None:
            raw, receipt = found
        else:
            prior = existing() if existing is not None else None
            if prior is None:
                raw = download()
                received = exposure.now().isoformat()
            else:
                old_path, old_sha, received = prior
                raw = original_bytes(old_path, expected_hash=old_sha)
            if not isinstance(raw, bytes) or not 0 < len(raw) <= limit:
                raise ValueError("ORIGINAL_DOWNLOAD_SIZE_INVALID")
            if suffix == "pdf" and not raw.startswith(b"%PDF-"):
                raise ValueError("REPORT_RESPONSE_NOT_PDF")
            if validate is not None:
                validate(raw)
            sha, file = exposure.blob(raw, suffix) if prior is None else _reuse_saved(suffix, old_path, raw)
            receipt = {
                "request_hash": request, "sha256": sha, "file": file, "byte_count": len(raw), "received_at": received,
                "revision_check": "VERSION_IDENTIFIED" if version is not None else "NO_NEW_VERSION_EVIDENCE",
            }
            exposure.save(path, receipt)
        if found is not None and validate is not None:
            validate(raw)
        if version is not None:
            _index_version(source, receipt)
        return raw, receipt
