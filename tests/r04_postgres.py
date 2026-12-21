"""Short-lived R04 rehearsal. No application settings, project volumes or dump files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.exc import OperationalError

_TMPFS = {
    "/var/lib/postgresql/data": "rw,noexec,nosuid,size=160m",
    "/var/run/postgresql": "rw,size=8m",
    "/tmp": "rw,size=8m",
}


def _docker(*args: str, data: bytes | None = None, password: str | None = None) -> bytes:
    env = os.environ.copy()
    if password is not None:
        env["POSTGRES_PASSWORD"] = password
    result = subprocess.run(
        ["docker", *args],
        env=env,
        input=data,
        capture_output=True,
        timeout=45,
    )
    if result.returncode:
        # Never include a database dump, server diagnostics or credentials in test output.
        raise RuntimeError(f"R04 docker {args[0]} failed ({result.returncode})")
    return result.stdout


def _verify_container(container: str, name: str) -> int:
    # Avoid inspecting Config.Env: it contains the short-lived bootstrap password.
    fields = ("Name", "HostConfig", "Mounts", "NetworkSettings.Ports")
    template = "\n".join("{{json ." + field + "}}" for field in fields)
    raw = _docker("inspect", "--type=container", "--format", template, container)
    actual, config, mounts, ports = map(json.loads, raw.splitlines())
    bindings = ports.get("5432/tcp") or []
    if (
        actual != "/" + name
        or not config["AutoRemove"]
        or not config["ReadonlyRootfs"]
        or config["LogConfig"]["Type"] != "none"
        or config["Tmpfs"] != _TMPFS
        or any(m["Type"] != "tmpfs" or m["Destination"] not in _TMPFS for m in mounts)
        or set(ports) != {"5432/tcp"}
        or len(bindings) != 1
        or bindings[0]["HostIp"] != "127.0.0.1"
    ):
        raise RuntimeError("R04 container isolation check failed")
    return int(bindings[0]["HostPort"])


class _Database:
    def __init__(self, container: str, port: int, password: str) -> None:
        self._container = container
        self._restored: list[Engine] = []
        url = URL.create(
            "postgresql+psycopg",
            username="postgres",
            password=password,
            host="127.0.0.1",
            port=port,
            database="postgres",
        )
        self.engine = create_engine(url, hide_parameters=True, connect_args={"connect_timeout": 2})

    def wait_ready(self, name: str) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                with self.engine.connect() as connection:
                    identity = connection.exec_driver_sql(
                        "SELECT current_setting('cluster_name'), current_setting('server_version_num')"
                    ).one()
                    if tuple(identity) != (name, "160014"):
                        raise RuntimeError("R04 PostgreSQL identity mismatch")
                    return
            except OperationalError:
                time.sleep(0.25)
        raise RuntimeError("R04 PostgreSQL startup timed out")

    def restore(self) -> tuple[Engine, int, str]:
        """Restore a custom-format in-memory dump into a fresh database on this instance."""
        destination = "r04_restore_" + uuid4().hex
        blob = _docker("exec", "-u", "postgres", self._container, "pg_dump", "-Fc", "postgres")
        if not blob.startswith(b"PGDMP"):
            raise RuntimeError("Invalid R04 dump header")
        _docker("exec", "-u", "postgres", self._container, "createdb", destination)
        _docker(
            "exec",
            "-i",
            "-u",
            "postgres",
            self._container,
            "pg_restore",
            "--exit-on-error",
            "--single-transaction",
            "--dbname",
            destination,
            data=blob,
        )
        engine = create_engine(
            self.engine.url.set(database=destination),
            hide_parameters=True,
            connect_args={"connect_timeout": 2},
        )
        self._restored.append(engine)
        return engine, len(blob), hashlib.sha256(blob).hexdigest()

    def dispose(self) -> None:
        for engine in [*self._restored, self.engine]:
            engine.dispose()


@contextmanager
def isolated_postgres() -> Iterator[_Database]:
    name = "r04-pg-" + uuid4().hex
    password = secrets.token_urlsafe(32)
    mounts = [arg for path, options in _TMPFS.items() for arg in ("--tmpfs", f"{path}:{options}")]
    container = (
        _docker(
            "run",
            "-d",
            "--name",
            name,
            "--pull=never",
            "--rm",
            "--read-only",
            *mounts,
            "--log-driver",
            "none",
            "--publish",
            "127.0.0.1::5432",
            "--env",
            "POSTGRES_PASSWORD",
            "postgres:16.14-alpine",
            "-c",
            f"cluster_name={name}",
            "-c",
            "shared_buffers=16MB",
            "-c",
            "max_wal_size=64MB",
            "-c",
            "min_wal_size=32MB",
            password=password,
        )
        .decode("ascii")
        .strip()
    )
    if not re.fullmatch("[0-9a-f]{64}", container):
        raise RuntimeError("Invalid R04 container ID")
    try:
        database = _Database(container, _verify_container(container, name), password)
        try:
            database.wait_ready(name)
            yield database
        finally:
            database.dispose()
    finally:
        _docker("stop", "--time", "3", container)
