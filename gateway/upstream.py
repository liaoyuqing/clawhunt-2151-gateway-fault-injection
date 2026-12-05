from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from gateway.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    base_url: str
    model: str


@dataclass
class UpstreamFailure(Exception):
    """A classified upstream error, including whether it is safe to retry."""

    code: str
    retryable: bool
    http_status: int | None = None
    retry_after: float | None = None
    attempts: int = 0
    detail: str = ""

    def __str__(self) -> str:
        return f"{self.code} (attempts={self.attempts}, detail={self.detail})"


@dataclass
class CompletionOutcome:
    provider: str
    attempts: int
    payload: dict[str, Any]
    latency_ms: int
    retry_after_honored: bool = False


@dataclass
class StreamSession:
    provider: str
    attempts: int
    context_manager: Any
    response: httpx.Response
    lines: AsyncIterator[str]
    first_line: str
    retry_after_honored: bool = False
    closed: bool = False


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        return None


def extract_error_code(text: str) -> str:
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or error.get("type") or "")
    return ""


class CircuitBreaker:
    """Redis-backed consecutive-failure breaker per provider."""

    def __init__(self, redis: Any, key_prefix: str, threshold: int, cooldown_seconds: int) -> None:
        self.redis = redis
        self.key_prefix = key_prefix
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds

    def _key(self, provider: str) -> str:
        return f"{self.key_prefix}breaker:{provider}"

    async def snapshot(self, provider: str) -> dict[str, Any]:
        raw = await self.redis.get(self._key(provider))
        if not raw:
            return {"state": "closed", "failures": 0, "opened_at": 0.0}
        try:
            data = json.loads(raw)
        except ValueError:
            return {"state": "closed", "failures": 0, "opened_at": 0.0}
        data.setdefault("state", "closed")
        data.setdefault("failures", 0)
        data.setdefault("opened_at", 0.0)
        return data

    async def allow(self, provider: str) -> tuple[bool, str]:
        state = await self.snapshot(provider)
        if state["state"] == "open":
            elapsed = time.time() - float(state["opened_at"])
            if elapsed >= self.cooldown_seconds:
                state["state"] = "half_open"
                await self.redis.set(self._key(provider), json.dumps(state))
                return True, "half_open"
            return False, "open"
        return True, str(state["state"])

    async def record_failure(self, provider: str) -> str:
        state = await self.snapshot(provider)
        state["failures"] = int(state["failures"]) + 1
        if state["state"] == "half_open" or state["failures"] >= self.threshold:
            state["state"] = "open"
            state["opened_at"] = time.time()
        await self.redis.set(self._key(provider), json.dumps(state))
        return str(state["state"])

    async def record_success(self, provider: str) -> None:
        await self.redis.delete(self._key(provider))

    async def reset(self, provider: str | None = None) -> None:
        if provider:
            await self.redis.delete(self._key(provider))
            return
        async for key in self.redis.scan_iter(match=f"{self.key_prefix}breaker:*"):
            await self.redis.delete(key)


class UpstreamClient:
    """OpenAI-compatible upstream calls with retry and breaker accounting."""

    def __init__(self, settings: Settings, breaker: CircuitBreaker) -> None:
        self.settings = settings
        self.breaker = breaker
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=3.0,
                read=settings.upstream_timeout_seconds,
                write=5.0,
                pool=5.0,
            ),
            limits=httpx.Limits(max_connections=50, max_keepalive_connections=20),
        )

    async def close(self) -> None:
        await self.client.aclose()

    def _headers(self, scenario: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.upstream_api_key}",
            "Content-Type": "application/json",
            "X-Mock-Scenario": scenario or "ok",
        }

    async def complete(
        self,
        provider: ProviderSpec,
        payload: dict[str, Any],
        scenario: str,
    ) -> CompletionOutcome:
        started = time.monotonic()
        attempts = 0
        retry_after_honored = False
        while attempts < self.settings.max_attempts_per_provider:
            attempts += 1
            failure: UpstreamFailure | None = None
            try:
                response = await self.client.post(
                    f"{provider.base_url.rstrip('/')}/chat/completions",
                    json=payload,
                    headers=self._headers(scenario),
                )
            except httpx.TimeoutException:
                failure = UpstreamFailure("timeout", True)
            except httpx.HTTPError as exc:
                failure = UpstreamFailure("connect_error", True, detail=exc.__class__.__name__)
            else:
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError:
                        failure = UpstreamFailure("invalid_json", True, 200)
                    else:
                        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
                            failure = UpstreamFailure("invalid_json", True, 200)
                        else:
                            await self.breaker.record_success(provider.name)
                            return CompletionOutcome(
                                provider=provider.name,
                                attempts=attempts,
                                payload=data,
                                latency_ms=int((time.monotonic() - started) * 1000),
                                retry_after_honored=retry_after_honored,
                            )
                else:
                    body = response.text
                    code = extract_error_code(body)
                    if response.status_code == 429:
                        retry_after = parse_retry_after(response.headers.get("Retry-After"))
                        failure = UpstreamFailure("rate_limited", True, 429, retry_after)
                    elif response.status_code == 400 and code == "content_policy_violation":
                        raise UpstreamFailure("content_policy", False, 400, attempts=attempts, detail=code)
                    elif response.status_code >= 500:
                        failure = UpstreamFailure(f"http_{response.status_code}", True, response.status_code)
                    else:
                        failure = UpstreamFailure(f"http_{response.status_code}", False, response.status_code, detail=code)

            assert failure is not None
            failure.attempts = attempts
            if failure.retryable:
                state = await self.breaker.record_failure(provider.name)
            else:
                state = "closed"
            if not failure.retryable or attempts >= self.settings.max_attempts_per_provider or state == "open":
                raise failure
            if failure.retry_after is not None:
                retry_after_honored = True
                delay = failure.retry_after
            else:
                delay = self.settings.retry_backoff_seconds * (2 ** (attempts - 1))
            await asyncio.sleep(min(delay, self.settings.retry_backoff_max_seconds))
        raise UpstreamFailure("retries_exhausted", False, attempts=attempts)

    async def _classify_stream_response(self, response: httpx.Response) -> UpstreamFailure | None:
        body = ""
        try:
            body = (await response.aread()).decode("utf-8", "replace")
        except httpx.HTTPError:
            pass
        code = extract_error_code(body)
        status = response.status_code
        if status == 429:
            return UpstreamFailure("rate_limited", True, 429, parse_retry_after(response.headers.get("Retry-After")))
        if status == 400 and code == "content_policy_violation":
            return UpstreamFailure("content_policy", False, 400, detail=code)
        if status >= 500:
            return UpstreamFailure(f"http_{status}", True, status)
        return UpstreamFailure(f"http_{status}", False, status, detail=code)

    async def open_stream(
        self,
        provider: ProviderSpec,
        payload: dict[str, Any],
        scenario: str,
    ) -> StreamSession:
        attempts = 0
        retry_after_honored = False
        while attempts < self.settings.max_attempts_per_provider:
            attempts += 1
            context_manager = self.client.stream(
                "POST",
                f"{provider.base_url.rstrip('/')}/chat/completions",
                json=payload,
                headers=self._headers(scenario),
            )
            try:
                response = await context_manager.__aenter__()
            except httpx.TimeoutException:
                failure = UpstreamFailure("timeout", True, attempts=attempts)
            except httpx.HTTPError as exc:
                failure = UpstreamFailure("connect_error", True, attempts=attempts, detail=exc.__class__.__name__)
            else:
                if response.status_code != 200:
                    failure = await self._classify_stream_response(response)
                    failure.attempts = attempts
                    await self._close_context(context_manager)
                    if failure.code == "content_policy":
                        raise failure
                else:
                    iterator = response.aiter_lines()
                    try:
                        async with asyncio.timeout(self.settings.first_token_timeout_seconds):
                            first_line = await self._first_data_line(iterator)
                    except (TimeoutError, asyncio.TimeoutError):
                        await self._close_context(context_manager)
                        await self.breaker.record_failure(provider.name)
                        raise UpstreamFailure(
                            "first_token_timeout",
                            False,
                            200,
                            attempts=attempts,
                            detail=f"no token within {self.settings.first_token_timeout_seconds}s",
                        )
                    except StopAsyncIteration:
                        await self._close_context(context_manager)
                        failure = UpstreamFailure("empty_stream", True, 200, attempts=attempts)
                    except httpx.HTTPError as exc:
                        await self._close_context(context_manager)
                        failure = UpstreamFailure("stream_error", True, 200, attempts=attempts, detail=exc.__class__.__name__)
                    else:
                        await self.breaker.record_success(provider.name)
                        return StreamSession(
                            provider=provider.name,
                            attempts=attempts,
                            context_manager=context_manager,
                            response=response,
                            lines=iterator,
                            first_line=first_line,
                            retry_after_honored=retry_after_honored,
                        )
            assert failure is not None
            failure.attempts = attempts
            if failure.retryable:
                state = await self.breaker.record_failure(provider.name)
            else:
                state = "closed"
            if not failure.retryable or attempts >= self.settings.max_attempts_per_provider or state == "open":
                raise failure
            if failure.retry_after is not None:
                retry_after_honored = True
                delay = failure.retry_after
            else:
                delay = self.settings.retry_backoff_seconds * (2 ** (attempts - 1))
            await asyncio.sleep(min(delay, self.settings.retry_backoff_max_seconds))
        raise UpstreamFailure("retries_exhausted", False, attempts=attempts)

    async def _first_data_line(self, iterator: AsyncIterator[str]) -> str:
        while True:
            line = await anext(iterator)
            if line.startswith("data:"):
                return line

    async def _close_context(self, context_manager: Any) -> None:
        try:
            await context_manager.__aexit__(None, None, None)
        except Exception:  # pragma: no cover - best effort close
            logger.debug("error while closing upstream stream", exc_info=True)
