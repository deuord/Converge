# main.py — FastAPI 入口:建 app、装配基建(日志/异常处理/请求日志)、挂路由
# 启动:uv run uvicorn main:app --reload
from contextlib import asynccontextmanager

from fastapi import FastAPI

from common.logging import RequestLogMiddleware, setup_logging
from common.response import register_exception_handlers
from config.setting import get_setting
from llm.chat_stream import close_clients
from router.chat import router as chat_router
from router.health import router as health_router
from router.session import router as session_router
from store.db import ping

# 先加载配置再初始化日志:漏配 key / yaml 导入就报错;之后所有日志都是 JSON(structlog)
setup_logging(get_setting().log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即检查 DB 连通:库没起/连接串配错,启动就报错,不要等第一个请求
    ping()
    yield
    # 关停:回收 llm/chat_stream 模块级缓存的全部 LLM client(连接池干净收尾)
    await close_clients()


app = FastAPI(title="Converge", lifespan=lifespan)
app.add_middleware(RequestLogMiddleware)
register_exception_handlers(app)
app.include_router(health_router)
app.include_router(chat_router)
app.include_router(session_router)
