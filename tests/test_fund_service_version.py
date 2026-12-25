"""隔离常驻代码、真实入口的先后顺序和受管 Java 版本，不启停本机服务。"""

import json
import os
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from app.commands import fund_daily_joint as joint
from app.commands import fund_daily_start_check as start
from app.core import service_version as version
from app.core.config import get_settings
from fastapi.testclient import TestClient
from pydantic import SecretStr

SHA = "a" * 64
AT = datetime.fromisoformat("2026-12-24T00:35:00+08:00")


def test_authenticated_version_is_frozen_even_if_disk_changes(monkeypatch):
    from app.main import create_application, market_runtime_version

    monkeypatch.setenv("AI_SERVICE_TOKEN", "service-test")
    get_settings.cache_clear()
    try:
        loaded = market_runtime_version()
        orig = Path.read_bytes

        def changed(path):
            return orig(path) + (b"\n# changed\n" if path.name == "prediction_review_v2_publication.py" else b"")

        monkeypatch.setattr(Path, "read_bytes", changed)
        assert version.python_version() != loaded
        assert market_runtime_version() == loaded
        with TestClient(create_application()) as client:
            endpoint = "/internal/v1/runtime-version"
            assert client.get(endpoint).status_code == 403
            headers = {"X-Service-Token": "service-test"}
            assert client.get(endpoint, headers={**headers, "Origin": "https://example.invalid"}).status_code == 403
            response = client.get(endpoint, headers=headers)
            assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"version": version.VERSION, "sha256": loaded, "pid": os.getpid()}
    finally:
        get_settings.cache_clear()


def test_in_memory_stale_publication_is_refused_at_import(monkeypatch):
    from app.services import prediction_review_v2_publication as publication

    monkeypatch.setattr(publication, "_publish", lambda *_: None)
    path = Path(publication.__file__).resolve()
    with pytest.raises(RuntimeError, match="RUNTIME_MODULE_STALE"):
        version._check_loaded("services.prediction_review_v2_publication", path, path.read_bytes(), ["_publish"])


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setattr(version, "WORKSPACE", tmp_path)
    monkeypatch.setattr(version, "python_version", lambda: SHA)
    runtime = tmp_path / "03-python/.local-runs/workspace-runtime"
    runtime.mkdir(parents=True)
    java = tmp_path / "02-java"
    build = java / "target/fund-core-0.1.0-SNAPSHOT.jar"
    build.parent.mkdir(parents=True)
    prefix = Path("com/fundradar/core")
    with ZipFile(build, "w") as jar:
        for name in (*version.JAVA_TYPES, "advice/HoldingAdviceInputs$Snapshot"):
            source = java / "src/main/java" / prefix / (name.split("$")[0] + ".java")
            source.parent.mkdir(parents=True, exist_ok=True)
            if not source.exists():
                source.write_bytes(b"source")
            target = java / "target/classes" / prefix / (name + ".class")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(name.encode())
            jar.write(target, "BOOT-INF/classes/" + target.relative_to(java / "target/classes").as_posix())
    digest = sha256(build.read_bytes()).hexdigest()
    name = f"fund-core-sha256-{digest}.jar"
    (runtime / name).write_bytes(build.read_bytes())
    (runtime / "java-healthy.json").write_text(json.dumps({"current": digest}), encoding="utf-8")
    state = [{"name": "python", "listener": {"pid": 321}}, {"name": "java", "runtimeJar": name}]
    (runtime / "processes.json").write_text(json.dumps(state), encoding="utf-8")
    services = [
        dict(Service="python", Port=8000, Running=True, Healthy=True),
        dict(Service="java", Port=8080, Running=True, Healthy=True, RuntimeJar=name),
    ]
    monkeypatch.setattr(version, "_status", lambda: services)
    monkeypatch.setattr(version, "get_settings", lambda: SimpleNamespace(ai_service_token=SecretStr("service-test")))
    reply = {"version": version.VERSION, "sha256": SHA, "pid": 321}
    request = httpx.Request("GET", version.URL)
    response = SimpleNamespace(status=200)

    def fake_stream(method, url, **kwargs):
        assert method == "GET" and url == version.URL
        assert kwargs["trust_env"] is kwargs["follow_redirects"] is False
        assert kwargs["headers"] == {"X-Service-Token": "service-test"}
        from contextlib import nullcontext

        return nullcontext(httpx.Response(response.status, json=reply, request=request))

    monkeypatch.setattr(httpx, "stream", fake_stream)
    return SimpleNamespace(runtime=runtime, build=build, jar=runtime / name, digest=digest,
                           source=source, target=target, services=services, reply=reply, response=response)


def test_running_versions_match_without_writing(managed):
    before = {p: p.read_bytes() for p in managed.runtime.iterdir()}
    assert version.verify_running_services() == {"python": SHA, "java": managed.digest}
    assert before == {p: p.read_bytes() for p in managed.runtime.iterdir()}


@pytest.mark.parametrize("changed,reason", [
    ("legacy", "PYTHON_VERSION_UNSUPPORTED"), ("unavailable", "PYTHON_VERSION_UNAVAILABLE"),
    ("python", "PYTHON_VERSION_MISMATCH"), ("pid", "PYTHON_PROCESS_CHANGED"),
    ("java", "JAVA_PROCESS_CHANGED"), ("class", "JAVA_CLASS_MISMATCH"),
    ("source", "JAVA_REBUILD_REQUIRED"), ("unbuilt", "JAVA_REBUILD_REQUIRED"),
    ("jar", "JAVA_VERSION_MISMATCH"), ("target", "JAVA_VERSION_MISMATCH"),
    ("history", "JAVA_VERSION_MISMATCH"), ("offline", "SERVICE_UNHEALTHY"),
])
def test_stale_or_missing_stops_early(managed, changed, reason):
    if changed == "legacy":
        managed.response.status = 404
    elif changed == "unavailable":
        managed.response.status = 503
    elif changed == "python":
        managed.reply["sha256"] = "b" * 64
    elif changed == "pid":
        managed.reply["pid"] += 1
    elif changed == "java":
        managed.services[1]["RuntimeJar"] = "another.jar"
    elif changed == "class":
        managed.target.write_bytes(b"stale")
    elif changed == "source":
        at = managed.target.stat().st_mtime + 30
        os.utime(managed.source, (at, at))
    elif changed == "unbuilt":
        managed.target.with_name("HoldingAdviceInputs.class").unlink()
    elif changed == "jar":
        managed.jar.write_bytes(b"changed")
    elif changed == "target":
        managed.build.write_bytes(b"another")
    elif changed == "history":
        (managed.runtime / "java-healthy.json").write_text(json.dumps({"current": "f" * 64}), encoding="utf-8")
    elif changed == "offline":
        managed.services[0]["Healthy"] = False
    with pytest.raises(ValueError, match=f"^DAILY_START_{reason}$"):
        version.verify_running_services()


def test_service_change_during_check_is_refused(managed, monkeypatch):
    def status():
        (managed.runtime / "processes.json").write_text("[]", encoding="utf-8")
        return managed.services

    monkeypatch.setattr(version, "_status", status)
    with pytest.raises(ValueError, match="DAILY_START_SERVICE_CHANGED"):
        version.verify_running_services()


def test_unowned_listener_gets_no_version_request(managed, monkeypatch):
    managed.services[0]["Running"] = False
    monkeypatch.setattr(version, "_resident_python", lambda: pytest.fail("未确认端口归属不得查询版本"))
    with pytest.raises(ValueError, match="DAILY_START_SERVICE_UNHEALTHY"):
        version.verify_running_services()


def test_008888_stops_before_arm_and_before_submitting(monkeypatch, tmp_path, capsys):
    def stale():
        raise ValueError("DAILY_START_PYTHON_VERSION_MISMATCH")

    monkeypatch.setattr(start, "PROJECT", tmp_path)
    monkeypatch.setattr(joint, "PROJECT", tmp_path)
    monkeypatch.setattr(start, "_scheduled_session", lambda code: ("thread", AT))
    monkeypatch.setattr(start, "verify_running_services", stale)
    monkeypatch.setattr(joint, "run", lambda *_: pytest.fail("不得进入交付"))
    assert start.main(["--fund-code", "008888"]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "DAILY_START_PYTHON_VERSION_MISMATCH"}
    with pytest.raises(ValueError, match="DAILY_START_PYTHON_VERSION_MISMATCH"):
        joint.execute("submit")
    assert not (tmp_path / ".local-runs").exists()
