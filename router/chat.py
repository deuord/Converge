# router/chat.py — HTTP + SSE:收消息 → 调 service 层 → 事件转 SSE 推回
# 本层只做协议转换,不写业务:业务都在 service/chat.py
import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from common.event import ErrorEvent
from common.response import CODE_INTERNAL_ERROR, CODE_NOT_FOUND
from router.schema import ChatRequest
from router.sse import sse
from service.chat import run_turn
from service.runtime import get_or_create
from service.session import SessionService
from store.db import get_db

router = APIRouter(tags=["chat"])
logger = structlog.get_logger(__name__)


def _register():
    router.add_api_route("/api/v1/chat", chat, methods=["POST"])


async def chat(req: ChatRequest, db: Annotated[Session, Depends(get_db)]):
    """SSE 流:data: 后跟一行 JSON(首帧 session、之后 chunk/error/done),done 后流结束"""
    headers = {
        "Cache-Control": "no-cache",  # 代理/浏览器不得缓存 SSE 响应
        "X-Accel-Buffering": "no",    # 禁用 nginx 缓冲,否则首帧和心跳会被攒着
    }
    return StreamingResponse(_stream(req, db), media_type="text/event-stream", headers=headers)


async def _stream(req: ChatRequest, db: Session):
    # db 由 Depends(get_db) 注入,每个请求一个独立会话,流发完自动关闭;store 只 flush,commit 在 runner
    try:
        svc = SessionService(db)
        if req.session_id:
            row = svc.get(req.session_id)
            if row is None:
                logger.warning("session_not_found",session_id=req.session_id)
                yield sse(ErrorEvent(code=CODE_NOT_FOUND,message=f"session不存在或已删除:{req.session_id}").model_dump())
                return
        else:
            row = svc.create()
        session = get_or_create(row.session_id) #拿运行时状态袋（锁/快照存在这里）

        yield sse({"type": "session", "session_id": row.session_id})
        # 大模型首 token 前可能静默数十秒,代理/客户端会掐断空闲连接;用 SSE 注释帧 : ping 保活(前端 parser 忽略)。
        events = run_turn(db, session, req.content, model=req.model).__aiter__()
        while True:
            try:
                ev = await asyncio.wait_for(events.__anext__(), timeout=15)
            except StopAsyncIteration:
                break
            except TimeoutError:
                yield ": ping\n\n"
                continue
            yield sse(ev.model_dump())
    except Exception as e:
        # 兜底:流已经开始,HTTP 状态码发不出去,DB 层/意外异常不转成裸断的流,
        # 统一补 error 帧(带 code);runner 已把 LLM 异常转 error 帧,能漏到这里的都是
        # 基础设施异常(连接拿不到/建会话失败等)。error 帧是终态,和 runner 约定一致不发 done
        logger.error(
            "sse_stream_failed",
            session_id=req.session_id,
            error=str(e),
            exc_info=(type(e), e, e.__traceback__),
        )
        yield sse(ErrorEvent(code=CODE_INTERNAL_ERROR, message="服务器内部错误").model_dump())

_register()  # 末尾
