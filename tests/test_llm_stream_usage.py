# tests/test_llm_stream_usage.py — 不 mock chat_stream,只假 SDK:测真流式循环与 usage 归一
#
# 为什么值得单独一层:token 记账是 P0-1 的核心能力,而其余测试都 monkeypatch 掉了
# service.chat.chat_stream,等于把"读 chunk / 收 usage / 调 on_usage"整段跳过了。
# 这里用假 AsyncStream 走真实代码路径:chunk 形状与 SDK 一致(choices/delta/usage)。
import asyncio
from types import SimpleNamespace

import pytest

import llm.chat_stream as cs
from llm.chat_stream import LLMError
from llm.usage import TokenUsage, from_sdk_usage


def _delta(text):
    return SimpleNamespace(choices=[SimpleNamespace(delta=text, finish_reason=None)])


def _finish(reason):
    return SimpleNamespace(choices=[SimpleNamespace(delta=None, finish_reason=reason)])


def _usage_chunk(usage):
    """末尾空 choices 的 chunk(include_usage=True 时服务端才发)"""
    return SimpleNamespace(choices=[], usage=usage)


def _openai_usage(prompt=100, completion=20, total=120, cached=80):
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
    )


class FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def __aiter__(self):
        async def gen():
            for c in self._chunks:
                yield c

        return gen()

    async def close(self):
        self.closed = True


def _patch(monkeypatch, chunks=None, raise_exc=None):
    """替换 _get_client:返回一个记录 create 参数、吐出固定 chunk 列表的假 SDK"""
    state = SimpleNamespace(captured=[], stream=None)

    class FakeCompletions:
        async def create(self, **kwargs):
            state.captured.append(kwargs)
            if raise_exc is not None:
                raise raise_exc
            state.stream = FakeStream(chunks)
            return state.stream

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    monkeypatch.setattr(cs, '_get_client', lambda mcfg: FakeClient())
    return state


def _drive(coro_factory):
    return asyncio.run(coro_factory())


def test_deltas_and_finish_reason_passthrough(monkeypatch):
    state = _patch(monkeypatch, [_delta('你'), _delta('好'), _finish('stop')])
    got = []

    async def run():
        async for delta, finish in cs.chat_stream([{'role': 'user', 'content': 'hi'}]):
            got.append((delta, finish))

    _drive(run)
    assert [g[0] for g in got] == ['你', '好', None]
    assert got[-1][1] == 'stop'
    assert state.captured[0]['stream'] is True
    assert state.captured[0]['stream_options'] == {'include_usage': True}


def test_on_usage_receives_openai_cached_tokens(monkeypatch):
    _patch(monkeypatch, [_delta('答'), _usage_chunk(_openai_usage(prompt=1000, completion=50, total=1050, cached=900))])
    seen = []

    async def run():
        async for _ in cs.chat_stream(
            [{'role': 'user', 'content': 'hi'}],
            on_usage=lambda alias, usage, ms: seen.append((alias, usage, ms)),
        ):
            pass

    _drive(run)
    assert len(seen) == 1
    alias, usage, latency_ms = seen[0]
    assert usage == TokenUsage(prompt=1000, cached=900, completion=50, total=1050)
    assert usage.cache_hit_rate == 0.9
    assert latency_ms >= 0
    assert alias


def test_on_usage_reads_deepseek_top_level_field(monkeypatch):
    deepseek = SimpleNamespace(
        prompt_tokens=800,
        completion_tokens=100,
        total_tokens=900,
        prompt_cache_hit_tokens=600,
    )
    _patch(monkeypatch, [_delta('答'), _usage_chunk(deepseek)])
    seen = []

    async def run():
        async for _ in cs.chat_stream(
            [{'role': 'user', 'content': 'hi'}],
            on_usage=lambda alias, usage, ms: seen.append(usage),
        ):
            pass

    _drive(run)
    assert seen[0].cached == 600
    assert seen[0].cache_hit_rate == 0.75


def test_extra_field_survives_sdk_model_extra(monkeypatch):
    """SDK 不认识 prompt_cache_hit_tokens 时会塞进 model_extra,归一必须查这里"""
    usage = SimpleNamespace(
        prompt_tokens=400,
        completion_tokens=10,
        total_tokens=410,
        model_extra={'prompt_cache_hit_tokens': 300},
    )
    assert from_sdk_usage(usage).cached == 300


def test_no_usage_chunk_means_no_on_usage(monkeypatch):
    """上游断流/不支持 usage:宁可少一行账,也不写 total=0 的假账"""
    _patch(monkeypatch, [_delta('半截')])
    seen = []

    async def run():
        async for _ in cs.chat_stream(
            [{'role': 'user', 'content': 'hi'}],
            on_usage=lambda alias, usage, ms: seen.append(usage),
        ):
            pass

    _drive(run)
    assert seen == []


def test_usage_riding_on_choices_chunk_is_not_lost(monkeypatch):
    """DeepSeek 把 usage 挂在最后一帧(choices 非空、finish_reason=stop)上。

    只从"choices 为空"的分支里收 usage 会漏掉这种形状:协议上两家都合法,
    但账本会少一行、状态条冻在第一轮(2026-12-13 真实踩到)。
    """
    deepseek_usage = SimpleNamespace(
        prompt_tokens=35, completion_tokens=42, total_tokens=77, prompt_cache_hit_tokens=0
    )
    tail = SimpleNamespace(
        choices=[SimpleNamespace(delta=None, finish_reason='stop')], usage=deepseek_usage
    )
    _patch(monkeypatch, [_delta('答'), tail])
    seen, finishes = [], []

    async def run():
        async for delta, finish in cs.chat_stream(
            [{'role': 'user', 'content': 'hi'}],
            on_usage=lambda alias, usage, ms: seen.append(usage),
        ):
            finishes.append(finish)

    _drive(run)
    assert len(seen) == 1
    assert seen[0] == TokenUsage(prompt=35, cached=0, completion=42, total=77)
    # 带 usage 的那一帧照样要把 finish_reason 透传出去,不能吞
    assert finishes == [None, 'stop']


def test_usage_total_defaults_and_cached_clamped():
    """total 缺省回退 prompt+completion;命中数脏成大于 prompt 时钳住,否则成本算负数"""
    no_total = from_sdk_usage(SimpleNamespace(prompt_tokens=10, completion_tokens=5))
    assert no_total.total == 15
    assert no_total.cached == 0
    dirty = from_sdk_usage(SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15, prompt_cache_hit_tokens=99))
    assert dirty.cached == 10


def test_create_failure_raises_llm_error_without_leaking_secret(monkeypatch):
    _patch(monkeypatch, raise_exc=RuntimeError('401 api_key=sk-secret-abc'))

    async def run():
        async for _ in cs.chat_stream([{'role': 'user', 'content': 'hi'}]):
            pass

    with pytest.raises(LLMError) as excinfo:
        _drive(run)
    assert 'sk-secret' not in str(excinfo.value)
    assert 'api_key' not in str(excinfo.value)


def test_stream_closed_when_consumer_breaks(monkeypatch):
    """用户取消/断连时生成器被 aclose,finally 必须关流,否则连接泄漏"""
    state = _patch(monkeypatch, [_delta('一'), _delta('二')])

    async def run():
        gen = cs.chat_stream([{'role': 'user', 'content': 'hi'}])
        async for _ in gen:
            break
        await gen.aclose()

    _drive(run)
    assert state.stream.closed is True


def test_stream_close_failure_is_swallowed(monkeypatch):
    """关流失败不能掩盖已经送达的正文/原始异常,只记日志"""

    class BadCloseStream(FakeStream):
        async def close(self):
            raise RuntimeError('close failed')

    class FakeCompletions:
        async def create(self, **kwargs):
            return BadCloseStream([_delta('答')])

    class FakeClient:
        chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(cs, '_get_client', lambda mcfg: FakeClient())
    got = []

    async def run():
        async for delta, _finish in cs.chat_stream([{'role': 'user', 'content': 'hi'}]):
            got.append(delta)

    _drive(run)
    assert got == ['答']


def test_client_cached_per_loop_and_rebuilt_after_loop_change():
    """uvicorn 单 loop 复用 client;测试里 asyncio.run 换 loop 时必须重建(否则 Event loop is closed)"""
    from config.setting import get_setting

    mcfg = get_setting().get_model(None)

    async def grab():
        return cs._get_client(mcfg)

    first = asyncio.run(grab())
    second = asyncio.run(grab())
    assert first is not second  # loop 已换,旧 client 绑在关闭的 loop 上

    async def twice():
        return cs._get_client(mcfg), cs._get_client(mcfg)

    a, b = asyncio.run(twice())
    assert a is b  # 同一 loop 内复用

    try:
        asyncio.run(cs.close_clients())
    finally:
        cs._clients.clear()
