# tests/test_step_budget.py — 终止条件:不限步数,靠「有没有进展」收尾
#
# 演进:agent_max_steps 从 6 改到 25,再改到 None(默认不设上限)。理由是对齐
# DSH 的 agent loop(dsh-agent-loop 的 Config 里只有 maxParallelToolCalls),
# 次数根本不是「有没有进展」的代理指标:6 步时代模型读错几次路径就撞顶,
# 而且触顶文案「请换个说法再试」还让它重跑。现在锁三件事:
#   1. 默认不设上限(agent_max_steps=None),跑十几步也能正常收尾;
#   2. 真正的终止判据是进展/资源:同名同参重复、连续几步工具全失败、
#      上下文预算(没有压缩时窗口就是硬边界);
#   3. 显式配了上限时,触顶提示必须引导「继续」而不是重述需求。
import asyncio
import json
from types import SimpleNamespace

import service.chat as chat_service
from common.event import DoneEvent, ErrorEvent, ToolCallEvent
from config.setting import get_setting
from llm.usage import TokenUsage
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


def test_no_step_cap_by_default():
    """步数上限默认关闭:终止靠进展判据,不靠「跑够几步就停」"""
    s = get_setting()
    assert s.agent_max_steps is None
    assert s.agent_repeat_limit == 3
    assert s.agent_max_failed_steps == 3
    assert 0 < s.agent_context_budget < 1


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

def test_loop_keeps_going_past_any_small_budget(monkeypatch):
    """12 步(远超旧的 6/25 量级)也能一路跑完——没有上限就没有「突然被判死」"""
    executed = []
    store, db = _env(monkeypatch, executed)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        if calls['n'] <= 12:
            yield (SimpleNamespace(content='', tool_calls=[
                _tool_call('list_dir', {'path': f'./d{calls["n"]}'}, f'call_{calls["n"]}')
            ]), 'tool_calls')
        else:
            yield (SimpleNamespace(content='目录我都看完了', tool_calls=None), 'stop')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-long'), '把目录都看一遍'))

    assert len(executed) == 12
    assert not [e for e in events if isinstance(e, ErrorEvent)]
    assert isinstance(events[-1], DoneEvent)
    assert [m.role for m in store.messages].count('tool') == 12


def test_context_budget_stops_before_another_round(monkeypatch):
    """没有压缩时上下文窗口是硬边界:快满了就停,不要把超长 prompt 送去撞 400"""
    executed = []
    _store, db = _env(monkeypatch, executed)
    mcfg = get_setting().get_model(None)
    monkeypatch.setattr(mcfg, 'context_window', 1000)
    monkeypatch.setattr(get_setting(), 'agent_context_budget', 0.9)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        if on_usage:  # 真流会在末帧回调,这里模拟「这一次 prompt 已经很大」
            on_usage(mcfg.name, TokenUsage(prompt=950, cached=0, completion=10, total=960), 20.0)
        yield (SimpleNamespace(content='', tool_calls=[
            _tool_call('list_dir', {'path': f'./d{calls["n"]}'}, f'call_{calls["n"]}')
        ]), 'tool_calls')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)

    events = _collect(chat_service.run_turn(db, RuntimeSession('s-ctx'), '看目录'))

    assert len(executed) == 1  # 第二步没开跑就被预算拦下
    errs = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errs) == 1
    assert '上下文' in errs[0].message and '950/1000' in errs[0].message
    # 提示词必须指向「新会话」:上下文满了回「继续」救不回来
    assert '新开一个会话' in errs[0].message


def test_consecutive_tool_failures_stop_the_loop(monkeypatch):
    """连着三步工具全失败 = 拿不到新信息还在硬试,该停下交回给人"""
    executed = []
    store = FakeStore()
    monkeypatch.setattr(chat_service, 'SessionStore', lambda db: store)

    async def boom(name, arguments, context=None):
        executed.append(name)
        raise RuntimeError('磁盘满了')

    monkeypatch.setattr(chat_service.registry, 'execute', boom)
    calls = {'n': 0}

    async def fake_stream(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        calls['n'] += 1
        yield (SimpleNamespace(content='', tool_calls=[
            _tool_call('write_file', {'path': f'./f{calls["n"]}.txt', 'content': 'x'}, f'call_{calls["n"]}')
        ]), 'tool_calls')

    monkeypatch.setattr(chat_service, 'chat_stream', fake_stream)

    events = _collect(chat_service.run_turn(FakeDb(), RuntimeSession('s-fail'), '写文件'))

    assert len(executed) == 3  # agent_max_failed_steps 默认 3
    errs = [e for e in events if isinstance(e, ErrorEvent)]
    assert len(errs) == 1 and '连续 3 步工具调用全部失败' in errs[0].message
    # 失败也得配对:历史里不能出现 assistant(tool_calls) 没有 tool 消息
    roles = [m.role for m in store.messages]
    assert roles.count('assistant') == 3 and roles.count('tool') == 3
