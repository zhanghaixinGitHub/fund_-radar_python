"""测试用独立的提取缓存、对象和长路径归档，避免样本进入业务目录。"""

import pytest
from app.services import daily_shared_inputs, fund_materials_store, shared_extraction


@pytest.fixture(autouse=True)
def isolated_shared_extraction(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.getbasetemp()
    monkeypatch.setattr(shared_extraction, "ROOT", base / "shared-extraction")
    monkeypatch.setattr(daily_shared_inputs, "STORE_ROOT", base / "daily-shared-inputs")
    # 路径超过 210 个字符时，versioned_save 会改用 PROJECT 下的短归档名。
    monkeypatch.setattr(fund_materials_store, "PROJECT", base / "material-history")
