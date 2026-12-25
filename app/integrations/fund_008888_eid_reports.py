"""核对证监会披露的三份固定版本报告，按报告明确覆盖的期间核实 008888 未分配利润。"""

import re
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256

from pypdfium2 import PdfiumError

from app.core.pdf import PDF_LOCK
from app.services.material_content import document_pdfium


@dataclass(frozen=True)
class _Report:
    sha256: str
    page_count: int
    start: str  # 明确未分配的起点，可能早于本报告会计期间。
    through: str
    sent: str
    identity: int
    manager: int
    note: int
    history: str | None


_SPECS = {
    "866996": _Report("11abdbc5226a447951d722dc7b86c0bd00648e71c37bc1ea05d87f4c16350d4b", 64,
                      "2020-06-02", "2022-12-31", "二〇二三年三月三十日", 4, 15, 45, "自基金合同生效以来"),
    "1454356": _Report("00b390c6c4cd8d502d930c72b61a50a76949e55b88685bde1bfc9880538c1144", 61,
                       "2023-01-01", "2025-12-31", "二〇二六年三月三十一日", 4, 16, 43, "过去三年"),
    "1565888": _Report("18219e1073501159a310eacc823a25150c330d843be87b04393401c5c15f9b20", 56,
                       "2026-01-01", "2026-06-30", "二〇二六年八月三十一日", 5, 18, 38, None),
}
REPORTS = {key: "https://eid.csrc.gov.cn/fund/disclose/instance_show_pdf_id.do?instanceid=" + key for key in _SPECS}
LIMIT = 4 * 1024 * 1024
_TITLE = "华夏国证半导体芯片交易型开放式指数证券投资基金发起式联接基金"
_SHORT = "华夏国证半导体芯片ETF联接"


def matches(key, item):
    """日常重用先核原件哈希和已核区间，固定内容不必逐次重新解析。"""
    spec = _SPECS[key]
    return (item["sha256"] == spec.sha256 and item["start"] == spec.start and item["through"] == spec.through
            and item["report_id"] == key and item["status"] == "NO_DISTRIBUTION"
            and item["fund_code"] == "008888" and item["parent_code"] == "008887")


def _pages(raw, spec, numbers):
    try:
        with PDF_LOCK, document_pdfium(raw) as doc:
            if len(doc) != spec.page_count:
                raise ValueError("EID_REPORT_LENGTH")
            output = {}
            for n in numbers:
                with closing(doc[n - 1]) as page, closing(page.get_textpage()) as text:
                    value = unicodedata.normalize("NFKC", text.get_text_bounded())
                    output[n] = re.sub(r"\s+", "", value)
            return output
    except (PdfiumError, IndexError, RuntimeError, TypeError) as exc:
        raise ValueError("EID_REPORT_READER") from exc


def parse(key: str, raw: bytes) -> dict:
    """逐项复核。本机保留原件，调用方只取得期间、状态和定位信息，不将送出日期当作首收时间。"""
    if type(key) is not str or key not in _SPECS:
        raise ValueError("EID_REPORT_ID")
    spec = _SPECS[key]
    if type(raw) is not bytes or not 0 < len(raw) <= LIMIT or not raw.startswith(b"%PDF-"):
        raise ValueError("EID_REPORT_FORMAT")
    # 同一链接发生替换或更正需要重新核对，不能凭标题仍相同就复用原结论。
    if sha256(raw).hexdigest() != spec.sha256:
        raise ValueError("EID_REPORT_VERSION")
    numbers = [1, 2, spec.identity, *([9] if spec.history else []), spec.manager, spec.note]
    pages = _pages(raw, spec, numbers)
    year = spec.through[:4]
    label, end = ("年度报告", "12月31日") if spec.history else ("中期报告", "6月30日")
    if (_TITLE + f"{year}年{label}{year}年{end}" not in pages[1]
            or "基金管理人:华夏基金管理有限公司基金托管人:中国建设银行股份有限公司送出日期:" + spec.sent not in pages[1]
            or f"本报告期自{year}年1月1日起至{end}止。" not in pages[2]):
        raise ValueError("EID_REPORT_PERIOD")
    identity = pages[spec.identity]
    if (_TITLE + "基金简称" + _SHORT + "基金主代码008887交易代码008887" not in identity
            or "基金合同生效日2020年6月2日" not in identity
            or _SHORT + "A" + _SHORT + "C下属分级基金的交易代码008887008888报告期末" not in identity):
        raise ValueError("EID_REPORT_SHARE")
    if spec.history and (f"3.3过去三年基金的利润分配情况本基金{spec.history}无利润分配事项。§4管理人报告"
                         not in pages[9]):
        raise ValueError("EID_REPORT_HISTORY")
    section, note = ("4.8", "7.4") if spec.history else ("4.7", "6.4")
    manager = "管理人对报告期内基金利润分配情况的说明本基金本报告期未进行利润分配,符合相关法规及基金合同的规定。"
    detail = f"{note}.11利润分配情况本基金本报告期无利润分配事项。{note}.12期末({year}年{end})"
    if section + manager not in pages[spec.manager] or detail not in pages[spec.note]:
        raise ValueError("EID_REPORT_DISTRIBUTION")
    return dict(start=spec.start, through=spec.through, fund_code="008888", parent_code="008887", report_id=key,
                sha256=spec.sha256, pages=numbers, status="NO_DISTRIBUTION")
