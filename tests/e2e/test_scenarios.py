from __future__ import annotations

import json
import re
import time

import pytest

from .conftest import Stack, artifact_path, assert_sse_error, collect_stream, mask_tokens

SCHEMA = {
    "type": "object",
    "required": ["summary", "risk_level", "tags"],
    "properties": {
        "summary": {"type": "string"},
        "risk_level": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}
RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "review_note", "strict": True, "schema": SCHEMA},
}


@pytest.mark.scenario(
    "S01", "正常调用", "AC2", True,
    "HTTP 200；provider=primary；attempts=1；usage 完整；mock 仅收到 1 次请求",
)
def test_s01_normal_call(stack: Stack) -> None:
    response = stack.chat("虚构问题：请总结会员空间本周的活动安排。", faults={"primary": "ok"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["choices"][0]["message"]["content"].startswith("ACK")
    assert response.headers["x-gateway-provider"] == "primary"
    assert response.headers["x-gateway-attempts"] == "1"
    assert body["usage"]["total_tokens"] > 0
    assert len(stack.mock_requests("primary")) == 1
    assert stack.mock_requests("backup") == []
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "ok"
    assert audit["provider"] == "primary"
    assert audit["http_status"] == 200


@pytest.mark.scenario(
    "S02", "重试后成功", "AC2", True,
    "上游前两次 500、第三次成功；客户端 200；attempts=3；mock 收到 3 次",
)
def test_s02_retry_then_success(stack: Stack) -> None:
    response = stack.chat("虚构问题：生成一段会员权益说明。", faults={"primary": "retry-then-success"})
    assert response.status_code == 200, response.text
    assert response.headers["x-gateway-provider"] == "primary"
    assert response.headers["x-gateway-attempts"] == "3"
    requests = stack.mock_requests("primary")
    assert len(requests) == 3
    assert stack.mock_requests("backup") == []
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "ok"
    assert audit["attempts"] == 3


@pytest.mark.scenario(
    "S03", "熔断后走备用", "AC2", True,
    "主厂商连续失败触发熔断；成功切换到 backup；下一次请求跳过主厂商",
)
def test_s03_circuit_breaker_fallback(stack: Stack) -> None:
    first = stack.chat("虚构问题：会员到访登记怎么填。", faults={"primary": "status:503", "backup": "ok"})
    assert first.status_code == 200, first.text
    assert first.headers["x-gateway-provider"] == "backup"
    assert first.headers["x-gateway-fallback"] == "true"
    assert len(stack.mock_requests("primary")) == 3
    state = stack.circuit("primary")
    assert state["state"] == "open", state

    second = stack.chat("虚构问题：活动签到二维码怎么用。")
    assert second.status_code == 200, second.text
    assert second.headers["x-gateway-provider"] == "backup"
    assert second.headers.get("x-gateway-breaker-skipped") == "primary"
    assert len(stack.mock_requests("primary")) == 3
    audit = stack.audit(second.headers["x-request-id"])
    assert audit["breaker_skipped"] == "primary"


@pytest.mark.scenario(
    "S04", "全部厂商失败返回 502", "AC2", True,
    "两家厂商均 503；网关 502；error.code=all_providers_failed；两家各尝试 3 次",
)
def test_s04_all_providers_failed(stack: Stack) -> None:
    response = stack.chat("虚构问题：整理本周商机清单。", faults={"primary": "status:503", "backup": "status:503"})
    assert response.status_code == 502, response.text
    body = response.json()
    assert body["error"]["code"] == "all_providers_failed"
    assert len(body["error"]["provider_errors"]) == 2
    assert [entry["code"] for entry in body["error"]["provider_errors"]] == ["http_503", "http_503"]
    assert [entry["attempts"] for entry in body["error"]["provider_errors"]] == [3, 3]
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "all_providers_failed"
    assert audit["http_status"] == 502
    assert audit["attempts"] == 6


@pytest.mark.scenario(
    "S05", "Schema 不合格修复成功", "AC2", True,
    "上游返回带围栏/尾逗号/字符串数字；网关修复为合法 JSON；risk_level 为整数",
)
def test_s05_schema_repair(stack: Stack) -> None:
    response = stack.chat(
        "虚构任务：输出一条活动复核结论。",
        faults={"primary": "schema-invalid"},
        response_format=RESPONSE_FORMAT,
    )
    assert response.status_code == 200, response.text
    assert response.headers["x-gateway-repaired"] == "true"
    content = json.loads(response.json()["choices"][0]["message"]["content"])
    assert isinstance(content["risk_level"], int)
    assert content["risk_level"] == 3
    assert content["tags"] == ["排期"]
    assert content["summary"]
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["repaired"] is True


@pytest.mark.scenario(
    "S06", "配额超限返回 429", "AC2", True,
    "组织配额 2 次/分钟；第 3 次 429；带 Retry-After；未触达上游",
)
def test_s06_quota_exceeded(stack: Stack) -> None:
    policy = stack.client.put(
        stack.gateway + "/admin/quota/org-quota",
        json={"limit_per_minute": 2, "window_seconds": 60},
    )
    assert policy.status_code == 200, policy.text
    for index in range(2):
        response = stack.chat(f"虚构问题 {index}：会员空间使用说明。", org="org-quota", faults={"primary": "ok"})
        assert response.status_code == 200, response.text
    third = stack.chat("虚构问题：再来一次。", org="org-quota", faults={"primary": "ok"})
    assert third.status_code == 429, third.text
    assert third.json()["error"]["code"] == "quota_exceeded"
    assert 1 <= int(third.headers["Retry-After"]) <= 60
    assert len(stack.mock_requests("primary")) == 2
    audit = stack.audit(third.headers["x-request-id"])
    assert audit["status"] == "quota_exceeded"


@pytest.mark.scenario(
    "S07", "脱敏往返", "AC3", True,
    "上游收到的请求体不含手机号/邮箱原值（断言）；客户端响应已还原原值",
)
def test_s07_masking_round_trip(stack: Stack) -> None:
    phone = "13900001111"
    email = "wang.demo@example.com"
    prompt = f"虚构客户王先生，电话 {phone}，邮箱 {email}，请写一段回访摘要。"
    response = stack.chat(prompt, faults={"primary": "ok"})
    assert response.status_code == 200, response.text
    assert response.headers["x-gateway-masked-entities"] == "2"
    answer = response.json()["choices"][0]["message"]["content"]
    assert phone in answer
    assert email in answer

    received = stack.mock_requests("primary")[-1]
    raw_body = received["body_text"]
    assert phone not in raw_body, "raw phone number leaked to the mock vendor"
    assert email not in raw_body, "raw email leaked to the mock vendor"
    tokens = mask_tokens(raw_body)
    assert any(token.startswith("[[PII:PHONE:") for token in tokens)
    assert any(token.startswith("[[PII:EMAIL:") for token in tokens)
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["masked_count"] == 2

    artifact = {
        "scenario": "S07",
        "prompt_contains_phone": phone in prompt,
        "prompt_contains_email": email in prompt,
        "mock_received_contains_phone": phone in raw_body,
        "mock_received_contains_email": email in raw_body,
        "mock_received_tokens": tokens,
        "mock_received_body_excerpt": raw_body[:600],
        "client_response_contains_phone": phone in answer,
        "client_response_contains_email": email in answer,
        "gateway_masked_entities": response.headers["x-gateway-masked-entities"],
    }
    artifact_path("masking-roundtrip.json").write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@pytest.mark.scenario(
    "S08", "流式首字超时", "AC2", True,
    "两家厂商均延迟 3s 才出首字；网关 504；error.code=first_token_timeout",
)
def test_s08_first_token_timeout(stack: Stack) -> None:
    started = time.monotonic()
    with stack.stream(
        "虚构问题：流式输出活动介绍。",
        faults={"primary": "stream-slow-first", "backup": "stream-slow-first"},
    ) as response:
        assert response.status_code == 504, response.read().decode("utf-8", "replace")
        body = json.loads(response.read())
    elapsed = time.monotonic() - started
    assert body["error"]["code"] == "first_token_timeout"
    assert elapsed < 12, f"first-token timeout took too long: {elapsed:.1f}s"
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "first_token_timeout"


@pytest.mark.scenario(
    "S09", "客户端断开", "AC2", True,
    "客户端读到 2 个数据块后断开；审计状态置 client_disconnected；网关仍健康",
)
def test_s09_client_disconnect(stack: Stack) -> None:
    request_id = ""
    with stack.stream("虚构问题：流式输出会员权益说明。", faults={"primary": "stream-slow"}) as response:
        assert response.status_code == 200, response.read().decode("utf-8", "replace")
        request_id = response.headers["x-request-id"]
        seen = 0
        for line in response.iter_lines():
            if line.startswith("data:"):
                seen += 1
                if seen >= 2:
                    break
        assert seen == 2
    audit = stack.audit(request_id, timeout=20)
    assert audit["status"] == "client_disconnected", audit
    health = stack.client.get(stack.gateway + "/healthz")
    assert health.status_code == 200


@pytest.mark.scenario(
    "S10", "全局开关停用", "AC2", True,
    "开关开启后请求 503 gateway_disabled；上游零调用；关闭后恢复 200",
)
def test_s10_kill_switch(stack: Stack) -> None:
    enabled = stack.client.post(
        stack.gateway + "/admin/kill-switch", json={"enabled": True, "reason": "fictional maintenance"}
    )
    assert enabled.status_code == 200
    blocked = stack.chat("虚构问题：开关期间的调用。", faults={"primary": "ok"})
    assert blocked.status_code == 503, blocked.text
    assert blocked.json()["error"]["code"] == "gateway_disabled"
    assert stack.mock_requests("primary") == []
    status = stack.client.get(stack.gateway + "/admin/kill-switch").json()
    assert status["enabled"] is True

    stack.client.post(stack.gateway + "/admin/kill-switch", json={"enabled": False, "reason": "resume"})
    resumed = stack.chat("虚构问题：恢复后的调用。", faults={"primary": "ok"})
    assert resumed.status_code == 200
    audit = stack.audit(blocked.headers["x-request-id"])
    assert audit["status"] == "disabled"


@pytest.mark.scenario(
    "S11", "内容安全拦截", "AC2", True,
    "上游 400 content_policy_violation；网关 403 content_blocked；不重试、不切备用",
)
def test_s11_content_blocked(stack: Stack) -> None:
    response = stack.chat("虚构问题：这条内容会被 mock 安全策略拦截。", faults={"primary": "content-block", "backup": "ok"})
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["error"]["code"] == "content_blocked"
    assert body["error"]["provider_errors"][0]["code"] == "content_policy"
    assert len(stack.mock_requests("primary")) == 1
    assert stack.mock_requests("backup") == []
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "content_blocked"


@pytest.mark.scenario(
    "S12", "usage 缺失自动估算", "AC2", True,
    "上游响应无 usage；网关补齐估算值；响应头与审计标记 estimated",
)
def test_s12_usage_missing(stack: Stack) -> None:
    response = stack.chat("虚构问题：生成会员服务周报摘要。", faults={"primary": "usage-missing"})
    assert response.status_code == 200, response.text
    assert response.headers["x-gateway-usage-estimated"] == "true"
    usage = response.json()["usage"]
    assert usage["total_tokens"] > 0
    assert usage["estimated"] is True
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["usage_estimated"] is True


@pytest.mark.scenario(
    "S13", "429 + Retry-After 重试成功", "AC2", True,
    "上游首次 429 带 Retry-After: 1；网关等待后重试成功；attempts=2",
)
def test_s13_rate_limit_retry(stack: Stack) -> None:
    started = time.monotonic()
    response = stack.chat("虚构问题：被限流后重试的调用。", faults={"primary": "rate-limit-once"})
    elapsed = time.monotonic() - started
    assert response.status_code == 200, response.text
    assert response.headers["x-gateway-attempts"] == "2"
    assert elapsed >= 0.9, f"Retry-After was not honoured: {elapsed:.2f}s"
    assert len(stack.mock_requests("primary")) == 2


@pytest.mark.scenario(
    "S14", "非法 JSON 响应", "AC2", True,
    "两家厂商均返回非法 JSON；网关重试后 502；provider_errors 标记 invalid_json",
)
def test_s14_invalid_json(stack: Stack) -> None:
    response = stack.chat("虚构问题：上游返回坏 JSON。", faults={"primary": "invalid-json", "backup": "invalid-json"})
    assert response.status_code == 502, response.text
    body = response.json()
    assert body["error"]["code"] == "all_providers_failed"
    assert [entry["code"] for entry in body["error"]["provider_errors"]] == ["invalid_json", "invalid_json"]
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "all_providers_failed"
    assert audit["attempts"] == 6


@pytest.mark.scenario(
    "S15", "流式中途断开", "AC2", True,
    "上游发送 2 个数据块后断流；客户端收到 stream_interrupted 错误事件；审计可查",
)
def test_s15_stream_aborted(stack: Stack) -> None:
    with stack.stream("虚构问题：流式中途断开。", faults={"primary": "stream-abort"}) as response:
        assert response.status_code == 200, response.read().decode("utf-8", "replace")
        lines = collect_stream(response)
    payload = assert_sse_error(lines, "stream_interrupted")
    assert payload["error"]["request_id"]
    audit = stack.audit(response.headers["x-request-id"], timeout=20)
    assert audit["status"] == "stream_interrupted"


@pytest.mark.scenario(
    "S16", "流式正常返回", "AC2", True,
    "SSE 连续输出并以 [DONE] 收尾；审计状态 ok；provider=primary",
)
def test_s16_stream_normal(stack: Stack) -> None:
    with stack.stream("虚构问题：流式输出一段欢迎语。", faults={"primary": "stream-ok"}) as response:
        assert response.status_code == 200, response.read().decode("utf-8", "replace")
        assert response.headers["x-gateway-provider"] == "primary"
        lines = collect_stream(response)
    data_lines = [line for line in lines if line.startswith("data:")]
    assert any(line == "data: [DONE]" for line in data_lines)
    content = "".join(
        json.loads(line[len("data:") :].strip())["choices"][0]["delta"].get("content", "")
        for line in data_lines
        if line != "data: [DONE]"
    )
    assert "ACK" in content
    audit = stack.audit(response.headers["x-request-id"])
    assert audit["status"] == "ok"
    assert audit["provider"] == "primary"
