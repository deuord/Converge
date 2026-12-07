"""runtime 注册表的 LRU 淘汰:只增不删会泄漏内存,所以超上限要淘汰最久没用的"""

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
