from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

# Fictional-only test data is used everywhere; these patterns never read real data.
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])")
ID_CARD_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)")

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("IDCARD", ID_CARD_RE),
    ("PHONE", PHONE_RE),
    ("EMAIL", EMAIL_RE),
]

TOKEN_RE = re.compile(r"\[\[PII:(?P<kind>[A-Z]+):(?P<digest>[0-9a-f]{8})\]\]")


def _digest(kind: str, value: str) -> str:
    return hashlib.sha256(f"{kind}:{value}".encode("utf-8")).hexdigest()[:8]


def make_token(kind: str, value: str) -> str:
    return f"[[PII:{kind}:{_digest(kind, value)}]]"


@dataclass
class MaskVault:
    """Token <-> original value mapping for one request.

    The mapping lives in Redis so a second gateway worker can rehydrate a
    response, and in process memory for the data path itself.
    """

    request_id: str
    mapping: dict[str, str] = field(default_factory=dict)
    redis: Any | None = None
    redis_key: str | None = None
    ttl_seconds: int = 900

    def mask_text(self, text: str) -> tuple[str, int]:
        if not text:
            return text, 0
        added = 0

        def repl(match: re.Match[str], kind: str) -> str:
            nonlocal added
            value = match.group(0)
            token = make_token(kind, value)
            if token not in self.mapping:
                self.mapping[token] = value
                added += 1
            return token

        masked = text
        for kind, pattern in PATTERNS:
            masked = pattern.sub(lambda m, k=kind: repl(m, k), masked)
        return masked, added

    def mask_messages(self, messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        """Return masked copies of a chat message list plus the entity count."""
        masked_messages: list[dict[str, Any]] = []
        total = 0
        for message in messages:
            item = dict(message)
            content = item.get("content")
            if isinstance(content, str):
                item["content"], added = self.mask_text(content)
                total += added
            elif isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        part = dict(part)
                        part["text"], added = self.mask_text(part["text"])
                        total += added
                    parts.append(part)
                item["content"] = parts
            masked_messages.append(item)
        return masked_messages, total

    def rehydrate(self, text: str) -> str:
        if not text or not self.mapping:
            return text

        def repl(match: re.Match[str]) -> str:
            return self.mapping.get(match.group(0), match.group(0))

        return TOKEN_RE.sub(repl, text)

    async def persist(self) -> None:
        if self.redis is None or not self.mapping:
            return
        key = self.redis_key or f"{self.request_id}:mask"
        await self.redis.hset(key, mapping=self.mapping)  # type: ignore[arg-type]
        await self.redis.expire(key, self.ttl_seconds)


class StreamRehydrator:
    """Rehydrate an SSE byte stream, holding back a possible partial token."""

    def __init__(self, vault: MaskVault) -> None:
        self.vault = vault
        self.buffer = ""

    MARKER = "[[PII:"

    def feed(self, chunk: str) -> str:
        self.buffer += chunk
        marker = self.buffer.rfind(self.MARKER)
        if marker != -1 and "]]" not in self.buffer[marker:] and len(self.buffer) - marker < 40:
            head = self.buffer[:marker]
            self.buffer = self.buffer[marker:]
            return self.vault.rehydrate(head)
        # A chunk may end in the middle of the token prefix ("[[P", "[[PII"...).
        # Hold back the longest suffix that is a proper prefix of the marker.
        for size in range(min(len(self.MARKER) - 1, len(self.buffer)), 0, -1):
            if self.buffer.endswith(self.MARKER[:size]):
                head = self.buffer[:-size]
                self.buffer = self.buffer[-size:]
                return self.vault.rehydrate(head)
        out = self.buffer
        self.buffer = ""
        return self.vault.rehydrate(out)

    def flush(self) -> str:
        out = self.buffer
        self.buffer = ""
        return self.vault.rehydrate(out)
