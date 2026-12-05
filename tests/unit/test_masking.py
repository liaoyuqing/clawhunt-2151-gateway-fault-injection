from __future__ import annotations

import asyncio

from gateway.masking import MaskVault, StreamRehydrator, make_token


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, object] = {}
        self.ttl: dict[str, int] = {}

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.store[key] = dict(mapping)

    async def expire(self, key: str, seconds: int) -> None:
        self.ttl[key] = seconds


def test_phone_email_and_id_card_are_tokenised() -> None:
    vault = MaskVault("req_unit")
    text = "虚构联系人 13900001111，邮箱 wang.demo@example.com，证件 110105199003071234。"
    masked, added = vault.mask_text(text)
    assert added == 3
    assert "13900001111" not in masked
    assert "wang.demo@example.com" not in masked
    assert "110105199003071234" not in masked
    assert masked.count("[[PII:") == 3
    assert vault.rehydrate(masked) == text


def test_repeated_values_are_counted_once() -> None:
    vault = MaskVault("req_unit")
    masked, added = vault.mask_text("13900001111 再次联系 13900001111")
    assert added == 1
    assert masked.count(make_token("PHONE", "13900001111")) == 2


def test_mask_messages_handles_text_parts() -> None:
    vault = MaskVault("req_unit")
    messages = [
        {"role": "user", "content": "电话 13900001111"},
        {"role": "user", "content": [{"type": "text", "text": "邮箱 wang.demo@example.com"}]},
    ]
    masked, total = vault.mask_messages(messages)
    assert total == 2
    assert "13900001111" not in masked[0]["content"]
    assert "wang.demo@example.com" not in masked[1]["content"][0]["text"]
    # The original payload must not be mutated in place.
    assert messages[0]["content"] == "电话 13900001111"


def test_persist_writes_mapping_with_ttl() -> None:
    vault = MaskVault("req_unit", redis=FakeRedis(), redis_key="gw2151:req_unit:mask", ttl_seconds=60)
    vault.mask_text("13900001111")
    asyncio.run(vault.persist())
    fake = vault.redis
    assert isinstance(fake, FakeRedis)
    assert "gw2151:req_unit:mask" in fake.store
    assert fake.ttl["gw2151:req_unit:mask"] == 60


def test_stream_rehydrator_holds_back_partial_token() -> None:
    vault = MaskVault("req_unit")
    masked, _ = vault.mask_text("联系电话 13900001111")
    token = make_token("PHONE", "13900001111")
    split = masked.index(token) + 7
    rehydrator = StreamRehydrator(vault)
    first = rehydrator.feed(masked[:split])
    assert "13900001111" not in first
    second = rehydrator.feed(masked[split:] + " 结束")
    tail = rehydrator.flush()
    assert "13900001111" in second + tail
    assert "[[PII:" not in second + tail
