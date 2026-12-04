"""评分逐页文字读取：优先库内提取信息，首次采集仍受原生库互斥锁保护。"""

from pathlib import Path

from app.services.shared_extraction import pdf_file_pages


def text_pages(path: Path, *, limit: int | None = None) -> list[str]:
    """返回已提取的真实页文本，不要求原PDF存在，不缓存业务核验结论。

    PDFium不允许不同线程同时读取，即便是不同文件。评分的身份核验、管理
    事实和清单编译共用此锁；页及文字页必须先于文档关闭，避免析构跨线程。
    """
    return pdf_file_pages(path, limit=limit)
