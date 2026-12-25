"""旧方向研究的独立网络出口也必须按实际请求校验权限和免费额度。"""

import json
from datetime import date, datetime
from importlib import import_module
from types import SimpleNamespace

import httpx
import pytest
from app.integrations import tushare_access
from app.integrations.tushare_access import TushareAccessDenied
from pydantic import SecretStr

DAY = date(2026, 9, 16)
T, U = DAY.isoformat(), "2026-09-17"


@pytest.fixture(autouse=True)
def isolated_quota(monkeypatch, tmp_path):
    monkeypatch.setattr(tushare_access, "ROOT", tmp_path / "budget")


def _offline(monkeypatch, name):
    module = import_module("app." + name)
    settings = SimpleNamespace(tushare_api_url="https://api.tushare.pro", tushare_token=SecretStr("test-only"))
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(httpx, "Client", lambda **kw: pytest.fail("禁止建立真实网络客户端"))
    return module


@pytest.mark.parametrize(
    "module,method,args",
    [
        ("integrations.tushare_overnight", "fetch_spx", (DAY, DAY)),
        ("integrations.tushare_sprint_adjusted_nav", "fetch_adjusted_nav", ("008888.OF", DAY, DAY)),
        ("integrations.tushare_sprint_convertible", "fetch_convertible", ("000832.CSI", DAY, DAY)),
        ("integrations.tushare_sprint_food", "fetch_food", ("930653.CSI", DAY, DAY)),
        ("integrations.tushare_sprint_hk", "fetch_hk", ("HSI", DAY, DAY)),
        ("integrations.tushare_sprint_ixic", "fetch_ixic", (DAY, DAY)),
        ("integrations.tushare_sprint_margin", "fetch_margin", (DAY, DAY)),
        ("integrations.tushare_sprint_sector", "fetch_sector", ("399998.SZ", DAY, DAY)),
        ("integrations.tushare_sprint_shibor", "fetch_shibor", (DAY, DAY)),
        ("integrations.tushare_sprint_style", "fetch_style", ("RUT", DAY, DAY)),
        ("integrations.tushare_sprint_us_tycr", "fetch_us_tycr", (DAY, DAY)),
        ("services.direction_1d_independent_data", "fetch_index", ("000300.SH", DAY, DAY)),
        ("services.direction_1d_sprint_futures_member_live", "fetch", ({"api_name": "fut_holding", "params": {}},)),
        ("services.direction_1d_sprint_stock_moneyflow_live", "fetch", (T,)),
        ("services.direction_1d_sprint_stock_moneyflow_live_v2", "fetch", (T,)),
    ],
)
def test_denied_before_connecting(monkeypatch, module, method, args):
    client = _offline(monkeypatch, module)
    if method == "fetch_index":
        monkeypatch.setattr(client.protocol, "now", lambda: datetime.fromisoformat(U + "T08:14:00+08:00"))
    with pytest.raises(TushareAccessDenied):
        getattr(client, method)(*args)


@pytest.mark.parametrize("module", ["current_basis_data", "futures_curve_data", "option_position_data"])
def test_denied_capture_preserves_gap_without_retry(monkeypatch, tmp_path, module):
    client = _offline(monkeypatch, "services.direction_1d_sprint_" + module)
    monkeypatch.setattr(client, "live_root", lambda: tmp_path)
    monkeypatch.setattr(client.base, "now", lambda: datetime.fromisoformat(U + "T08:14:00+08:00"))
    result = client.capture(T, U, "plan")
    assert not result["available"] and result["errors"]
    errors = list(tmp_path.rglob("*error*.json")) + list((tmp_path / U / "errors").glob("*.json"))
    assert len(errors) == 1 and client.base.read(errors[0])["exception_type"] == "TushareAccessDenied"
    monkeypatch.setattr(client, "reserve_free", lambda *_: pytest.fail("不得重试停用接口"))
    assert client.capture(T, U, "plan") == result
    assert not list(tmp_path.rglob("raw*"))


def test_daily_checks_the_exact_query_once_before_transport(monkeypatch):
    original = httpx.Client
    client = _offline(monkeypatch, "services.direction_1d_sprint_stock_breadth_live")
    calls = []

    def respond(request):
        payload = json.loads(request.content)
        quota = json.loads((tushare_access.ROOT / "tushare-free.json").read_text(encoding="utf-8"))
        calls.append((payload["api_name"], payload["params"], quota["count"]))
        return httpx.Response(200, content=b"{}")

    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    assert client.fetch(T) == (b"{}", 200)
    assert calls == [("daily", {"trade_date": "20260916"}, 1)]


def test_daily_quota_denial_never_opens_network(monkeypatch):
    client = _offline(monkeypatch, "services.direction_1d_sprint_stock_breadth_live")
    monkeypatch.setattr(tushare_access, "PER_DAY", 0)
    with pytest.raises(TushareAccessDenied, match="FREE_DAILY_LIMIT"):
        client.fetch(T)


def test_adjustment_cannot_bypass_stock_daily_policy(monkeypatch):
    client = _offline(monkeypatch, "services.direction_1d_sprint_stock_breadth_live")
    query = client.query(T)
    query["params"]["adj"] = "qfq"
    monkeypatch.setattr(client, "query", lambda _day: query)
    with pytest.raises(TushareAccessDenied, match="PAID_API_DISABLED"):
        client.fetch(T)
    assert not tushare_access.ROOT.exists()
