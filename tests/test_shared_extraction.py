from io import BytesIO

import pypdf
import pytest
from app.services import shared_extraction
from app.services.fund_rating_direct_index import Originals
from app.services.fund_rating_public_market import public_document
from app.services.material_content import content_digest


def test_score_and_public_report_share_same_pdf_extraction(tmp_path, monkeypatch):
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    stream = BytesIO()
    writer.write(stream)
    raw = stream.getvalue()
    sha = content_digest(raw)
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "report.pdf").write_bytes(raw)
    originals = Originals({"sources": {sha: {"file": "sources/report.pdf", "sha256": sha}},
                           "as_of_date": "2026-11-26"}, tmp_path)
    parser = pypdf.PdfReader
    called = []

    def count(source):
        called.append(1)
        return parser(source)

    monkeypatch.setattr(pypdf, "PdfReader", count)
    assert originals.pages(sha) == public_document(raw, {}, "006730", "季度报告")[0] == [""]
    assert shared_extraction.pdf_pages(raw, maximum=180) == [""]
    assert called == [1]
    with pytest.raises(ValueError, match="SHARED_PDF_PAGE_LIMIT"):
        shared_extraction.pdf_pages(raw, maximum=0)


def test_only_same_recipe_and_parameters_reuse_extraction():
    calls = []

    @shared_extraction.shared_parser("holdings-test-v1")
    def extract(pages, *, scope="all"):
        calls.append(scope)
        return {"holdings": [*pages], "scope": scope}

    first = extract(["one"])
    first["holdings"].append("must not be saved")
    assert extract(["one"], scope="all") == {"holdings": ["one"], "scope": "all"}
    assert extract(["one"], scope="top-ten")["scope"] == "top-ten"
    assert calls == ["all", "top-ten"]
