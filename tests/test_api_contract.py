# tests/test_api_contract.py — HTTP 契约校验:ChatRequest 长度约束 + 500 兜底 CORS


def test_chat_empty_content_rejected(client):
    """空字符串 content 应被 400 拒绝(min_length=1)"""
    r = client.post("/api/v1/chat", json={"content": ""})
    assert r.status_code == 400
    assert r.json()["code"] == 400


def test_chat_too_long_content_rejected(client):
    """超长 content 应被 400 拒绝(max_length=100_000),防止 10MB 塞进 LLM"""
    r = client.post("/api/v1/chat", json={"content": "x" * 100_001})
    assert r.status_code == 400


def test_unhandled_exception_has_cors_header(monkeypatch):
    """500 兜底必须带 CORS 头——否则浏览器读不到错误 envelope(opaque error)"""
    from fastapi import APIRouter
    from fastapi.testclient import TestClient

    from main import app  # conftest 已在收集阶段设好 DATABASE_URL

    # 挂一个必然抛错的路径,验证全局 handler 的 500 响应带 ACAO。
    # raise_server_exceptions=False:TestClient 默认会把未捕获异常重新抛给测试进程,
    # 这里要的是它返回的 500 响应(和浏览器看到的一致),所以关掉重抛。
    router = APIRouter()

    @router.get("/_boom")
    def boom():
        raise RuntimeError("db password=secret")

    app.include_router(router)
    # 不进 with:lifespan 会 ping 数据库,但本测试只验证异常处理器 + CORS,
    # 不需要 DB;TestClient 不进上下文就不跑 lifespan,中间件/异常处理器照常生效。
    c = TestClient(app, raise_server_exceptions=False)
    r = c.get("/_boom", headers={"Origin": "http://localhost:5173"})
    assert r.status_code == 500
    assert r.json()["code"] == 500
    assert r.json()["message"] == "服务器内部错误"
    assert "db password" not in r.text  # 内部细节不出现在响应体
    assert r.headers.get("Access-Control-Allow-Origin") == "http://localhost:5173"
