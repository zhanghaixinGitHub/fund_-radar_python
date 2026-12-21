"""R04 只在隔离的 SQLite 库验证写入复用、失败回滚和历史读取。"""

import io
import json
import zipfile
import zlib
from pathlib import Path

import pytest
from app.models.material_content import MaterialContent, MaterialLocation, MaterialPageRepresentation
from app.services import material_content as store
from sqlalchemy import create_engine, event, func, select, update


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "PROJECT", tmp_path)
    engine = create_engine("sqlite://")
    for table in (MaterialContent, MaterialLocation, MaterialPageRepresentation):
        table.__table__.create(engine)
    try:
        yield store.MaterialRepository(engine)
    finally:
        engine.dispose()


def _count(repo, model):
    with repo.engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(model))


def _replace(repo, key, **fields):
    with repo.engine.begin() as connection:
        connection.execute(update(MaterialContent).where(MaterialContent.source_hash == key).values(**fields))


def _archive(name, data):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, data)
    return buffer.getvalue()


def test_reuse_skips_payload_writes_and_preserves_hold_and_receipt(repo, tmp_path, monkeypatch):
    value = store.extract(b"same version", ".txt")
    path = tmp_path / "a.txt"
    repo.put(path, value)
    repo.page(value.source_hash, "TEXT_V1", 0, "same version")
    repo.certify([path], "c" * 64)
    with repo.engine.begin() as connection:
        connection.execute(update(MaterialLocation).values(retention_hold=True))
    monkeypatch.setattr(store.zlib, "compress", lambda *_: pytest.fail("复用不能再次压缩整份正文"))
    repo.put(path, value)
    repo.put(tmp_path / "b.txt", value)
    assert repo.page(value.source_hash, "TEXT_V1", 0, "same version") == "same version"
    assert _count(repo, MaterialContent) == _count(repo, MaterialPageRepresentation) == 1
    assert _count(repo, MaterialLocation) == 2
    with repo.engine.connect() as connection:
        row = connection.execute(select(MaterialLocation.__table__).where(MaterialLocation.location == str(path))).one()
        assert row.retention_hold and row.verification == "c" * 64


@pytest.mark.parametrize(
    "change",
    [
        {"extractor_version": "UNREADABLE_VERSION"},
        {"source_size": 99},
        {"format": "PDF"},
        {"complete": False},
        {"issue": "OTHER"},
        {"content_hash": "0" * 64},
        {"extracted_data": zlib.compress(b"wrong")},
        {"extracted_data": b"truncated"},
    ],
)
def test_conflict_leaves_old_alias_and_proof_intact(repo, tmp_path, change):
    path = tmp_path / "old.txt"
    old = repo.put(path, store.extract(b"old", ".txt"))
    repo.certify([path], "a" * 64)
    new = repo.put(tmp_path / "new.txt", store.extract(b"new", ".txt"))
    _replace(repo, new.source_hash, **change)
    with pytest.raises(ValueError, match="MATERIAL_"):
        repo.put(path, new)
    assert repo.get(path, fresh=True).source_hash == old.source_hash
    with repo.engine.connect() as connection:
        assert (
            connection.scalar(select(MaterialLocation.verification).where(MaterialLocation.location == str(path)))
            == "a" * 64
        )


@pytest.mark.parametrize("suffix", [b"tail", zlib.compress(b"another")])
def test_strict_streams_block_binding_and_page_reuse(repo, tmp_path, suffix):
    value = repo.put(tmp_path / "old", store.extract(b"version", ".txt"))
    _replace(repo, value.source_hash, extracted_data=zlib.compress(store.encoded(value.extracted)) + suffix)
    with pytest.raises(ValueError, match="CONTENT_MISMATCH"):
        repo.link(tmp_path / "other", value.source_hash)
    with pytest.raises(ValueError, match="CONTENT_MISMATCH"):
        repo.get(source_hash=value.source_hash)
    with pytest.raises(ValueError, match="CONTENT_MISMATCH"):
        repo.put(tmp_path / "third", value)
    assert _count(repo, MaterialLocation) == 1
    with pytest.raises(ValueError, match="PAGE_COMPRESSED_STREAM_INVALID"):
        store.decompress_page(zlib.compress(b"page") + suffix)


def test_metadata_reuse_streams_source_and_checks_size_and_compressed_content(repo, tmp_path, monkeypatch):
    raw = b"x" * (1024 * 1024 + 16)
    value = repo.put(tmp_path / "old", store.extract(raw, ".txt"))
    path = tmp_path / "other.txt"
    path.write_bytes(raw)
    monkeypatch.setattr(Path, "read_bytes", lambda *_: pytest.fail("已提取原件不能整体载入"))
    monkeypatch.setattr(repo, "get", lambda *_args, **_kwargs: pytest.fail("元数据路径不能构建正文对象"))
    assert repo.ingest(path, metadata_only=True).source_hash == value.source_hash
    _replace(repo, value.source_hash, source_size=1)
    with pytest.raises(ValueError, match="IMMUTABLE_EXTRACTION_CONFLICT"):
        repo.ingest(path, metadata_only=True)
    _replace(repo, value.source_hash, source_size=len(raw), extracted_data=zlib.compress(b"corrupt"))
    with pytest.raises(ValueError, match="CONTENT_MISMATCH"):
        repo.ingest(path, metadata_only=True)


@pytest.mark.parametrize("metadata_only", [True, False])
def test_bad_docx_page_cannot_switch_alias(repo, tmp_path, metadata_only, monkeypatch):
    raw = _archive(
        "word/document.xml",
        (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>test</w:t></w:r></w:p></w:body></w:document>"
        ),
    )
    first, second = tmp_path / "a.docx", tmp_path / "b.docx"
    first.write_bytes(raw)
    second.write_bytes(raw)
    doc = repo.ingest(first)
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "read_bytes", lambda *_: pytest.fail("同版 DOCX 不应再次整份载入"))
        assert repo.ingest(first, metadata_only=True).content_hash == doc.content_hash
    old = repo.put(second, store.extract(b"old", ".txt"))
    with repo.engine.begin() as connection:
        connection.execute(update(MaterialPageRepresentation).values(extracted_text=zlib.compress(b"wrong")))
    with pytest.raises(ValueError, match="PAGE_CONTENT_MISMATCH"):
        repo.ingest(second, metadata_only=metadata_only)
    assert repo.get(second).source_hash == old.source_hash
    assert repo.get(first).source_hash == doc.source_hash
    # 即使错误页面具有自洽的摘要，也必须与同一版本实际提取的内容一致。
    with repo.engine.begin() as connection:
        connection.execute(
            update(MaterialPageRepresentation).values(
                extracted_text=zlib.compress(b"{}"), content_hash=store.checksum(b"{}")
            )
        )
    with pytest.raises(ValueError, match="PAGE_CONTENT_MISMATCH"):
        repo.ingest(second, metadata_only=metadata_only)
    assert repo.get(second).source_hash == old.source_hash


def test_page_checks_existing_xz_and_different_engine_is_a_new_version(repo, tmp_path):
    value = repo.put(tmp_path / "item", store.extract(b"text", ".txt"))
    repo.page(value.source_hash, "ENGINE_V1", 0, "text")
    with repo.engine.begin() as connection:
        connection.execute(update(MaterialPageRepresentation).values(extracted_text=store.compress_page(b"text")))
    assert repo.page(value.source_hash, "ENGINE_V1", 0, "text") == "text"
    with pytest.raises(ValueError, match="PAGE_CONTENT_MISMATCH"):
        repo.page(value.source_hash, "ENGINE_V1", 0, "conflict")
    assert repo.page(value.source_hash, "ENGINE_V2", 0, "new") == "new"
    assert _count(repo, MaterialPageRepresentation) == 2


def test_interruption_rolls_back_parent_child_and_location(repo, tmp_path):
    value = store.extract(_archive("member.json", json.dumps({"n": 1})), ".zip")

    @event.listens_for(repo.engine, "before_cursor_execute")
    def fail_parent(_connection, _cursor, sql, params, *_args):
        if sql.startswith("INSERT INTO material_source_location") and value.source_hash in params:
            raise RuntimeError("INTERRUPTED")

    with pytest.raises(RuntimeError, match="INTERRUPTED"):
        repo.put(tmp_path / "source.zip", value)
    assert _count(repo, MaterialContent) == _count(repo, MaterialLocation) == 0


def test_failed_placeholder_repair_cannot_mutate_history(repo, tmp_path):
    raw = b"# source"
    path = tmp_path / "notice.md"
    path.write_bytes(raw)
    initial = repo.put(tmp_path / "old", store.opaque_content(raw, ".md", "ValueError"))
    _replace(repo, initial.source_hash, extracted_data=zlib.compress(store.encoded(initial.extracted)) + b"tail")
    with pytest.raises(ValueError, match="CONTENT_MISMATCH"):
        repo.ingest(path, metadata_only=True)
    assert repo.metadata(source_hash=initial.source_hash).content_hash == initial.content_hash
    assert repo.metadata(path=path) is None
