"""runtime 注册表的 LRU 淘汰:只增不删会泄漏内存,所以超上限要淘汰最久没用的"""

import asyncio

from service import runtime
from service.runtime import RuntimeSession, get_or_create


def test_same_id_returns_same_object():
    """同一 session_id 必须拿到同一个对象——否则拿不到同一把锁,并发就串不住"""
    a = get_or_create("s-lru-1")
    b = get_or_create("s-lru-1")
    assert a is b


def test_evicts_least_recently_used(monkeypatch):
    monkeypatch.setattr(runtime, "MAX_SESSIONS", 3)
    monkeypatch.setattr(runtime, "_sessions", type(runtime._sessions)())

    get_or_create("a")
    get_or_create("b")
    get_or_create("c")
    assert len(runtime._sessions) == 3

    # a 被再次访问 → 挪到末尾,现在最久没用的是 b
    get_or_create("a")
    get_or_create("d")

    assert "d" in runtime._sessions
    assert "a" in runtime._sessions
    assert "b" not in runtime._sessions, "最久没用的 b 应被淘汰"
    assert len(runtime._sessions) == 3


def test_lru_does_not_evict_locked_session(monkeypatch):
    """回合进行中(持锁)的会话不能被 LRU 踢掉:否则第二个请求拿到新锁、同会话真并发"""
    monkeypatch.setattr(runtime, "MAX_SESSIONS", 2)
    monkeypatch.setattr(runtime, "_sessions", type(runtime._sessions)())

    async def drive():
        hot = get_or_create("hot")
        await hot.lock.acquire()  # 模拟回合正在跑、持有锁(必须 await,acquire 是协程)
        try:
            get_or_create("cold1")
            get_or_create("cold2")  # 超上限:应淘汰最久没用的 cold1,不能碰 hot
            assert "hot" in runtime._sessions, "持锁的 hot 不能被淘汰"
            assert get_or_create("hot") is hot, "仍应拿到同一个对象(同一把锁)"
        finally:
            hot.lock.release()

    asyncio.run(drive())


def test_evicted_session_rebuilds_fresh(monkeypatch):
    """被淘汰后再取要重建一个干净对象(库是真相源,内存副本可以丢)"""
    monkeypatch.setattr(runtime, "MAX_SESSIONS", 1)
    monkeypatch.setattr(runtime, "_sessions", type(runtime._sessions)())

    first = get_or_create("x")
    first.messages.append({"role": "user", "content": "残留"})
    get_or_create("y")  # 挤掉 x

    again = get_or_create("x")
    assert again is not first
    assert again.messages == []
    assert isinstance(again, RuntimeSession)
