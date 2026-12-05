from __future__ import annotations

import json

from gateway.masking import MaskVault, StreamRehydrator, make_token


def test_stream_chunks_rehydrate_across_sse_lines() -> None:
    vault = MaskVault("req_unit")
    token = make_token("EMAIL", "wang.demo@example.com")
    vault.mapping[token] = "wang.demo@example.com"
    rehydrator = StreamRehydrator(vault)
    line = 'data: {"choices":[{"delta":{"content":"' + token + '"}}]}\n'
    split = line.index(token) + 5

    first = rehydrator.feed(line[:split])
    assert token not in first
    second = rehydrator.feed(line[split:])
    combined = first + second + rehydrator.flush()
    assert "wang.demo@example.com" in combined
    payload = json.loads(combined.strip()[len("data:"):].strip())
    assert payload["choices"][0]["delta"]["content"] == "wang.demo@example.com"


def test_stream_flush_returns_held_partial_token() -> None:
    vault = MaskVault("req_unit")
    token = make_token("PHONE", "13900001111")
    vault.mapping[token] = "13900001111"
    rehydrator = StreamRehydrator(vault)
    held = rehydrator.feed("prefix " + token[:10])
    rest = rehydrator.feed(token[10:] + " suffix")
    flushed = rehydrator.flush()
    combined = held + rest + flushed
    assert "13900001111" in combined
    assert "[[PII:" not in combined
