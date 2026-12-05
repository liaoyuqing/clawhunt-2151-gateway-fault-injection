"""Static validation for docker-compose.yml when Docker is unavailable.

The real gate is `docker compose config`, but this repository also ships a
portable check so the wiring can be verified on hosts without Docker. It
parses the compose file with PyYAML and asserts the topology the e2e suite
depends on, then writes docs/checks/compose-static-validation.txt.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "docker-compose.yml"
OUT = ROOT / "docs" / "checks" / "compose-static-validation.txt"

REQUIRED_SERVICES = {"postgres", "redis", "mock-primary", "mock-backup", "gateway", "e2e"}


def flatten_env(service: dict[str, Any]) -> dict[str, str]:
    environment = service.get("environment") or {}
    if isinstance(environment, list):
        pairs = [item.split("=", 1) for item in environment]
        return {key: value for key, value in pairs}
    return {str(key): str(value) for key, value in environment.items()}


def main() -> int:
    checks: list[tuple[str, bool, str]] = []
    raw = COMPOSE.read_text(encoding="utf-8")
    document = yaml.safe_load(raw)
    services = document.get("services", {})

    checks.append(("compose file parses as YAML mapping", isinstance(services, dict), "services mapping"))
    checks.append(
        (
            "required services present",
            REQUIRED_SERVICES.issubset(services),
            ", ".join(sorted(services)),
        )
    )

    postgres = services.get("postgres", {})
    checks.append(("postgres image is 16-alpine", postgres.get("image") == "postgres:16-alpine", str(postgres.get("image"))))
    checks.append(("postgres has healthcheck", "healthcheck" in postgres, "pg_isready"))

    redis = services.get("redis", {})
    checks.append(("redis image is 7-alpine", redis.get("image") == "redis:7-alpine", str(redis.get("image"))))
    checks.append(
        (
            "redis requires a password",
            "--requirepass" in (redis.get("command") or []),
            " ".join(redis.get("command") or []),
        )
    )

    for name in ("mock-primary", "mock-backup"):
        service = services.get(name, {})
        command = " ".join(service.get("command") or [])
        checks.append((f"{name} serves mock_vendor.main:app", "mock_vendor.main:app" in command, command))
        checks.append((f"{name} has healthcheck", "healthcheck" in service, "healthcheck"))

    gateway = services.get("gateway", {})
    gateway_env = flatten_env(gateway)
    checks.append(
        (
            "gateway points at both mock vendors",
            gateway_env.get("GATEWAY_PRIMARY_URL", "").startswith("http://mock-primary")
            and gateway_env.get("GATEWAY_BACKUP_URL", "").startswith("http://mock-backup"),
            f"{gateway_env.get('GATEWAY_PRIMARY_URL')} | {gateway_env.get('GATEWAY_BACKUP_URL')}",
        )
    )
    checks.append(
        (
            "gateway uses PostgreSQL and Redis service DNS",
            "@postgres:" in gateway_env.get("GATEWAY_DATABASE_URL", "")
            and "@redis:" in gateway_env.get("GATEWAY_REDIS_URL", ""),
            "service DNS names",
        )
    )
    checks.append(("gateway has healthcheck", "healthcheck" in gateway, "readyz"))
    checks.append(
        (
            "gateway is published on host port 18080",
            any("18080" in str(port) for port in gateway.get("ports", [])),
            str(gateway.get("ports")),
        )
    )

    e2e = services.get("e2e", {})
    depends = e2e.get("depends_on") or {}
    checks.append(
        (
            "e2e waits for healthy gateway and mocks",
            all(
                isinstance(depends.get(name), dict) and depends[name].get("condition") == "service_healthy"
                for name in ("gateway", "mock-primary", "mock-backup")
            ),
            ", ".join(sorted(depends)),
        )
    )
    e2e_command = " ".join(e2e.get("command") or [])
    checks.append(("e2e runs tests/e2e with junit output", "tests/e2e" in e2e_command and "junitxml" in e2e_command, e2e_command))
    checks.append(
        (
            "e2e writes evidence into docs/checks",
            any("docs/checks" in str(volume) for volume in e2e.get("volumes", [])),
            str(e2e.get("volumes")),
        )
    )

    for relative in ("Dockerfile", "scripts/healthcheck.py", ".github/workflows/e2e.yml"):
        checks.append((f"{relative} exists", (ROOT / relative).is_file(), relative))

    checks.append(("no stale top-level version key", "version" not in document, "compose spec"))
    checks.append(("no TODO markers", "TODO" not in raw, "scan"))

    failures = [name for name, ok, _detail in checks if not ok]
    lines = ["# compose 静态校验（无 Docker 环境）", ""]
    lines.append(f"file: {COMPOSE.name}")
    lines.append(f"services: {', '.join(sorted(services))}")
    lines.append("")
    lines.append("| 检查项 | 结果 | 明细 |")
    lines.append("| --- | --- | --- |")
    for name, ok, detail in checks:
        lines.append(f"| {name} | {'PASS' if ok else 'FAIL'} | {str(detail).replace('|', '/')} |")
    lines.append("")
    lines.append(f"总计 {len(checks)} 项，失败 {len(failures)} 项。")
    if failures:
        lines.append("")
        lines.append("失败项：" + ", ".join(failures))
    else:
        lines.append("结论：compose 拓扑与端到端套件依赖一致，可在 Docker 主机上执行 docker compose config 复核。")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
