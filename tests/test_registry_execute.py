# tests/test_registry_execute.py — ToolRegistry.execute 的依赖注入与调度语义
#
# 这里测的是"框架只注入工具声明过的参数"这一层:漏了它,list_dir(path) 会被塞进
# db/session_id 直接 TypeError 500;或者反过来,模型伪造 session_id 顶掉真实值造成越权。
import asyncio

import pytest

from tool.registry import ToolRegistry


def _register(reg, name, handler, params=None):
    reg.register(
        name=name,
        description='d',
        parameters=params or {'type': 'object', 'properties': {}},
        handler=handler,
    )


def test_definitions_shape_and_duplicate_rejected():
    reg = ToolRegistry()
    _register(reg, 't', lambda: 'ok')
    assert reg.definitions[0]['type'] == 'function'
    assert reg.definitions[0]['function']['name'] == 't'
    with pytest.raises(ValueError, match='已注册'):
        _register(reg, 't', lambda: 'ok')


def test_execute_unknown_tool_raises():
    with pytest.raises(ValueError, match='未注册'):
        asyncio.run(ToolRegistry().execute('nope', {}))


def test_context_filtered_to_declared_params():
    reg = ToolRegistry()
    _register(reg, 'touch', lambda path: f'touched {path}')
    out = asyncio.run(reg.execute('touch', {'path': 'a.txt'}, {'db': object(), 'session_id': 's1'}))
    assert out == 'touched a.txt'  # db/session_id 被过滤,不炸 TypeError


def test_undeclared_arguments_dropped():
    reg = ToolRegistry()
    _register(reg, 'one', lambda a: a)
    assert asyncio.run(reg.execute('one', {'a': 1, 'b': 2})) == 1


def test_var_keyword_handler_gets_everything():
    reg = ToolRegistry()
    _register(reg, 'any', lambda **kw: dict(kw))
    assert asyncio.run(reg.execute('any', {'a': 1}, {'b': 2})) == {'a': 1, 'b': 2}


def test_async_handler_is_awaited():
    reg = ToolRegistry()

    async def handler(x):
        await asyncio.sleep(0)
        return x * 2

    _register(reg, 'double', handler)
    assert asyncio.run(reg.execute('double', {'x': 21})) == 42


def test_sync_handler_runs_off_the_event_loop():
    """同步阻塞 handler 必须丢线程池:否则一个 read_file 会卡住所有并发会话的流式输出"""
    reg = ToolRegistry()
    import threading

    main_thread = threading.get_ident()

    def who():
        return threading.get_ident()

    _register(reg, 'who', who)
    assert asyncio.run(reg.execute('who', {})) != main_thread

