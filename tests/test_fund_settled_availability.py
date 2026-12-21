"""隔离核对已到可用日的份额、原批兼容和 Java 单独切换回执。"""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from app.commands import fund_008888_trial as trial
from app.services import fund_002112_trial_account as debon
from app.services import fund_008888_account as chip
from app.services import fund_ready_account as accounts
from app.services.direction_1d_protocol import digest

from test_fund_002112_trial_account import _row as debon_row
from test_fund_008888_account import _row as chip_row

AT = datetime.fromisoformat("2026-12-20T00:30:00+08:00")


@pytest.mark.parametrize("module,fixture", [(chip, chip_row), (debon, debon_row)])
@pytest.mark.parametrize("mature,sell,available,review", [
    ("8.25", "1", True, False), ("0", "0", False, False), ("1", "1", False, False),
    ("0", "1", False, True), (None, "0", False, True), ("11", "0", False, True),
    ("-1", "0", False, True), ("NaN", "0", False, True), ("bad", "0", False, True),
])
def test_net_sellable_deducts_only_live_sells(module, fixture, mature, sell, available, review):
    row = fixture()
    row["snapshot"].update(shares="10", availableShares=mature, frozenShares="8")
    row["orders"][1]["shares"] = sell
    token = digest([module.CODE, row["snapshot"], row["updated_at"]])
    result = module._inspect(row, token, AT, settled=True)
    assert result["available"] is available
    assert ("AVAILABILITY_REVIEW" in result["pending"]) is review
    if not review:
        assert result["unavailable_lots"] is True
    assert "shares" not in json.dumps(result)
    row["issue"] = "数据待核"
    assert not module._inspect(row, token, AT, settled=True)["available"]


@pytest.mark.parametrize("module", [chip, debon])
def test_original_cutoff_not_readback_clock_selects_account_rule(module, monkeypatch, tmp_path):
    reader = accounts.AccountReaders(tmp_path, clock=lambda: AT + timedelta(days=1))
    scope = SimpleNamespace(fund_code=module.CODE)
    monkeypatch.setattr(accounts, "_holdings", lambda owner, code: {module.CODE: {"version": "base"}})
    monkeypatch.setattr(module, "bind", lambda owner, positions, t, **kwargs: (kwargs, {}))
    assert reader._execution_holdings(scope, "owner", AT - timedelta(days=1)) == {}
    assert reader._execution_holdings(scope, "owner", AT) == {"settled": True}


@pytest.mark.parametrize("bad", ["none", "prior", "same_process", "listener", "day", "unhealthy", "class", "wrong_jar"])
def test_versioned_switch_must_preserve_peer_listeners_and_restore_new_account_code(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(trial, "now", lambda: AT)
    monkeypatch.setattr(trial, "REPORTS", tmp_path)
    old, new = digest("a"), digest("b")
    path = tmp_path / "2026-12-19" / f"java-switch-{new}.json"
    path.parent.mkdir()
    steps = []
    for i, (mode, sha) in enumerate((("Reuse", new), ("Previous", old), ("Previous", new))):
        name = "fund-core-sha256-" + sha + ".jar"
        steps.append(dict(mode=mode, sha256=sha, healthy=True, checked_at=(AT - timedelta(hours=3-i)).isoformat(),
                          filename=name, history=dict(current=sha, previous=old if sha == new else new),
                          java_pid=100 + i, created=456 + i, package_write=dict(publishedBytes=0),
                          other_listeners=dict(python=dict(pid=30, created=2), vue=dict(pid=23, created=3)),
                          services=[dict(Service=k, Healthy=True, Running=True,
                                         RuntimeJar=name if k == "java" else None)
                                    for k in ("python", "vue", "java")]))
    if bad == "prior":
        steps[1]["history"]["previous"] = old
    if bad == "same_process":
        steps[-1] = deepcopy(steps[0])
        steps[-1].update(mode="Previous", checked_at=(AT - timedelta(hours=1)).isoformat())
    if bad == "listener":
        steps[1]["other_listeners"]["vue"]["pid"] = 8080
    if bad == "day":
        steps[-1]["checked_at"] = AT.isoformat()
    if bad == "unhealthy":
        steps[1]["services"][0]["Running"] = False
    if bad == "wrong_jar":
        steps[1]["services"][2]["RuntimeJar"] = steps[0]["filename"]
    path.write_text(json.dumps(dict(version="JAVA_SWITCH_V1", java_only=True,
                                    rollback_exercised=True, steps=steps)), encoding="utf-8")
    assert trial._switch(new, old, settled=bad != "class")[0] == ("VERIFIED" if bad == "none" else "INVALID")


def test_new_rule_requires_both_consumers_and_calculator(tmp_path):
    name = "fund-core-20261219-095900-123.jar"
    with ZipFile(tmp_path / name, "w") as jar:
        jar.writestr(trial.POLICY + ".class", b"chipCoverage")
        jar.writestr(trial.POLICY + "$ChipCoverage.class", b"ESTIMATED")
        for item in trial.SETTLED_CLASSES[:-1]:
            jar.writestr(item, b"sellableShares")
    assert not trial._package(tmp_path, name)["settled_availability"]
    with ZipFile(tmp_path / name, "a") as jar:
        jar.writestr(trial.SETTLED_CLASSES[-1], b"sellableShares")
    assert trial._package(tmp_path, name)["settled_availability"]
