# tests/test_chat_sse.py — /api/v1/chat SSE 链路:帧序 / error 帧 code / 落库
# LLM 用假流替换(monkeypatch),不发真实请求
import asyncio
import json
from types import SimpleNamespace

from llm.chat_stream import LLMError
from store.session_store import SessionStore


def _frames(resp) -> list[dict]:
    """SSE 响应体 → JSON 帧列表(data: 后跟一行 JSON)"""
    return [
        json.loads(line.removeprefix("data: "))
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]


def _fake_stream(texts, seen: list | None = None, finish_reason: str | None = "stop"):
    """假 LLM 流:按顺序吐文本增量;seen 收每轮收到的完整 messages(验上下文重建)

    真实 chat_stream 每轮 yield 的是 (delta, finish_reason) **元组**(见 llm/chat_stream.py),
    假流必须保持同一个契约,否则 runner 里的 `async for delta, finish_reason in ...` 解包就炸。
    finish_reason 默认 "stop"(正常结束);传 "length" 模拟被 max_tokens 截断。
    """

    async def fake(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        if seen is not None:
            seen.append(messages)
        for t in texts:
            # 只有最后一片带 finish_reason(真实流也是流末才有)
            is_last = t is texts[-1]
            yield SimpleNamespace(content=t, tool_calls=None), (
                finish_reason if is_last else None
            )

    return fake


def _fake_stream_raising(exc):
    """假 LLM 流:第一次迭代就抛异常(验 error 帧)"""

    async def fake(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        raise exc
        yield  # pragma: no cover — 有 yield 才是异步生成器

    return fake


def test_new_session_frame_order(client, monkeypatch):
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["你好", "，世界"]))
    r = client.post("/api/v1/chat", json={"content": "hi"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    frames = _frames(r)
    assert [f["type"] for f in frames] == ["session", "chunk", "chunk", "done"]
    assert frames[1]["content"] == "你好"
    assert frames[2]["content"] == "，世界"
    assert frames[0]["session_id"]


def test_multi_turn_persisted_and_history_rebuilt(client, monkeypatch, db):
    seen: list = []
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["一答"], seen))
    sid = _frames(client.post("/api/v1/chat", json={"content": "第一问"}))[0]["session_id"]

    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["二答"], seen))
    frames = _frames(client.post("/api/v1/chat", json={"content": "第二问", "session_id": sid}))
    assert frames[0] == {"type": "session", "session_id": sid}

    msgs = SessionStore(db).list_messages(sid)
    assert [(m.role, m.content) for m in msgs] == [
        ("user", "第一问"),
        ("assistant", "一答"),
        ("user", "第二问"),
        ("assistant", "二答"),
    ]
    # 上下文重建:第二轮 LLM 收到的 messages 带着第一轮历史(库是唯一真相)
    assert seen[1] == [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "一答"},
        {"role": "user", "content": "第二问"},
    ]


def test_missing_session_error_frame_has_404(client):
    frames = _frames(client.post("/api/v1/chat", json={"content": "hi", "session_id": "nope"}))
    assert frames == [{"type": "error", "code": 404, "message": "session 不存在或已删除: nope"}]


def test_soft_deleted_session_error_frame_has_404(client, db):
    store = SessionStore(db)
    row = store.create()
    db.commit()
    store.delete(row.session_id)
    db.commit()
    frames = _frames(client.post("/api/v1/chat", json={"content": "hi", "session_id": row.session_id}))
    assert frames[0]["type"] == "error" and frames[0]["code"] == 404


def test_first_turn_sets_title(client, monkeypatch, db):
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["好的"]))
    sid = _frames(client.post("/api/v1/chat", json={"content": "帮我看看这个bug\n第二行不参与"}))[0]["session_id"]

    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["再答"]))
    client.post("/api/v1/chat", json={"content": "第二问", "session_id": sid})

    row = SessionStore(db).get(sid)
    assert row.title == "帮我看看这个bug"  # 只取首行


def test_llm_failure_error_frame_has_502(client, monkeypatch):
    """上游 LLM 故障 → 502 + 安全话术;原始异常文本(可能带 key)绝不回灌前端"""
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream_raising(LLMError("sk-secret-不应外泄")))
    frames = _frames(client.post("/api/v1/chat", json={"content": "hi"}))
    assert [f["type"] for f in frames] == ["session", "error"]
    assert frames[1]["code"] == 502
    assert "sk-secret" not in frames[1]["message"]  # 不泄漏内部文本
    assert frames[1]["message"] == "大模型调用失败,请稍后重试"


def test_internal_failure_error_frame_has_500(client, monkeypatch):
    """非 LLM 的内部异常 → 500 + 兜底话术,同样不外泄 str(e)"""
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream_raising(RuntimeError("db password=xxx")))
    frames = _frames(client.post("/api/v1/chat", json={"content": "hi"}))
    assert [f["type"] for f in frames] == ["session", "error"]
    assert frames[1]["code"] == 500
    assert "db password" not in frames[1]["message"]
    assert frames[1]["message"] == "服务器内部错误"


def test_truncated_reply_stops_immediately(client, monkeypatch, db):
    """截断必须一轮就收尾:不能带着空 tool_calls 空转到 max_steps(白烧 LLM 调用)"""
    calls: list = []

    def counting_fake(texts, **kw):
        inner = _fake_stream(texts, finish_reason="length")

        async def fake(messages, model=None, tools=None, on_usage=None, system_suffix=None):
            calls.append(1)
            async for item in inner(messages, model=model, tools=tools):
                yield item

        return fake

    monkeypatch.setattr("service.chat.chat_stream", counting_fake(["半截话"]))
    frames = _frames(client.post("/api/v1/chat", json={"content": "写一篇长文"}))

    assert len(calls) == 1, "截断后不应继续调 LLM"
    assert [f["type"] for f in frames] == ["session", "chunk", "error"]
    # 截断是"任务没跑完"(422),不是 LLM 故障(502),也不是内部错误(500)
    assert frames[-1]["code"] == 422
    assert "截断" in frames[-1]["message"]

    # 半截正文也要落库,且明确标注被截断
    sid = frames[0]["session_id"]
    msgs = SessionStore(db).list_messages(sid)
    assert msgs[-1].role == "assistant"
    assert "半截话" in msgs[-1].content
    assert "截断" in msgs[-1].content


def test_truncated_with_half_json_tool_call_is_422_not_502(client, monkeypatch):
    """回归 bug:截断时模型常正输出到 tool_call 的半截 arguments JSON。

    原来 parse_tool_calls 在 truncated 判断之前 → 半截 JSON 抛 JSONDecodeError
    → 被外层吞成 502 + 裸文本,用户既看不到"截断"提示、半截正文也没标注。
    修法:先判 truncated 再 parse。本测试喂一个 finish_reason=length 且带半截
    tool_call 的流,断言拿到的是 422 "截断"帧,而不是 500/502。
    """
    from types import SimpleNamespace

    fn = SimpleNamespace(name="read_file", arguments='{"path": "半截')

    async def fake(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        yield SimpleNamespace(
            content="先说一半",
            tool_calls=[SimpleNamespace(index=0, id="call_half", function=fn)],
        ), "length"  # 流末:截断 + 半截 JSON 同时在

    monkeypatch.setattr("service.chat.chat_stream", fake)
    frames = _frames(client.post("/api/v1/chat", json={"content": "读文件"}))
    assert [f["type"] for f in frames] == ["session", "chunk", "error"]
    assert frames[-1]["code"] == 422
    assert "截断" in frames[-1]["message"]
    # 关键:不能是半截 JSON 泄漏出来的 JSONDecodeError 裸文本 / 500
    assert "JSONDecode" not in frames[-1]["message"]


def test_disconnect_cancel_runs_runner_finally(monkeypatch):
    """回归 bug:客户端断连时 router 取消挂起的 __anext__ 后若不 await,
    aclosing 的 aclose() 会撞上"异步生成器仍在运行"抛 RuntimeError,而且
    run_turn 的 finally(保半截正文 / 补 tool 占位)根本不执行,历史残留
    无配对的 tool_calls → 下一轮重建上下文时上游 400。
    """
    import router.chat as chat_router

    fake_row = SimpleNamespace(session_id="s-disconnect")

    class FakeSvc:
        def __init__(self, db):
            pass

        def create(self):
            return fake_row

        def get(self, sid):
            return fake_row

    finalized: list[bool] = []

    async def slow_run_turn(db, session, user_text, model=None):
        try:
            yield SimpleNamespace(
                model_dump=lambda: {"type": "chunk", "content": "半"}
            )
            await asyncio.sleep(60)  # 模拟 LLM 思考中,等待被断连取消
        finally:
            finalized.append(True)

    monkeypatch.setattr(chat_router, "SessionService", FakeSvc)
    monkeypatch.setattr(
        chat_router, "get_or_create", lambda sid: SimpleNamespace(session_id=sid)
    )
    monkeypatch.setattr(chat_router, "run_turn", slow_run_turn)

    async def make_events(session):
        async for ev in slow_run_turn(object(), session, "hi"):
            yield ev

    async def drive():
        got = 0
        # _sse_stream(session_id=None → 新建会话, make_events → 事件流)
        async for _ in chat_router._sse_stream(None, make_events, object()):
            got += 1
            if got == 2:  # session 帧 + 一个 chunk 帧后,模拟客户端断连
                break

    asyncio.run(drive())
    assert finalized, "断连后 run_turn 的 finally 必须执行完"
