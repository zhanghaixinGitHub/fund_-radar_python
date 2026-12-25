"""测试用独立的提取缓存、对象和长路径归档，避免样本进入业务目录。"""

import pytest
from app.integrations import tushare_access
from app.services import daily_shared_inputs, fund_materials_store, shared_extraction


@pytest.fixture
def historical_tushare_http(historical_tushare, monkeypatch):
    """仅测试历史协议解析和退避。禁用真实 HTTP 传输，保留显式 MockTransport。"""
    import httpx

    def no_network(*args, **kwargs):
        pytest.fail("历史样本禁止联网")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(tushare_access, "reserve_free", lambda *args, **kwargs: None)


@pytest.fixture
def historical_tushare(monkeypatch):
    """仅供模拟旧授权的业务样本。真实发包仍执行免费策略。"""
    monkeypatch.setattr(tushare_access, "is_free", lambda api_name: True)


@pytest.fixture(autouse=True)
def isolated_shared_extraction(tmp_path_factory, request, monkeypatch):
    base = tmp_path_factory.getbasetemp()
    monkeypatch.setattr(tushare_access, "ROOT", base / "source-budgets" / str(id(request.node)))
    monkeypatch.setattr(shared_extraction, "ROOT", base / "shared-extraction")
    monkeypatch.setattr(daily_shared_inputs, "STORE_ROOT", base / "daily-shared-inputs")
    # 路径超过 210 个字符时，versioned_save 会改用 PROJECT 下的短归档名。
    monkeypatch.setattr(fund_materials_store, "PROJECT", base / "material-history")
