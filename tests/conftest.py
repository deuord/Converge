# tests/conftest.py — 测试基座:数据库指向 + 公共 fixture
# 数据库指向必须在导入 main / store.db 之前设好:engine 在模块导入时就绑定连接串
#
# 个人项目只有一个库(mini_agent),测试也连它,不搞独立测试库。
# 隔离靠约定:每条集成测试用 svc.delete / client.delete 清理自己造的会话(软删),
# 断言只用自己造的 session_id,不假设库里有多少既有数据(用 >= / in 而非 == 总数)。
# 这样测试真写库、真验证,但不留活跃垃圾、不依赖库里的既有状态。
import os

import pytest

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://agent:agent123@localhost:5434/mini_agent"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL


def require_db():
    """连不上库:本地跳过(纯单元测试不依赖 DB),CI 里必须失败。

    REQUIRE_DB=1 时不允许 skip —— 否则 CI 一旦忘了起 PG,整个集成测试被跳过,
    工作流显示「全绿」而实际一个数据库用例都没跑(假绿)。
    """
    from store.db import ping

    try:
        ping()
    except Exception as exc:  # noqa: BLE001 — 连接失败/驱动错都按"库不可用"处理
        if os.environ.get("REQUIRE_DB") == "1":
            pytest.fail(f"PostgreSQL 连不上且 REQUIRE_DB=1,不允许跳过: {exc}")
        pytest.skip("PostgreSQL 连不上:先 `docker compose up -d`,或设 TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def isolated_workspace(tmp_path, monkeypatch):
    """把所有测试的工作区根指向 tmp_path。

    默认 workspace_root 是仓库里的 workspaces/,不隔离的话每个用例都会在源码树里
    留下 s-tool / s-ro 这类目录(测试噪音混进真实工作区)。
    """
    from config.setting import get_setting

    monkeypatch.setattr(get_setting(), "workspace_root", str(tmp_path / "workspaces"))


@pytest.fixture()
def db():
    """直连 store 层用的 DB 会话(集成测试)"""
    require_db()
    from store.db import SessionLocal

    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture()
def client():
    """完整装配的 TestClient(跑 lifespan:DB 检查/日志/异常处理器都在)"""
    require_db()
    from fastapi.testclient import TestClient

    from main import app

    with TestClient(app) as c:
        yield c
