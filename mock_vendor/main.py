from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

VENDOR_NAME = os.environ.get("MOCK_VENDOR_NAME", "mock-vendor")
MODEL_NAME = os.environ.get("MOCK_MODEL_NAME", f"mock-model-{VENDOR_NAME}")
FENCE = chr(96) * 3

app = FastAPI(title=f"Mock Vendor {VENDOR_NAME}", version="1.0.0")

STATE: dict[str, Any] = {
    "requests": [],
    "attempts": Counter(),
    "seq": 0,
}
MAX_RECORDS = 500


def _record(request: Request, raw_body: str, scenario: str, stream: bool) -> dict[str, Any]:
    STATE["seq"] += 1
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        parsed = None
    entry = {
        "seq": STATE["seq"],
        "vendor": VENDOR_NAME,
        "received_at": time.time(),
        "path": request.url.path,
        "scenario": scenario,
        "stream": stream,
        "body_text": raw_body,
        "body": parsed,
        "header_names": sorted({k.lower() for k in request.headers.keys()}),
    }
    STATE["requests"].append(entry)
    if len(STATE["requests"]) > MAX_RECORDS:
        STATE["requests"] = STATE["requests"][-MAX_RECORDS:]
    return entry


def _last_user_text(body: dict[str, Any]) -> str:
    for message in reversed(body.get("messages") or []):
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def _completion(reply: str, usage: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": f"chatcmpl-{VENDOR_NAME}-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MODEL_NAME,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply},
                "finish_reason": "stop",
            }
        ],
    }
    if usage:
        payload["usage"] = {
            "prompt_tokens": max(1, len(reply) // 4),
            "completion_tokens": max(1, len(reply) // 4),
            "total_tokens": max(2, len(reply) // 2),
        }
    return payload


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "mock_vendor_error", "code": code}},
        status_code=status,
        headers=headers or {},
    )


async def _stream_chunks(reply: str, *, start_delay: float, chunk_delay: float, abort_after: int | None) -> AsyncIterator[str]:
    if start_delay:
        await asyncio.sleep(start_delay)
    pieces = [reply[index : index + 12] for index in range(0, len(reply), 12)] or [reply]
    for index, piece in enumerate(pieces):
        if abort_after is not None and index >= abort_after:
            raise RuntimeError("mock upstream aborted the stream")
        if chunk_delay:
            await asyncio.sleep(chunk_delay)
        chunk = {
            "id": f"chatcmpl-stream-{VENDOR_NAME}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": MODEL_NAME,
            "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
    final = {
        "id": f"chatcmpl-stream-{VENDOR_NAME}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": MODEL_NAME,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    raw_body = (await request.body()).decode("utf-8", "replace")
    scenario = request.headers.get("X-Mock-Scenario", "ok")
    try:
        body = json.loads(raw_body)
    except ValueError:
        body = {}
    stream_requested = bool(body.get("stream"))
    _record(request, raw_body, scenario, stream_requested)
    STATE["attempts"][scenario] += 1
    attempt = STATE["attempts"][scenario]

    if scenario.startswith("delay:"):
        await asyncio.sleep(float(scenario.split(":", 1)[1]) / 1000.0)
        scenario = "ok"
    if scenario.startswith("status:"):
        status = int(scenario.split(":", 1)[1])
        return _error(status, f"upstream_{status}", f"mock vendor forced HTTP {status}")

    if scenario == "rate-limit" or (scenario == "rate-limit-once" and attempt == 1):
        return _error(
            429,
            "rate_limit_exceeded",
            "mock vendor rate limit",
            headers={"Retry-After": "1", "X-Mock-Retry-After": "1"},
        )
    if scenario == "retry-then-success" and attempt <= 2:
        return _error(500, "upstream_500", "mock vendor transient failure")
    if scenario == "invalid-json":
        return Response(content='{"id": "chatcmpl-bad", "choices": [', media_type="application/json")
    if scenario == "content-block":
        return _error(400, "content_policy_violation", "mock safety policy blocked this content")
    if scenario == "usage-missing":
        return JSONResponse(_completion(_last_user_text(body), usage=False))
    if scenario == "schema-invalid":
        bad = (
            FENCE
            + 'json\n{"summary": "虚构的会员活动排期复核", "risk_level": "3", "tags": ["排期"],}\n'
            + FENCE
        )
        return JSONResponse(_completion(bad))
    if scenario.startswith("stream-"):
        base = f"ACK {_last_user_text(body)[:160]}"
        if scenario == "stream-slow":
            reply = base + " " + ("虚构的流式续写片段。" * 10)
        elif scenario == "stream-abort":
            reply = base + " " + ("虚构的流式续写片段。" * 2)
        else:
            reply = base
        if scenario == "stream-slow-first":
            generator = _stream_chunks(reply, start_delay=3.0, chunk_delay=0.02, abort_after=None)
        elif scenario == "stream-abort":
            generator = _stream_chunks(reply, start_delay=0.0, chunk_delay=0.02, abort_after=2)
        elif scenario == "stream-slow":
            generator = _stream_chunks(reply, start_delay=0.0, chunk_delay=0.12, abort_after=None)
        else:
            generator = _stream_chunks(reply, start_delay=0.0, chunk_delay=0.01, abort_after=None)
        return StreamingResponse(
            generator,
            media_type="text/event-stream",
            headers={"X-Mock-Vendor": VENDOR_NAME, "X-Mock-Scenario": scenario, "Cache-Control": "no-cache"},
        )

    reply = f"ACK {_last_user_text(body)[:200]}"
    return JSONResponse(
        _completion(reply),
        headers={"X-Mock-Vendor": VENDOR_NAME, "X-Mock-Scenario": scenario},
    )


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [{"id": MODEL_NAME, "object": "model", "owned_by": VENDOR_NAME}],
    }


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "vendor": VENDOR_NAME, "model": MODEL_NAME}


@app.get("/mock/requests")
async def list_requests(since: int = 0) -> dict[str, Any]:
    items = [item for item in STATE["requests"] if item["seq"] > since]
    return {"vendor": VENDOR_NAME, "count": len(items), "total": len(STATE["requests"]), "items": items}


@app.get("/mock/stats")
async def stats() -> dict[str, Any]:
    return {"vendor": VENDOR_NAME, "total_requests": len(STATE["requests"]), "attempts": dict(STATE["attempts"])}


@app.post("/mock/reset")
async def reset() -> dict[str, Any]:
    removed = len(STATE["requests"])
    STATE["requests"] = []
    STATE["attempts"] = Counter()
    STATE["seq"] = 0
    return {"vendor": VENDOR_NAME, "records_cleared": removed}
