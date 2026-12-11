# tests/test_breakpoint.py — v2.1 断点续跑:confirm 拦截 / approve / reject / 串题防护
# 用假 store + 假 db + 假 LLM 流,不依赖真实 PostgreSQL,测的是 service 层真逻辑
import asyncio
from types import SimpleNamespace

import pytest

import service.chat as chat_service
from common.event import ConfirmRequestEvent, DoneEvent, ErrorEvent, ToolCallEvent
from service.runtime import RuntimeSession


class FakeRow:
    def __init__(self, pending):
        self.pending = pending


class FakeStore:
    """内存版 SessionStore,只实现 runner 用到的几个方法"""

    def __init__(self):
        self.pending = None
        self.messages: list = []

    def get(self, session_id):
        return FakeRow(self.pending)

    def save_pending(self, session_id, pending):
        self.pending = pending

    def save_title(self, session_id, title):
        pass

    def append_message(self, model, session_id, role, content=None, tool_calls=None, tool_call_id=None):
        self.messages.append(
            SimpleNamespace(role=role, content=content, tool_calls=tool_calls, tool_call_id=tool_call_id)
        )

    def list_messages(self, session_id):
        return self.messages


class FakeDb:
    def commit(self):
        pass

    def rollback(self):
        pass


def _cmd_call(cmd="python test.py"):
    return SimpleNamespace(
        index=0,
        id="call_cmd",
        function=SimpleNamespace(name="run_command", arguments=f'{{"cmd": "{cmd}"}}'),
    )


def _text_delta(text):
    return SimpleNamespace(content=text, tool_calls=None)


def _collect(agen):
    """把 async generator 收成列表"""
    async def drive():
        return [ev async for ev in agen]
    return asyncio.run(drive())


@pytest.fixture()
def fake_env(monkeypatch):
    store = FakeStore()

    def make_store(db):
        return store

    executed: list = []

    async def fake_execute(name, arguments, context=None):
        executed.append((name, arguments))
        return "命令输出:验证通过"

    monkeypatch.setattr(chat_service, "SessionStore", make_store)
    monkeypatch.setattr(chat_service.registry, "execute", fake_execute)
    return store, FakeDb(), executed


def test_run_turn_stops_at_confirm_and_saves_pending(fake_env, monkeypatch):
    """非白名单命令 → 存断点 + ConfirmRequestEvent + 结束本段(不执行命令)"""
    store, db, executed = fake_env

    async def fake_stream(messages, model=None, tools=None):
        yield (_text_delta(""), "tool_calls")
        # 上面那片没有 tool_calls,改在第二片给;模拟真实流:首片只有 delta
        yield (SimpleNamespace(content="", tool_calls=[_cmd_call()]), None)

    monkeypatch.setattr(chat_service, "chat_stream", fake_stream)
    session = RuntimeSession("s-confirm")

    events = _collect(chat_service.run_turn(db, session, "跑测试"))

    assert any(isinstance(e, ConfirmRequestEvent) for e in events), events
    assert not executed, "确认前绝不能执行命令"
    assert store.pending is not None
    assert store.pending["kind"] == "confirm"
    assert store.pending["tool_call_id"] == "call_cmd"
    assert store.pending["call_index"] == 0
    assert store.pending["args"]["cmd"] == "python test.py"
    assert store.pending["expires_at"] is None  # confirm 永不超时


def test_resume_approve_executes_and_continues(fake_env, monkeypatch):
    """同意 → 执行命令 + 补 tool 消息 + 从下一段继续 → done"""
    store, db, executed = fake_env
    store.pending = {
        "kind": "confirm", "step": 1, "call_index": 0,
        "calls": [{"id": "call_cmd", "name": "run_command", "arguments": {"cmd": "python test.py"}}],
        "tool_call_id": "call_cmd", "name": "run_command",
        "args": {"cmd": "python test.py"}, "created_at": 0, "expires_at": None,
        "model": None,
    }
    # 先落一条 assistant(tool_calls) 历史,模拟断点前的状态
    store.messages.append(
        SimpleNamespace(
            role="assistant", content=None,
            tool_calls=[{"id": "call_cmd", "name": "run_command", "arguments": {"cmd": "python test.py"}}],
            tool_call_id=None,
        )
    )

    streams = 0

    async def fake_stream(messages, model=None, tools=None):
        nonlocal streams
        streams += 1
        yield (_text_delta("全部完成"), "stop")

    monkeypatch.setattr(chat_service, "chat_stream", fake_stream)
    session = RuntimeSession("s-approve")

    events = _collect(
        chat_service.resume_turn(
            db, session,
            {"tool_call_id": "call_cmd", "kind": "confirm", "approve": True},
        )
    )

    assert executed == [("run_command", {"cmd": "python test.py"})]
    assert store.pending is None, "续跑后断点应清空"
    assert any(isinstance(e, ToolCallEvent) and "验证通过" in e.result for e in events)
    assert any(isinstance(e, DoneEvent) for e in events), events
    tool_msgs = [m for m in store.messages if m.role == "tool"]
    assert tool_msgs and tool_msgs[-1].tool_call_id == "call_cmd"


def test_resume_reject_does_not_execute(fake_env, monkeypatch):
    """拒绝 → 不执行命令,回灌'用户拒绝'文本"""
    store, db, executed = fake_env
    store.pending = {
        "kind": "confirm", "step": 1, "call_index": 0,
        "calls": [{"id": "call_cmd", "name": "run_command", "arguments": {"cmd": "python test.py"}}],
        "tool_call_id": "call_cmd", "name": "run_command",
        "args": {"cmd": "python test.py"}, "created_at": 0, "expires_at": None,
        "model": None,
    }
    store.messages.append(
        SimpleNamespace(role="assistant", content=None, tool_calls=[], tool_call_id=None)
    )

    async def fake_stream(messages, model=None, tools=None):
        yield (_text_delta("好的,那不跑了"), "stop")

    monkeypatch.setattr(chat_service, "chat_stream", fake_stream)
    session = RuntimeSession("s-reject")

    events = _collect(
        chat_service.resume_turn(
            db, session,
            {"tool_call_id": "call_cmd", "kind": "confirm", "approve": False},
        )
    )

    assert not executed, "拒绝后绝不能执行命令"
    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert tool_events and "用户拒绝" in tool_events[0].result


def test_resume_wrong_tool_call_id_rejected(fake_env):
    """串题防护:tool_call_id 不匹配 → 400 错误,不动断点、不执行"""
    store, db, executed = fake_env
    store.pending = {
        "kind": "confirm", "tool_call_id": "call_real", "call_index": 0,
        "calls": [], "name": "run_command", "args": {"cmd": "ls"}, "step": 1,
    }
    session = RuntimeSession("s-wrong")

    events = _collect(
        chat_service.resume_turn(
            db, session,
            {"tool_call_id": "call_fake", "kind": "confirm", "approve": True},
        )
    )

    assert any(isinstance(e, ErrorEvent) and "不匹配" in e.message for e in events)
    assert store.pending is not None, "串题时断点不能被清掉"
    assert not executed


def test_resume_without_pending_rejected(fake_env):
    """无断点时 resume → 400 错误"""
    _store, db, executed = fake_env
    session = RuntimeSession("s-nopending")

    events = _collect(
        chat_service.resume_turn(
            db, session,
            {"tool_call_id": "x", "kind": "confirm", "approve": True},
        )
    )

    assert any(isinstance(e, ErrorEvent) and "没有待回答" in e.message for e in events)
    assert not executed


def test_new_message_with_pending_rejected(fake_env, monkeypatch):
    """已有 pending 时发新消息 → 400 错误,不追加 user 消息"""
    store, db, _executed = fake_env
    store.pending = {"kind": "confirm", "tool_call_id": "call_x", "call_index": 0, "calls": []}

    async def boom_stream(*a, **kw):
        yield (_text_delta("不该到这里"), "stop")
    monkeypatch.setattr(chat_service, "chat_stream", boom_stream)

    session = RuntimeSession("s-busy")
    events = _collect(chat_service.run_turn(db, session, "新消息"))

    assert any(isinstance(e, ErrorEvent) and "请先回答" in e.message for e in events)
    assert not any(m.role == "user" for m in store.messages), "有 pending 时不许追加新消息"
