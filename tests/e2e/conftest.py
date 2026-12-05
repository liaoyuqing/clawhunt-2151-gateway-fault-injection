from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

GATEWAY_URL = os.environ.get("E2E_GATEWAY_URL", "http://127.0.0.1:18080")
MOCK_PRIMARY_URL = os.environ.get("E2E_MOCK_PRIMARY_URL", "http://127.0.0.1:18081")
MOCK_BACKUP_URL = os.environ.get("E2E_MOCK_BACKUP_URL", "http://127.0.0.1:18082")
ARTIFACT_DIR = Path(os.environ.get("E2E_ARTIFACT_DIR", "docs/checks"))
MODE = os.environ.get("E2E_MODE", "local")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "scenario(id, title, ac, required, checks): e2e scenario metadata"
    )
    config._scenario_results = []  # type: ignore[attr-defined]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]):
    outcome = yield
    report = outcome.get_result()
    marker = item.get_closest_marker("scenario")
    if marker is None:
        return
    if report.when not in {"setup", "call"}:
        return
    if report.when == "setup" and report.passed:
        return
    scenario_id, title, ac, required, checks = marker.args
    results = item.config._scenario_results  # type: ignore[attr-defined]
    if any(entry["id"] == scenario_id for entry in results):
        return
    results.append(
        {
            "id": scenario_id,
            "title": title,
            "ac": ac,
            "required": bool(required),
            "checks": checks,
            "result": "PASS" if report.passed else report.outcome.upper(),
            "duration_seconds": round(report.duration, 3),
            "nodeid": item.nodeid,
            "failure": (report.longreprtext or "")[:400] if report.failed else "",
        }
    )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    results = getattr(session.config, "_scenario_results", [])
    if not results:
        return
    results.sort(key=lambda entry: entry["id"])
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    passed = sum(1 for entry in results if entry["result"] == "PASS")
    required = [entry for entry in results if entry["required"]]
    required_passed = sum(1 for entry in required if entry["result"] == "PASS")
    lines = [
        "# 场景 × 结果矩阵（端到端）",
        "",
        f"- 生成时间（UTC）：{generated}",
        f"- 运行模式：{MODE}",
        f"- 场景总数：{len(results)}；通过：{passed}；必测场景：{len(required)}；必测通过：{required_passed}",
        "",
        "| 场景 | 名称 | 对应 AC | 关键断言 | 结果 | 耗时(s) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for entry in results:
        checks = entry["checks"].replace("|", "/")
        lines.append(
            f"| {entry['id']} | {entry['title']} | {entry['ac']} | {checks} | {entry['result']} | {entry['duration_seconds']} |"
        )
    lines.append("")
    if required_passed != len(required):
        lines.append("> 警告：存在未通过的必测场景。")
        lines.append("")
    (ARTIFACT_DIR / "scenario-matrix.md").write_text("\n".join(lines), encoding="utf-8")
    (ARTIFACT_DIR / "scenario-matrix.json").write_text(
        json.dumps(
            {
                "generated_at": generated,
                "mode": MODE,
                "total": len(results),
                "passed": passed,
                "required_total": len(required),
                "required_passed": required_passed,
                "scenarios": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n[scenario-matrix] {ARTIFACT_DIR / 'scenario-matrix.md'} ({passed}/{len(results)} passed)")


class Stack:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self.gateway = GATEWAY_URL.rstrip("/")
        self.primary = MOCK_PRIMARY_URL.rstrip("/")
        self.backup = MOCK_BACKUP_URL.rstrip("/")

    def reset(self) -> None:
        for url in (self.gateway + "/admin/reset", self.primary + "/mock/reset", self.backup + "/mock/reset"):
            response = self.client.post(url)
            assert response.status_code == 200, f"reset failed: {url} -> {response.status_code} {response.text}"

    def headers(
        self,
        org: str = "org-e2e",
        faults: dict[str, str] | None = None,
        default_scenario: str | None = None,
    ) -> dict[str, str]:
        headers = {"X-Org-Id": org}
        for name, scenario in (faults or {}).items():
            headers[f"X-Fault-{name.capitalize()}"] = scenario
        if default_scenario:
            headers["X-Mock-Scenario"] = default_scenario
        return headers

    def build_body(
        self,
        content: str,
        *,
        stream: bool = False,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": "gateway-auto",
            "messages": [{"role": "user", "content": content}],
            "stream": stream,
        }
        if response_format is not None:
            body["response_format"] = response_format
        return body

    def chat(
        self,
        content: str,
        *,
        faults: dict[str, str] | None = None,
        org: str = "org-e2e",
        response_format: dict[str, Any] | None = None,
        default_scenario: str | None = None,
    ) -> httpx.Response:
        return self.client.post(
            self.gateway + "/v1/chat/completions",
            json=self.build_body(content, response_format=response_format),
            headers=self.headers(org=org, faults=faults, default_scenario=default_scenario),
        )

    def stream(
        self,
        content: str,
        *,
        faults: dict[str, str] | None = None,
        org: str = "org-e2e",
    ) -> Any:
        return self.client.stream(
            "POST",
            self.gateway + "/v1/chat/completions",
            json=self.build_body(content, stream=True),
            headers=self.headers(org=org, faults=faults),
        )

    def mock_requests(self, which: str = "primary") -> list[dict[str, Any]]:
        base = self.primary if which == "primary" else self.backup
        response = self.client.get(base + "/mock/requests")
        assert response.status_code == 200
        return response.json()["items"]

    def audit(self, request_id: str, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        last: dict[str, Any] = {}
        while time.time() < deadline:
            response = self.client.get(f"{self.gateway}/admin/audit/{request_id}")
            if response.status_code == 200:
                last = response.json()
                if last.get("status") not in {"received", "streaming"}:
                    return last
            time.sleep(0.1)
        raise AssertionError(f"audit record for {request_id} did not settle: {last}")

    def circuit(self, provider: str) -> dict[str, Any]:
        response = self.client.get(f"{self.gateway}/admin/circuit/{provider}")
        assert response.status_code == 200
        return response.json()


@pytest.fixture(scope="session")
def http() -> httpx.Client:
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
        yield client


@pytest.fixture(scope="session")
def stack(http: httpx.Client) -> Stack:
    return Stack(http)


@pytest.fixture(autouse=True)
def clean_state(stack: Stack) -> None:
    stack.reset()


def sse_lines(response: httpx.Response, limit: int | None = None) -> list[str]:
    collected: list[str] = []
    for line in response.iter_lines():
        if line:
            collected.append(line)
            if limit is not None and len(collected) >= limit:
                break
    return collected


def collect_stream(response: httpx.Response) -> list[str]:
    return [line for line in response.iter_lines() if line]


def assert_sse_error(lines: list[str], code: str) -> dict[str, Any]:
    assert any(line.startswith("event: error") for line in lines), f"no error event in {lines[:5]}"
    payloads = [line[len("data:") :].strip() for line in lines if line.startswith("data:")]
    for raw in payloads:
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if payload.get("error", {}).get("code") == code:
            return payload
    raise AssertionError(f"no SSE error payload with code {code}")


def artifact_path(name: str) -> Path:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    return ARTIFACT_DIR / name


def mask_tokens(text: str) -> list[str]:
    return sorted(set(re.findall(r"\[\[PII:[A-Z]+:[0-9a-f]{8}\]\]", text)))
