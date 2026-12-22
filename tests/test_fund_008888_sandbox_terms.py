"""公开条款与个人回执分开验证。测试只访问临时目录内的网页样本。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.services import fund_008888_sandbox_identity as identity
from app.services import fund_008888_sandbox_terms as terms
from app.services.direction_1d_protocol import digest
from app.services.fund_daily_scope import select_single_holding
from app.services.fund_exposure_common import read, save
from app.services.prediction_window_v2 import window

AT = datetime.fromisoformat("2026-12-21T10:20:40+08:00")
SALES = (f'<title>{terms.NAME}详情</title><div id="codetext">（基金代码：008888）</div>'
         '<div><div class="st">交易状态</div>开放申购</div>'
         f'<div class="middle-cont"><div class="item">{terms.AGENT}</div></div>').encode("gb18030")
CALENDAR = """更新日期:2026-04-22
<table><tr><th>产品份额代码</th><th>产品份额简称</th><th>申购-当日可否交易</th><th>赎回-当日可否交易</th>
<th>1</th><th>2</th><th>3</th><th>限制-当日可否交易</th></tr>
<tr><td>008888</td><td>华夏国证半导体芯片ETF联接C</td><td>开放</td><td>暂停</td><td>1</td><td>2</td>
<td>3</td><td>-</td></tr></table>""".encode()
ANT = (terms.AGENT + "支付宝App风险不匹配需主动对风险进行确认后方可继续").encode()


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setattr(identity, "BASE", tmp_path / ".local-runs")
    monkeypatch.setattr(terms, "check_storage", lambda: None)
    monkeypatch.setattr(terms, "now", lambda: AT)
    batch = identity.folder("2026-12-21", "terms-case") / "batch"
    start = (AT - timedelta(minutes=3)).isoformat()
    state = dict(scope=["008888"], scope_hash=digest(["008888"]), owner_user_id="fixture",
                 supplement_run_id="job", scope_selection=select_single_holding("008888", ["008888"]),
                 window=window(AT), checked_at=start, created_at=start, sandbox_008888="FRESH_V1",
                 formal=False, published=False)
    save(batch / "run.json", state)
    save(batch / "supplement-funds/008888.json", dict(day=start[:10], fund_code="008888", items=[
        dict(field="advice_conditions", status="REVIEW_REQUIRED")]))
    pages = dict(sales=SALES, calendar=CALENDAR, ant=ANT)
    seen = []

    def fetch(client, key):
        seen.append(key)
        return pages.get(key)

    monkeypatch.setattr(terms, "_fetch", fetch)
    return batch, state, pages, seen


def test_historical_row_and_public_information_are_not_personal_proof(case):
    batch, state, _, seen = case
    first = terms.collect(batch, state, guard=lambda: None)
    assert seen == list(terms.URLS) and not first["verified"] and first["sales_institution"] is None
    assert first["listed_sales_institution"] == terms.AGENT and len(first["missing"]) == 5
    assert "开放申购" in first["checks"]["subscription"]["result"]
    assert "历史资料" in first["checks"]["redemption"]["result"]
    assert first["evidence"][1]["facts"]["redemption"] == "暂停"
    assert not first["execution_approved"] and not first["prediction_input"] and not first["formal"]
    assert not first["reference_available"]
    assert terms.collect(batch, state, guard=pytest.fail) == first and seen == list(terms.URLS)
    assert read(batch / "run.json") == state
    assert not terms.public_review(batch, state)["stage_ready"]


@pytest.mark.parametrize("kind", ["wrong_product", "future", "wrong_column", "empty", "redirect"])
def test_invalid_pages_remain_evidence_gaps(case, kind):
    batch, state, pages, _ = case
    pages["calendar"] = {
        "wrong_product": CALENDAR.replace(b"008888", b"008887"),
        "future": CALENDAR.replace(b"04-22", b"12-22"),
        "wrong_column": CALENDAR.replace("赎回-".encode(), "转出-".encode()),
        "empty": None, "redirect": b"<html>login</html>",
    }[kind]
    result = terms.collect(batch, state, guard=lambda: None)
    assert result["evidence"][1]["status"] == "UNAVAILABLE"
    assert result["checks"]["redemption"]["status"] == "PENDING"
    assert not result["verified"]


@pytest.mark.parametrize("corruption", ["raw", "report", "binding", "url", "timestamp"])
def test_wrong_origin_or_version_cannot_be_replayed(case, corruption):
    batch, state, _, _ = case
    terms.collect(batch, state, guard=lambda: None)
    root = batch / "public-terms"
    packet = read(root / "receipt.json")
    match corruption:
        case "raw":
            (root / "sales.html").write_bytes(b"changed")
        case "report":
            packet["report"]["verified"] = True
        case "binding":
            packet["binding"] = digest("another account")
        case "url":
            packet["requests"][0]["url"] = "https://example.com"
        case "timestamp":
            packet["requests"][0]["received_at"] = (AT - timedelta(days=2)).isoformat()
    save(root / "receipt.json", packet, replace=True)
    with pytest.raises(ValueError, match="FRESH_TERMS"):
        terms.verify(batch, state)


def test_help_is_separate_and_does_not_turn_transfer_into_arrival(case):
    batch, state, pages, seen = case
    first = terms.collect(batch, state, guard=lambda: None)
    pages["fee_help"] = "content: '登录支付宝客户端进入基金详情页【交易规则】即可查看基金相关费率'".encode("gb18030")
    pages["platform_help"] = "content: '蚂蚁财富是一站式理财服务平台，支付宝是第三方支付平台。'".encode("gb18030")
    pages["manager_help"] = ("其他普通股票型、混合型、指数型基金赎回款在T+3划出，还有的基金赎回款划出时间特殊。"
                             "赎回确认日减去申购或转入的确认日对应持有天数就是持有期").encode()
    extra = terms.collect_help(batch, state, guard=lambda: None)
    assert extra["evidence"][-1]["facts"]["channel_arrival"] is None
    assert extra["evidence"][-3]["facts"]["scope"] == "INSTRUCTIONS_ONLY"
    assert seen == list(terms.URLS) + list(terms.HELP)
    assert terms.verify(batch, state) == first
    assert terms.collect_help(batch, state, guard=pytest.fail) == extra


def test_no_new_network_after_deadline(case, monkeypatch):
    batch, state, _, seen = case
    monkeypatch.setattr(terms, "now", lambda: AT + timedelta(hours=1))
    with pytest.raises(ValueError, match="TERMS_WINDOW"):
        terms.collect(batch, state, guard=lambda: None)
    assert not seen and not (batch / "public-terms").exists()


@pytest.mark.parametrize("code", [200, 301, 503])
def test_fetch_only_accepts_public_html(code):
    def response(request):
        assert str(request.url) == terms.URLS["sales"]
        return httpx.Response(code, headers={"content-type": "text/html"}, content=SALES)

    with httpx.Client(transport=httpx.MockTransport(response)) as client:
        assert terms._fetch(client, "sales") == (SALES if code == 200 else None)


def test_complete_public_rules_still_leave_five_individual_checks():
    observations = [dict(id="sales", status="OBSERVED", received_at=AT.isoformat(),
                         facts=dict(subscription="开放申购", listed=True))]
    info = terms._report(SimpleNamespace(cutoff=AT.isoformat(), keys=lambda: {"batch": "test"}),
                         dict(fees="申购费为零。", limits="代销另核。", settlement="T+7日内划款。"),
                         {"id": "prospectus"}, observations)
    assert info["reference_available"] and not info["verified"] and len(info["missing"]) == 5
    assert "T+7日内划款" in info["checks"]["settlement"]["result"]
    assert "申购费为零" in info["checks"]["fees"]["result"]
