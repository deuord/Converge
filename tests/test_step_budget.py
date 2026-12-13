# tests/test_step_budget.py — 步数上限与空转检测(「循环 6 次就不行」那两处缺陷)
#
# 原来 agent_max_steps=6 且触顶提示是「请换个说法再试」。后果:模型读错路径、
# 试错几次就撞顶,正常任务被判死;用户还被告知要换个说法,而实际语义是「继续」
# (每回合都从库里重建上下文,发继续就是接着做)。这里锁三件事:
#   1. 默认上限够正常任务跑完(>= 20),不再是一个试错就撞的数字;
#   2. 触顶提示必须引导「继续」,不能引导重述需求;
#   3. 真正的死循环防护是「同名同参连续重复」,命中就停,且剩下的 call 仍有占位。
import asyncio
import json
from types import SimpleNamespace

import service.chat as chat_service
from common.event import ErrorEvent, ToolCallEvent
from config.setting import get_setting
from service.runtime import RuntimeSession


class FakeRow:
    pending = None

    def __init__(self):
        self.permission_mode = 'workspace'


class FakeStore:
    def __init__(self):
        self.pending = None
        self.messages = []

    def get(self, session_id):
        return FakeRow()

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


def _tool_call(name, args, call_id):
    return SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _env(monkeypatch, executed):
    store = FakeStore()
    monkeypatch.setattr(chat_service, 'SessionStore', lambda db: store)

    async def execute(name, arguments, context=None):
        executed.append((name, arguments))
        return 'ok'

    monkeypatch.setattr(chat_service.registry, 'execute', execute)
    return store, FakeDb()


def _collect(agen):
    async def drive():
        return [ev async for ev in agen]

    return asyncio.run(drive())


def test_default_step_budget_lets_normal_task_finish():
    """6 步是「读错三次路径就死」的量级,不该再是默认值"""
    s = get_setting()
    assert s.agent_max_steps >= 20
    assert s.agent_repeat_limit == 3


def test_identical_tool_calls_stop_after_repeat_limit(monkeypatch):
    """模型拿着同样的结果反复调同一个工具 → 停,而不是把 25 步烧完"""
    executed = []
    store, db = _env(monkeypatch, executed)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        yield (SimpleNamespace(content='', tool_calls=[_tool_call('read_file', {'path': 'notes.md'}, f'call_{calls["n"]}')]), 'tool_calls')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-loop'), '读笔记'))

    # 默认 repeat_limit=3:第 3 次同样的调用执行完就停,不会跑到第 4 次
    assert len(executed) == 3
    assert [e.name for e in events if isinstance(e, ToolCallEvent)] == ['read_file'] * 3
    errs = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errs) == 1 and '重复调用' in errs[0].message
    # 每条 assistant(tool_calls) 都有配对 tool 消息,历史不会缺配对上 400
    roles = [m.role for m in store.messages]
    assert roles.count('assistant') == 3 and roles.count('tool') == 3


def test_different_args_are_not_treated_as_loop(monkeypatch):
    """读文件试错(路径不同)不算空转——这正是小步数上限会误伤的正常行为"""
    executed = []
    _store, db = _env(monkeypatch, executed)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        path = f'./dir{calls["n"]}'
        yield (SimpleNamespace(content='', tool_calls=[_tool_call('list_dir', {'path': path}, f'call_{calls["n"]}')]), 'tool_calls')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)
    monkeypatch.setattr(get_setting(), 'agent_max_steps', 4)

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-probe'), '看目录'))

    assert len(executed) == 4  # 一路跑到上限,期间没有一次被判成空转
    assert [c[1]['path'] for c in executed] == ['./dir1', './dir2', './dir3', './dir4']
    errs = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errs) == 1 and '继续' in errs[0].message
    assert '换个说法' not in errs[0].message


def test_max_steps_message_tells_user_to_continue(monkeypatch):
    """触顶不是失败:上下文每回合从库重建,「继续」就是接着做"""
    executed = []
    _store, db = _env(monkeypatch, executed)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        yield (SimpleNamespace(content='', tool_calls=[_tool_call('list_dir', {'path': f'./d{calls["n"]}'}, f'call_{calls["n"]}')]), 'tool_calls')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)
    monkeypatch.setattr(get_setting(), 'agent_max_steps', 2)

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-cap'), '看目录'))

    errs = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errs) == 1
    assert '2 步' in errs[0].message and '继续' in errs[0].message
