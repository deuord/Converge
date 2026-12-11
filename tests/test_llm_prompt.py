# tests/test_llm_prompt.py — v2.4 system prompt 注入:幂等 + 不篡改调用方 messages
import asyncio

import llm.chat_stream as cs


class FakeStream:
    def __init__(self):
        self.closed = False

    def __aiter__(self):
        async def gen():
            if False:
                yield None
        return gen()

    async def close(self):
        self.closed = True


def _patch_client(monkeypatch, captured):
    class FakeCompletions:
        async def create(self, **kwargs):
            captured.append(kwargs)
            return FakeStream()

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    monkeypatch.setattr(cs, "_get_client", lambda mcfg: FakeClient())


def test_system_prompt_injected_once(monkeypatch):
    captured = []
    _patch_client(monkeypatch, captured)

    async def drive():
        async for _ in cs.chat_stream([{"role": "user", "content": "hi"}]):
            pass

    asyncio.run(drive())
    messages = captured[0]["messages"]
    assert messages[0]["role"] == "system"
    assert "ask_user" in messages[0]["content"]
    assert any(m["role"] == "user" for m in messages)


def test_system_prompt_not_duplicated_when_caller_has_one(monkeypatch):
    captured = []
    _patch_client(monkeypatch, captured)

    async def drive():
        async for _ in cs.chat_stream([
            {"role": "system", "content": "自定义人设"},
            {"role": "user", "content": "hi"},
        ]):
            pass

    asyncio.run(drive())
    messages = captured[0]["messages"]
    assert messages[0]["content"] == "自定义人设"  # 不覆盖、不重复插
    assert sum(1 for m in messages if m["role"] == "system") == 1
