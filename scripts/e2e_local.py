"""Run the end-to-end suite against local uvicorn processes.

The suite normally runs through docker compose (see README). On a machine
without Docker this runner starts the same three ASGI apps as child
processes, points them at a reachable PostgreSQL 16 and Redis instance,
and then executes pytest. It also collects environment facts into
docs/checks/env-versions.txt.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CHECKS = ROOT / "docs" / "checks"

DEFAULT_DATABASE_URL = "postgresql+psycopg://gateway:gateway@127.0.0.1:5432/gateway"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_for(url: str, timeout: float, label: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if http_ok(url):
            return
        time.sleep(0.2)
    raise SystemExit(f"timed out waiting for {label} at {url}")


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def sync_dsn(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def ensure_database(url: str) -> str:
    """Create the target database when it does not exist yet."""
    import psycopg

    base = sync_dsn(url)
    try:
        with psycopg.connect(base, autocommit=True, connect_timeout=10) as conn:
            conn.execute("SELECT 1")
        return "existing"
    except psycopg.OperationalError as exc:
        message = str(exc)
        if "does not exist" not in message:
            raise SystemExit(f"cannot connect to PostgreSQL: {message}") from exc
    from urllib.parse import urlsplit

    parts = urlsplit(base)
    database = (parts.path or "/").lstrip("/")
    admin = base.replace(f"/{database}", "/postgres", 1)
    with psycopg.connect(admin, autocommit=True, connect_timeout=10) as conn:
        conn.execute(f'CREATE DATABASE "{database}"')
    return "created"


def collect_versions(database_url: str, redis_url: str) -> dict[str, Any]:
    import fastapi
    import httpx
    import psycopg
    import redis
    import sqlalchemy
    import uvicorn

    versions: dict[str, Any] = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "fastapi": fastapi.__version__,
        "uvicorn": uvicorn.__version__,
        "httpx": httpx.__version__,
        "sqlalchemy": sqlalchemy.__version__,
        "psycopg": psycopg.__version__,
        "redis_py": redis.__version__,
    }
    import pytest

    versions["pytest"] = pytest.__version__
    with psycopg.connect(sync_dsn(database_url), connect_timeout=10) as conn:
        versions["postgresql"] = conn.execute("SHOW server_version").fetchone()[0]
    client = redis.Redis.from_url(redis_url, socket_connect_timeout=10)
    info = client.info("server")
    versions["redis"] = info.get("redis_version")
    versions["mode"] = "local-uvicorn"
    return versions


def start(name: str, args: list[str], env: dict[str, str]) -> subprocess.Popen[str]:
    log = (CHECKS / f"process-{name}.log").open("w", encoding="utf-8")
    process = subprocess.Popen(
        args,
        cwd=str(ROOT),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        text=True,
    )
    process._gw_log = log  # type: ignore[attr-defined]
    return process


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.environ.get("E2E_DATABASE_URL", DEFAULT_DATABASE_URL))
    parser.add_argument("--redis-url", default=os.environ.get("E2E_REDIS_URL", DEFAULT_REDIS_URL))
    parser.add_argument("--pytest-args", default="tests/e2e")
    args = parser.parse_args()

    CHECKS.mkdir(parents=True, exist_ok=True)

    for port in (18080, 18081, 18082):
        if not port_free(port):
            raise SystemExit(f"port {port} is already in use")

    db_state = ensure_database(args.database_url)
    versions = collect_versions(args.database_url, args.redis_url)
    versions["database"] = db_state
    (CHECKS / "env-versions.txt").write_text(
        "\n".join(f"{key}: {value}" for key, value in versions.items()) + "\n", encoding="utf-8"
    )
    print("[env]", json.dumps(versions, ensure_ascii=False))

    base_env = os.environ.copy()
    base_env.update(
        {
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONPATH": str(ROOT),
            "GATEWAY_TEST_MODE": "true",
            "GATEWAY_REDIS_KEY_PREFIX": "gw2151:",
        }
    )

    mock_env = dict(base_env)
    gateway_env = dict(base_env)
    gateway_env.update(
        {
            "GATEWAY_DATABASE_URL": args.database_url,
            "GATEWAY_REDIS_URL": args.redis_url,
            "GATEWAY_PRIMARY_NAME": "primary",
            "GATEWAY_PRIMARY_URL": "http://127.0.0.1:18081/v1",
            "GATEWAY_PRIMARY_MODEL": "mock-primary-model",
            "GATEWAY_BACKUP_NAME": "backup",
            "GATEWAY_BACKUP_URL": "http://127.0.0.1:18082/v1",
            "GATEWAY_BACKUP_MODEL": "mock-backup-model",
            "GATEWAY_UPSTREAM_API_KEY": "mock-upstream-key",
        }
    )

    processes: list[subprocess.Popen[str]] = []
    try:
        env_primary = dict(mock_env)
        env_primary["MOCK_VENDOR_NAME"] = "primary"
        processes.append(
            start(
                "mock-primary",
                [sys.executable, "scripts/run_app.py", "mock_vendor.main:app", "--port", "18081"],
                env_primary,
            )
        )
        env_backup = dict(mock_env)
        env_backup["MOCK_VENDOR_NAME"] = "backup"
        processes.append(
            start(
                "mock-backup",
                [sys.executable, "scripts/run_app.py", "mock_vendor.main:app", "--port", "18082"],
                env_backup,
            )
        )
        wait_for("http://127.0.0.1:18081/healthz", 30, "mock primary")
        wait_for("http://127.0.0.1:18082/healthz", 30, "mock backup")

        processes.append(
            start(
                "gateway",
                [sys.executable, "scripts/run_app.py", "gateway.main:app", "--port", "18080"],
                gateway_env,
            )
        )
        wait_for("http://127.0.0.1:18080/readyz", 60, "gateway")

        run_env = dict(base_env)
        run_env.update(
            {
                "E2E_GATEWAY_URL": "http://127.0.0.1:18080",
                "E2E_MOCK_PRIMARY_URL": "http://127.0.0.1:18081",
                "E2E_MOCK_BACKUP_URL": "http://127.0.0.1:18082",
                "E2E_ARTIFACT_DIR": "docs/checks",
                "E2E_MODE": "local-uvicorn",
            }
        )
        command = [
            sys.executable,
            "-m",
            "pytest",
            args.pytest_args,
            "-v",
            "--timeout=180",
            "-p",
            "no:cacheprovider",
            "--junitxml=docs/checks/junit-e2e.xml",
        ]
        log_path = CHECKS / "pytest-e2e.log"
        with log_path.open("w", encoding="utf-8") as log:
            completed = subprocess.run(command, cwd=str(ROOT), env=run_env, stdout=log, stderr=subprocess.STDOUT)
        print(f"[pytest] exit={completed.returncode} log={log_path}")
        return completed.returncode
    finally:
        for process in reversed(processes):
            process.terminate()
        for process in reversed(processes):
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
            log = getattr(process, "_gw_log", None)
            if log is not None:
                log.close()


if __name__ == "__main__":
    raise SystemExit(main())
