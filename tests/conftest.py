"""测试用独立的提取缓存，避免样本进入业务目录。"""

import pytest
from app.services import shared_extraction


@pytest.fixture(autouse=True)
def isolated_shared_extraction(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(shared_extraction, "ROOT", tmp_path_factory.getbasetemp() / "shared-extraction")
