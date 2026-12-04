"""同一版原件及提取方式共用已核对的结果，保留调用方的业务校验。"""

import json
from contextlib import closing
from decimal import getcontext
from functools import lru_cache, wraps
from hashlib import sha256
from importlib.metadata import version
from inspect import signature

from app.core.pdf import PDF_LOCK
from app.services.direction_1d_protocol import digest
from app.services.fund_exposure_common import PROJECT, read, save
from app.services.material_content import SourceContent, content_digest, document_pdfium, document_reader, source_bytes
from app.services.material_file_access import file_write_lock, physical_path

ROOT = PROJECT / ".local-runs" / "shared-extraction"


def reuse(recipe, inputs, extract):
    identity = digest({"recipe": recipe, "inputs": inputs})
    path = ROOT / identity[:2] / (identity + ".json")
    with file_write_lock(path.with_suffix(".lock"), timeout_error="SHARED_EXTRACTION_BUSY"):
        if physical_path(path).is_file():
            stored = read(path)
            encoded = stored["result_json"]
            if stored["identity"] != identity or sha256(encoded.encode()).hexdigest() != stored["result_hash"]:
                raise ValueError("SHARED_EXTRACTION_CHANGED")
            return json.loads(encoded)
        result = extract()
        try:
            encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return result
        if json.loads(encoded) == result:
            save(path, {"identity": identity, "result_json": encoded,
                        "result_hash": sha256(encoded.encode()).hexdigest()})
        return result


@lru_cache(maxsize=4)
def _engine(package):
    return version(package)


def _original(raw):
    return {"sha256": content_digest(raw),
            "stored_representation": sha256(raw).hexdigest() if isinstance(raw, SourceContent) else None}


def pdf_pages(raw, *, reader=document_reader, maximum=None, page_error="SHARED_PDF_PAGE_LIMIT"):
    """完整、普通 PDF 文字提取。同摘要的历史提取表示单独识别。"""
    def extract():
        pages = reader(raw).pages
        if maximum is not None and len(pages) > maximum:
            raise ValueError(page_error)
        return [page.extract_text() or "" for page in pages]

    pages = extract() if reader is not document_reader else reuse(
        "PYPDF_PLAIN_V1:" + _engine("pypdf"), _original(raw), extract,
    )
    if maximum is not None and len(pages) > maximum:
        raise ValueError(page_error)
    return pages


def native_pdf_pages(raw, *, limit=None, maximum=None, bounded=False, reader=document_pdfium,
                     page_error="SHARED_PDF_PAGE_LIMIT"):
    """保留 PDFium 的整页和限页行为，以及两种不同的文字接口。"""
    def extract():
        result = []
        with PDF_LOCK, reader(raw) as document:
            if maximum is not None and len(document) > maximum:
                raise ValueError(page_error)
            pages = document if limit is None else (document[index] for index in range(min(limit, len(document))))
            for page in pages:
                with closing(page), closing(page.get_textpage()) as text_page:
                    getter = getattr(text_page, "get_text_bounded", None) if bounded else None
                    result.append((getter or text_page.get_text_range)())
        return result

    recipe = "PDFIUM_BOUNDED_V1" if bounded else "PDFIUM_RANGE_V1"
    pages = extract() if reader is not document_pdfium else reuse(
        recipe + ":" + _engine("pypdfium2"), {**_original(raw), "limit": limit}, extract,
    )
    if maximum is not None and len(pages) > maximum:
        raise ValueError(page_error)
    return pages


def pdf_file_pages(path, *, limit=None):
    return native_pdf_pages(source_bytes(path), limit=limit)


def shared_parser(recipe):
    """纯提取函数的参数、计算精度及版本一致时才复用。"""
    def decorate(function):
        parameters = signature(function)

        @wraps(function)
        def parse(*args, **kwargs):
            bound = parameters.bind(*args, **kwargs)
            bound.apply_defaults()
            context = getcontext()
            decimal_context = {
                "precision": context.prec, "rounding": context.rounding, "emin": context.Emin,
                "emax": context.Emax, "clamp": context.clamp,
                "traps": {signal.__name__: enabled for signal, enabled in context.traps.items()},
            }
            return reuse(recipe, {"arguments": bound.arguments, "decimal_context": decimal_context},
                         lambda: function(*args, **kwargs))

        return parse

    return decorate
