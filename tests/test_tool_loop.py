# tests/test_tool_loop.py — run_turn 里普通工具的执行分支(成功/失败)与消息配对
#
# 断点测试只走到 run_command 的 confirm 拦截和 ask_user 提问两条路,真正"执行工具"
# 那段(registry.execute → 回灌 tool 消息 → ToolCallEvent)此前没测。这里的契约是:
# 无论工具成功还是抛异常,assistant(tool_calls) 后面必须跟一条同 id 的 tool 消息——
# 少一条,下次请求重建上下文时上游直接 400。
import asyncio
from types import SimpleNamespace

import service.chat as chat_service
from common.event import DoneEvent, ToolCallEvent
from service.runtime import RuntimeSession


class FakeRow:
    pending = None

    def __init__(self, mode='workspace'):
        # 默认档;只读用例传 'readonly'
        self.permission_mode = mode


class FakeStore:
    def __init__(self, mode='workspace'):
        self.pending = None
        self.messages = []
        self.mode = mode

    def get(self, session_id):
        return FakeRow(self.mode)

    def save_pending(self, session_id, pending):
        self.pending = pending

    def save_title(self, session_id, title):
        pass

    def append_message(self, model, session_id, role, content=None, tool_calls=None, tool_call_id=None):
        self.messages.append(SimpleNamespace(
            role=role, content=content, tool_calls=tool_calls, tool_call_id=tool_call_id
        ))

    def list_messages(self, session_id):
        return self.messages


class FakeDb:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _tool_call(name, args, call_id='call_1'):
    import json

    return SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _stream_factory(call):
    """第一次调用返回一个工具调用,第二次返回收尾文本(ReAct 两轮)"""
    seen = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        seen['n'] += 1
        if seen['n'] == 1:
            yield (SimpleNamespace(content='', tool_calls=[call]), 'tool_calls')
        else:
            yield (SimpleNamespace(content='全部完成', tool_calls=None), None)

    return fake_stream


def _env(monkeypatch, execute, mode='workspace'):
    store = FakeStore(mode)
    monkeypatch.setattr(chat_service, 'SessionStore', lambda db: store)
    monkeypatch.setattr(chat_service.registry, 'execute', execute)
    return store, FakeDb()


def _collect(agen):
    async def drive():
        return [ev async for ev in agen]

    return asyncio.run(drive())


def test_normal_tool_executes_and_pairs_message(monkeypatch):
    async def execute(name, arguments, context=None):
        assert name == 'list_dir'
        assert arguments == {'path': '.'}
        assert context and 'db' in context and 'session_id' in context  # 依赖注入
        return '目录内容'

    store, db = _env(monkeypatch, execute)
    monkeypatch.setattr(chat_service, 'chat_stream', _stream_factory(_tool_call('list_dir', {'path': '.'})))

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-tool'), '看目录'))

    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].name == 'list_dir'
    assert tool_events[0].result == '目录内容'
    assert any(isinstance(e, DoneEvent) for e in events)

    roles = [m.role for m in store.messages]
    assert roles == ['user', 'assistant', 'tool', 'assistant']
    tool_msg = store.messages[2]
    assert tool_msg.tool_call_id == 'call_1'
    assert tool_msg.content == '目录内容'
    assert db.commits >= 2  # 每条 tool 消息单独提交


def test_readonly_mode_denies_write_and_still_pairs(monkeypatch):
    """只读模式:写工具不执行,但拒绝也是业务结果——照常回灌 tool 消息,模型能改做法

    这是最容易写错的一条:被拒绝时如果直接 continue / return,tool_call 就没配对的
    tool 消息,下次请求重组上下文时上游直接 400。
    """

    async def execute(name, arguments, context=None):
        raise AssertionError('只读模式下不该走到 registry.execute')

    store, db = _env(monkeypatch, execute, mode='readonly')
    monkeypatch.setattr(
        chat_service,
        'chat_stream',
        _stream_factory(_tool_call('write_file', {'path': 'a.txt', 'content': 'x'})),
    )

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-ro'), '写文件'))

    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert tool_events and tool_events[0].result.startswith('工具调用被拒绝')
    assert '只读' in tool_events[0].result
    assert any(isinstance(e, DoneEvent) for e in events)
    assert [m.role for m in store.messages] == ['user', 'assistant', 'tool', 'assistant']
    assert store.messages[2].tool_call_id == 'call_1'


def test_tool_failure_is_wrapped_and_still_paired(monkeypatch):
    async def boom(name, arguments, context=None):
        raise ValueError('磁盘满了')

    store, db = _env(monkeypatch, boom)
    monkeypatch.setattr(chat_service, 'chat_stream', _stream_factory(_tool_call('write_file', {'path': 'a.txt'})))

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-fail'), '写文件'))

    # 工具失败是业务结果:回灌错误文本让模型自纠,而不是把整轮打成 500
    tool_events = [e for e in events if isinstance(e, ToolCallEvent)]
    assert tool_events and '磁盘满了' in tool_events[0].result
    assert any(isinstance(e, DoneEvent) for e in events)
    assert db.rollbacks >= 1  # 事务可能 aborted,必须回滚恢复可用
    tool_msg = store.messages[2]
    assert tool_msg.role == 'tool' and tool_msg.tool_call_id == 'call_1'
    assert '工具执行失败' in tool_msg.content

