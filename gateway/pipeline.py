from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx
from sqlalchemy import delete, select, update

from gateway.config import Settings
from gateway.db import SessionLocal
from gateway.masking import MaskVault, StreamRehydrator
from gateway.models import QuotaPolicy, RequestAudit
from gateway.schema_repair import SchemaRepairError, repair_to_schema
from gateway.upstream import (
    CircuitBreaker,
    CompletionOutcome,
    ProviderSpec,
    StreamSession,
    UpstreamClient,
    UpstreamFailure,
)

logger = logging.getLogger(__name__)


class GatewayError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int,
        provider_errors: list[dict[str, Any]] | None = None,
        attempts: int = 0,
        skipped: list[str] | None = None,
        detail: str = "",
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.provider_errors = provider_errors or []
        self.attempts = attempts
        self.skipped = skipped or []
        self.detail = detail
        self.retry_after = retry_after


@dataclass
class JsonResult:
    status_code: int
    body: dict[str, Any]
    headers: dict[str, str]


@dataclass
class StreamResult:
    request_id: str
    session: StreamSession
    vault: MaskVault
    headers: dict[str, str]
    org_id: str
    site_id: str | None
    masked_count: int
    attempts: int
    providers_tried: int
    fallback_used: bool
    skipped: list[str]
    started: float
    request: Any = None


@dataclass
class _Prepared:
    messages: list[dict[str, Any]]
    masked_count: int
    vault: MaskVault
    skipped: list[str] = field(default_factory=list)
    total_attempts: int = 0
    providers_tried: int = 0


class GatewayService:
    def __init__(self, settings: Settings, redis: Any) -> None:
        self.settings = settings
        self.redis = redis
        self.breaker = CircuitBreaker(
            redis,
            settings.redis_key_prefix,
            settings.breaker_threshold,
            settings.breaker_cooldown_seconds,
        )
        self.upstream = UpstreamClient(settings, self.breaker)
        self.providers = self._providers_from_settings()

    def _providers_from_settings(self) -> list[ProviderSpec]:
        providers: list[ProviderSpec] = []
        if self.settings.primary_url:
            providers.append(
                ProviderSpec(
                    self.settings.primary_name,
                    self.settings.primary_url,
                    self.settings.primary_model,
                )
            )
        if self.settings.backup_url:
            providers.append(
                ProviderSpec(
                    self.settings.backup_name,
                    self.settings.backup_url,
                    self.settings.backup_model,
                )
            )
        return providers

    async def close(self) -> None:
        await self.upstream.close()

    # ------------------------------------------------------------------ #
    # Request entry point
    # ------------------------------------------------------------------ #
    async def handle_chat(
        self,
        request_id: str,
        org_id: str,
        site_id: str | None,
        payload: dict[str, Any],
        scenarios: dict[str, str],
        default_scenario: str,
        request: Any = None,
    ) -> JsonResult | StreamResult:
        started = time.monotonic()
        await self._audit_start(request_id, org_id, site_id)
        prepared: _Prepared | None = None
        try:
            await self._ensure_enabled()
            await self._check_quota(org_id)
            prepared = await self._prepare(payload, request_id)
            if payload.get("stream"):
                return await self._handle_stream(
                    request_id, org_id, site_id, payload, scenarios, default_scenario, prepared, started, request
                )
            return await self._handle_json(
                request_id, org_id, site_id, payload, scenarios, default_scenario, prepared, started
            )
        except GatewayError as exc:
            audit_status = "disabled" if exc.code == "gateway_disabled" else exc.code
            await self._audit_finish(
                request_id,
                status=audit_status,
                http_status=exc.status_code,
                error_code=exc.code,
                error_detail=exc.detail or exc.message,
                attempts=prepared.total_attempts if prepared else 0,
                providers_tried=prepared.providers_tried if prepared else 0,
                masked_count=prepared.masked_count if prepared else 0,
                breaker_skipped=",".join(prepared.skipped) if prepared and prepared.skipped else None,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            body = {
                "error": {
                    "message": exc.message,
                    "type": "gateway_error",
                    "code": exc.code,
                    "request_id": request_id,
                    "provider_errors": exc.provider_errors,
                }
            }
            headers = self._base_headers(request_id)
            if exc.retry_after is not None:
                headers["Retry-After"] = str(exc.retry_after)
            return JsonResult(exc.status_code, body, headers)

    # ------------------------------------------------------------------ #
    # Guard rails
    # ------------------------------------------------------------------ #
    async def _ensure_enabled(self) -> None:
        raw = await self.redis.get(f"{self.settings.redis_key_prefix}killswitch")
        if not raw:
            return
        try:
            state = json.loads(raw)
        except ValueError:
            return
        if state.get("enabled"):
            raise GatewayError(
                "gateway_disabled",
                "Model gateway is temporarily disabled by the operations switch.",
                503,
                detail=str(state.get("reason") or ""),
            )

    async def _check_quota(self, org_id: str) -> None:
        limit, window = self.settings.quota_default_limit, self.settings.quota_default_window_seconds
        async with SessionLocal() as session:
            policy = await session.scalar(
                select(QuotaPolicy).where(QuotaPolicy.org_id == org_id, QuotaPolicy.deleted_at.is_(None))
            )
        if policy is not None:
            limit, window = policy.limit_per_minute, policy.window_seconds
        now = int(time.time())
        bucket = now // max(1, window)
        key = f"{self.settings.redis_key_prefix}quota:{org_id}:{bucket}"
        count = await self.redis.incr(key)
        if count == 1:
            await self.redis.expire(key, window + 5)
        if count > limit:
            retry_after = max(1, window - (now % max(1, window)))
            raise GatewayError(
                "quota_exceeded",
                f"Organisation request quota exceeded ({limit} per {window}s).",
                429,
                detail=f"retry_after={retry_after}",
                retry_after=retry_after,
            )

    # ------------------------------------------------------------------ #
    # Preparation: masking + audit context
    # ------------------------------------------------------------------ #
    async def _prepare(self, payload: dict[str, Any], request_id: str) -> _Prepared:
        vault = MaskVault(
            request_id=request_id,
            redis=self.redis,
            redis_key=f"{self.settings.redis_key_prefix}mask:{request_id}",
            ttl_seconds=self.settings.mask_ttl_seconds,
        )
        messages, masked_count = vault.mask_messages(list(payload.get("messages") or []))
        if self.settings.mask_enabled and masked_count:
            await vault.persist()
        return _Prepared(messages=messages, masked_count=masked_count, vault=vault)

    def _provider_payload(self, provider: ProviderSpec, payload: dict[str, Any], prepared: _Prepared) -> dict[str, Any]:
        out: dict[str, Any] = {
            "model": provider.model,
            "messages": prepared.messages,
            "stream": bool(payload.get("stream")),
        }
        for key in ("temperature", "top_p", "max_tokens", "response_format", "seed"):
            if payload.get(key) is not None:
                out[key] = payload[key]
        return out

    def _scenario_for(self, provider: str, scenarios: dict[str, str], default: str) -> str:
        if not self.settings.allow_fault_injection:
            return "ok"
        return scenarios.get(provider) or default or "ok"

    # ------------------------------------------------------------------ #
    # Non-streaming path
    # ------------------------------------------------------------------ #
    async def _handle_json(
        self,
        request_id: str,
        org_id: str,
        site_id: str | None,
        payload: dict[str, Any],
        scenarios: dict[str, str],
        default_scenario: str,
        prepared: _Prepared,
        started: float,
    ) -> JsonResult:
        errors: list[dict[str, Any]] = []
        for provider in self.providers:
            allowed, breaker_state = await self.breaker.allow(provider.name)
            if not allowed:
                prepared.skipped.append(provider.name)
                continue
            prepared.providers_tried += 1
            scenario = self._scenario_for(provider.name, scenarios, default_scenario)
            try:
                outcome = await self.upstream.complete(
                    provider, self._provider_payload(provider, payload, prepared), scenario
                )
            except UpstreamFailure as failure:
                prepared.total_attempts += failure.attempts
                errors.append(self._error_entry(provider.name, failure))
                if failure.code == "content_policy":
                    raise GatewayError(
                        "content_blocked",
                        "The upstream provider blocked the content by its safety policy.",
                        403,
                        provider_errors=errors,
                        attempts=prepared.total_attempts,
                        skipped=prepared.skipped,
                        detail="content_policy_violation",
                    ) from failure
                continue
            prepared.total_attempts += outcome.attempts
            return await self._json_success(
                request_id, payload, prepared, outcome, errors, started, len(self.providers) > 1 and outcome.provider != self.providers[0].name
            )
        raise self._terminal_error(errors, prepared)

    async def _json_success(
        self,
        request_id: str,
        payload: dict[str, Any],
        prepared: _Prepared,
        outcome: CompletionOutcome,
        errors: list[dict[str, Any]],
        started: float,
        fallback_used: bool,
    ) -> JsonResult:
        data = outcome.payload
        choices = data.get("choices") or []
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise GatewayError(
                "upstream_schema_invalid",
                "Upstream response is missing assistant content.",
                502,
                provider_errors=errors,
                attempts=prepared.total_attempts,
                skipped=prepared.skipped,
            )
        repaired = False
        response_format = payload.get("response_format") or {}
        schema = self._schema_from(response_format)
        if response_format.get("type") in {"json_schema", "json_object"}:
            try:
                parsed, repaired = repair_to_schema(content, schema)
            except SchemaRepairError as exc:
                raise GatewayError(
                    "upstream_schema_invalid",
                    "Upstream content could not be repaired to the requested schema.",
                    502,
                    provider_errors=errors,
                    attempts=prepared.total_attempts,
                    skipped=prepared.skipped,
                    detail=str(exc),
                ) from exc
            content = json.dumps(parsed, ensure_ascii=False)
            message["content"] = content
        message["content"] = prepared.vault.rehydrate(content)
        usage = data.get("usage")
        estimated = not (isinstance(usage, dict) and usage.get("total_tokens"))
        if estimated:
            prompt_text = " ".join(str(item.get("content") or "") for item in prepared.messages)
            prompt_tokens = max(1, len(prompt_text) // 4)
            completion_tokens = max(1, len(content) // 4)
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
                "estimated": True,
            }
            data["usage"] = usage
        data["gateway"] = {
            "request_id": request_id,
            "provider": outcome.provider,
            "attempts": prepared.total_attempts,
            "providers_tried": prepared.providers_tried,
            "masked_entities": prepared.masked_count,
            "repaired": repaired,
            "usage_estimated": estimated,
            "fallback_used": fallback_used,
            "breaker_skipped": prepared.skipped,
        }
        headers = self._result_headers(
            request_id,
            outcome.provider,
            prepared.total_attempts,
            repaired,
            prepared.masked_count,
            estimated,
            fallback_used,
            prepared.skipped,
        )
        await self._audit_finish(
            request_id,
            status="ok",
            provider=outcome.provider,
            attempts=prepared.total_attempts,
            providers_tried=prepared.providers_tried,
            http_status=200,
            masked_count=prepared.masked_count,
            usage_prompt_tokens=usage.get("prompt_tokens"),
            usage_completion_tokens=usage.get("completion_tokens"),
            usage_estimated=estimated,
            repaired=repaired,
            fallback_used=fallback_used,
            breaker_skipped=",".join(prepared.skipped) if prepared.skipped else None,
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return JsonResult(200, data, headers)

    def _schema_from(self, response_format: dict[str, Any]) -> dict[str, Any] | None:
        json_schema = response_format.get("json_schema")
        if isinstance(json_schema, dict):
            schema = json_schema.get("schema")
            if isinstance(schema, dict):
                return schema
        return None

    # ------------------------------------------------------------------ #
    # Streaming path
    # ------------------------------------------------------------------ #
    async def _handle_stream(
        self,
        request_id: str,
        org_id: str,
        site_id: str | None,
        payload: dict[str, Any],
        scenarios: dict[str, str],
        default_scenario: str,
        prepared: _Prepared,
        started: float,
        request: Any,
    ) -> StreamResult:
        errors: list[dict[str, Any]] = []
        for provider in self.providers:
            allowed, breaker_state = await self.breaker.allow(provider.name)
            if not allowed:
                prepared.skipped.append(provider.name)
                continue
            prepared.providers_tried += 1
            scenario = self._scenario_for(provider.name, scenarios, default_scenario)
            try:
                session = await self.upstream.open_stream(
                    provider, self._provider_payload(provider, payload, prepared), scenario
                )
            except UpstreamFailure as failure:
                prepared.total_attempts += failure.attempts
                errors.append(self._error_entry(provider.name, failure))
                if failure.code == "content_policy":
                    raise GatewayError(
                        "content_blocked",
                        "The upstream provider blocked the content by its safety policy.",
                        403,
                        provider_errors=errors,
                        attempts=prepared.total_attempts,
                        skipped=prepared.skipped,
                    ) from failure
                continue
            prepared.total_attempts += session.attempts
            fallback_used = len(self.providers) > 1 and provider.name != self.providers[0].name
            await self._audit_finish(
                request_id,
                status="streaming",
                provider=provider.name,
                attempts=prepared.total_attempts,
                providers_tried=prepared.providers_tried,
                http_status=200,
                masked_count=prepared.masked_count,
                fallback_used=fallback_used,
                breaker_skipped=",".join(prepared.skipped) if prepared.skipped else None,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            headers = self._result_headers(
                request_id,
                provider.name,
                prepared.total_attempts,
                False,
                prepared.masked_count,
                False,
                fallback_used,
                prepared.skipped,
            )
            headers["cache-control"] = "no-cache"
            headers["x-accel-buffering"] = "no"
            return StreamResult(
                request_id=request_id,
                session=session,
                vault=prepared.vault,
                headers=headers,
                org_id=org_id,
                site_id=site_id,
                masked_count=prepared.masked_count,
                attempts=prepared.total_attempts,
                providers_tried=prepared.providers_tried,
                fallback_used=fallback_used,
                skipped=list(prepared.skipped),
                started=started,
                request=request,
            )
        raise self._terminal_error(errors, prepared)

    async def iter_stream(self, result: StreamResult) -> AsyncIterator[str]:
        rehydrator = StreamRehydrator(result.vault)
        status = "ok"
        session = result.session
        try:
            chunk = rehydrator.feed(session.first_line + "\n")
            if chunk:
                yield chunk
            async for line in session.lines:
                if result.request is not None and await result.request.is_disconnected():
                    status = "client_disconnected"
                    break
                chunk = rehydrator.feed(line + "\n")
                if chunk:
                    yield chunk
            tail = rehydrator.flush()
            if tail:
                yield tail
        except (asyncio.CancelledError, GeneratorExit):
            status = "client_disconnected"
            raise
        except Exception as exc:  # noqa: BLE001 - any upstream read failure ends the stream
            status = "stream_interrupted"
            error = {
                "error": {
                    "message": "The upstream stream was interrupted before completion.",
                    "type": "gateway_error",
                    "code": "stream_interrupted",
                    "request_id": result.request_id,
                    "detail": exc.__class__.__name__,
                }
            }
            yield f"event: error\ndata: {json.dumps(error, ensure_ascii=False)}\n\n"
        finally:
            try:
                await self._close_stream(session)
            except BaseException:  # noqa: BLE001 - never mask cancellation while closing
                logger.debug("stream close raised during finalisation", exc_info=True)
            await self._finish_stream_audit(result, status)

    async def _close_stream(self, session: StreamSession) -> None:
        if session.closed:
            return
        session.closed = True
        try:
            await asyncio.shield(self.upstream._close_context(session.context_manager))
        except BaseException:  # noqa: BLE001 - cancellation safe close
            logger.debug("closing upstream stream after cancellation", exc_info=True)

    async def _finish_stream_audit(self, result: StreamResult, status: str) -> None:
        task = asyncio.create_task(
            self._audit_finish(
                result.request_id,
                status=status,
                provider=result.session.provider,
                attempts=result.attempts,
                providers_tried=result.providers_tried,
                http_status=200,
                masked_count=result.masked_count,
                fallback_used=result.fallback_used,
                breaker_skipped=",".join(result.skipped) if result.skipped else None,
                latency_ms=int((time.monotonic() - result.started) * 1000),
            )
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The shielded task keeps running and records the final status.
            pass

    # ------------------------------------------------------------------ #
    # Errors, headers, audit
    # ------------------------------------------------------------------ #
    def _error_entry(self, provider: str, failure: UpstreamFailure) -> dict[str, Any]:
        return {
            "provider": provider,
            "code": failure.code,
            "attempts": failure.attempts,
            "http_status": failure.http_status,
            "detail": failure.detail,
        }

    def _terminal_error(self, errors: list[dict[str, Any]], prepared: _Prepared) -> GatewayError:
        codes = {item["code"] for item in errors}
        if not errors:
            return GatewayError(
                "circuit_open",
                "All upstream providers are currently circuit-broken.",
                503,
                attempts=prepared.total_attempts,
                skipped=prepared.skipped,
            )
        if "first_token_timeout" in codes:
            return GatewayError(
                "first_token_timeout",
                "No first token arrived from any provider within the configured deadline.",
                504,
                provider_errors=errors,
                attempts=prepared.total_attempts,
                skipped=prepared.skipped,
            )
        return GatewayError(
            "all_providers_failed",
            "All upstream providers failed; the gateway returned a terminal error.",
            502,
            provider_errors=errors,
            attempts=prepared.total_attempts,
            skipped=prepared.skipped,
        )

    def _base_headers(self, request_id: str) -> dict[str, str]:
        return {"x-request-id": request_id, "x-gateway-version": "1.0.0"}

    def _result_headers(
        self,
        request_id: str,
        provider: str,
        attempts: int,
        repaired: bool,
        masked: int,
        estimated: bool,
        fallback: bool,
        skipped: list[str],
    ) -> dict[str, str]:
        headers = self._base_headers(request_id)
        headers.update(
            {
                "x-gateway-provider": provider,
                "x-gateway-attempts": str(attempts),
                "x-gateway-repaired": "true" if repaired else "false",
                "x-gateway-masked-entities": str(masked),
                "x-gateway-usage-estimated": "true" if estimated else "false",
                "x-gateway-fallback": "true" if fallback else "false",
            }
        )
        if skipped:
            headers["x-gateway-breaker-skipped"] = ",".join(skipped)
        return headers

    async def _audit_start(self, request_id: str, org_id: str, site_id: str | None) -> None:
        async with SessionLocal() as session:
            session.add(
                RequestAudit(
                    request_id=request_id,
                    org_id=org_id,
                    site_id=site_id,
                    status="received",
                    created_by="gateway",
                )
            )
            await session.commit()

    async def _audit_finish(self, request_id: str, **fields: Any) -> None:
        async with SessionLocal() as session:
            await session.execute(
                update(RequestAudit).where(RequestAudit.request_id == request_id).values(**fields)
            )
            await session.commit()

    # ------------------------------------------------------------------ #
    # Admin read/write helpers
    # ------------------------------------------------------------------ #
    async def get_audit(self, request_id: str) -> dict[str, Any] | None:
        async with SessionLocal() as session:
            row = await session.scalar(select(RequestAudit).where(RequestAudit.request_id == request_id))
        if row is None:
            return None
        return {
            "request_id": row.request_id,
            "org_id": row.org_id,
            "site_id": row.site_id,
            "status": row.status,
            "provider": row.provider,
            "attempts": row.attempts,
            "providers_tried": row.providers_tried,
            "http_status": row.http_status,
            "error_code": row.error_code,
            "error_detail": row.error_detail,
            "masked_count": row.masked_count,
            "usage_prompt_tokens": row.usage_prompt_tokens,
            "usage_completion_tokens": row.usage_completion_tokens,
            "usage_estimated": row.usage_estimated,
            "repaired": row.repaired,
            "fallback_used": row.fallback_used,
            "breaker_skipped": row.breaker_skipped,
            "latency_ms": row.latency_ms,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    async def kill_switch(self, enabled: bool | None = None, reason: str = "") -> dict[str, Any]:
        key = f"{self.settings.redis_key_prefix}killswitch"
        if enabled is None:
            raw = await self.redis.get(key)
            return json.loads(raw) if raw else {"enabled": False, "reason": ""}
        state = {"enabled": enabled, "reason": reason, "updated_at": time.time()}
        await self.redis.set(key, json.dumps(state))
        return state

    async def quota_policy(self, org_id: str) -> dict[str, Any] | None:
        async with SessionLocal() as session:
            row = await session.scalar(
                select(QuotaPolicy).where(QuotaPolicy.org_id == org_id, QuotaPolicy.deleted_at.is_(None))
            )
        if row is None:
            return None
        return {"org_id": row.org_id, "limit_per_minute": row.limit_per_minute, "window_seconds": row.window_seconds}

    async def set_quota_policy(self, org_id: str, limit: int, window: int) -> dict[str, Any]:
        async with SessionLocal() as session:
            row = await session.scalar(select(QuotaPolicy).where(QuotaPolicy.org_id == org_id))
            if row is None:
                row = QuotaPolicy(org_id=org_id, limit_per_minute=limit, window_seconds=window, created_by="admin")
                session.add(row)
            else:
                row.limit_per_minute = limit
                row.window_seconds = window
            await session.commit()
        return {"org_id": org_id, "limit_per_minute": limit, "window_seconds": window}

    async def reset_state(self) -> dict[str, Any]:
        prefix = self.settings.redis_key_prefix
        deleted = 0
        async for key in self.redis.scan_iter(match=f"{prefix}*"):
            await self.redis.delete(key)
            deleted += 1
        async with SessionLocal() as session:
            await session.execute(delete(RequestAudit))
            await session.execute(delete(QuotaPolicy))
            await session.commit()
        return {"redis_keys_deleted": deleted, "audit_rows_deleted": True, "quota_rows_deleted": True}
