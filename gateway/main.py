from __future__ import annotations

import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from gateway.config import get_settings
from gateway.db import SessionLocal, dispose_db, init_db
from gateway.pipeline import GatewayService, JsonResult, StreamResult
from gateway.redis_client import close_redis, get_redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("gateway")
settings = get_settings()


class ChatMessage(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    seed: int | None = None
    response_format: dict[str, Any] | None = None


class KillSwitchUpdate(BaseModel):
    enabled: bool
    reason: str = ""


class QuotaUpdate(BaseModel):
    limit_per_minute: int = Field(gt=0, le=100000)
    window_seconds: int = Field(gt=0, le=3600)


class CircuitReset(BaseModel):
    provider: str | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.auto_create_schema:
        await init_db()
    redis = get_redis()
    await redis.ping()
    app.state.service = GatewayService(settings, redis)
    logger.info("model gateway ready (providers=%s)", [p.name for p in app.state.service.providers])
    try:
        yield
    finally:
        await app.state.service.close()
        await close_redis()
        await dispose_db()


app = FastAPI(title="Model Gateway with Fault-Injection Upstreams", version="1.0.0", lifespan=lifespan)


def _scenarios(request: Request, service: GatewayService) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for provider in service.providers:
        value = request.headers.get(f"X-Fault-{provider.name.capitalize()}")
        if value:
            mapping[provider.name] = value
    return mapping


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "service": settings.service_name, "version": "1.0.0"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    checks: dict[str, str] = {}
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception as exc:  # pragma: no cover - readiness probe
        checks["postgres"] = f"error:{exc.__class__.__name__}"
    try:
        await get_redis().ping()
        checks["redis"] = "ok"
    except Exception as exc:  # pragma: no cover - readiness probe
        checks["redis"] = f"error:{exc.__class__.__name__}"
    ready = all(value == "ok" for value in checks.values())
    return JSONResponse({"status": "ready" if ready else "degraded", "checks": checks}, status_code=200 if ready else 503)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, payload: ChatRequest):
    service: GatewayService = request.app.state.service
    request_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:16]}"
    org_id = request.headers.get("X-Org-Id", "org-demo")
    site_id = request.headers.get("X-Site-Id")
    body = payload.model_dump(exclude_none=True)
    body["messages"] = [message.model_dump(exclude_none=True) for message in payload.messages]
    try:
        result = await service.handle_chat(
            request_id=request_id,
            org_id=org_id,
            site_id=site_id,
            payload=body,
            scenarios=_scenarios(request, service),
            default_scenario=request.headers.get("X-Mock-Scenario", ""),
            request=request,
        )
    except Exception:
        logger.exception("unhandled gateway error (request_id=%s)", request_id)
        raise
    if isinstance(result, StreamResult):
        return StreamingResponse(service.iter_stream(result), media_type="text/event-stream", headers=result.headers)
    return JSONResponse(result.body, status_code=result.status_code, headers=result.headers)


# ---------------------------------------------------------------------- #
# Operations / test-control surface
# ---------------------------------------------------------------------- #
def _service(request: Request) -> GatewayService:
    return request.app.state.service


@app.get("/admin/kill-switch")
async def get_kill_switch(request: Request) -> dict[str, Any]:
    return await _service(request).kill_switch()


@app.post("/admin/kill-switch")
async def set_kill_switch(request: Request, payload: KillSwitchUpdate) -> dict[str, Any]:
    return await _service(request).kill_switch(payload.enabled, payload.reason)


@app.put("/admin/quota/{org_id}")
async def put_quota(request: Request, org_id: str, payload: QuotaUpdate) -> dict[str, Any]:
    return await _service(request).set_quota_policy(org_id, payload.limit_per_minute, payload.window_seconds)


@app.get("/admin/quota/{org_id}")
async def get_quota(request: Request, org_id: str) -> dict[str, Any]:
    policy = await _service(request).quota_policy(org_id)
    if policy is None:
        return {"org_id": org_id, "limit_per_minute": None, "window_seconds": None, "source": "default"}
    return {**policy, "source": "policy"}


@app.get("/admin/circuit/{provider}")
async def get_circuit(request: Request, provider: str) -> dict[str, Any]:
    state = await _service(request).breaker.snapshot(provider)
    return {"provider": provider, **state}


@app.post("/admin/circuit/reset")
async def reset_circuit(request: Request, payload: CircuitReset) -> dict[str, Any]:
    await _service(request).breaker.reset(payload.provider)
    return {"reset": payload.provider or "all"}


@app.get("/admin/audit/{request_id}")
async def get_audit(request: Request, request_id: str) -> dict[str, Any]:
    record = await _service(request).get_audit(request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="audit record not found")
    return record


@app.post("/admin/reset")
async def reset_state(request: Request) -> dict[str, Any]:
    if not settings.test_mode:
        raise HTTPException(status_code=403, detail="reset endpoint is only available in test mode")
    return await _service(request).reset_state()
