# router/chat.py — HTTP + SSE:收消息 → 调 service 层 → 事件转 SSE 推回
# 本层只做协议转换,不写业务:业务都在 service/chat.py
import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from common.event import ErrorEvent, Event
from common.response import CODE_INTERNAL_ERROR, CODE_NOT_FOUND
from router.schema import ChatRequest, ResumeRequest
from router.sse import sse
from service.chat import resume_turn, run_turn
from service.runtime import RuntimeSession, get_or_create
from service.session import SessionService
from store.db import get_db

router = APIRouter(tags=["chat"])
logger = structlog.get_logger(__name__)

_SSE_HEADERS = {
    "Cache-Control": "no-cache",  # 代理/浏览器不得缓存 SSE 响应
    "X-Accel-Buffering": "no",    # 禁用 nginx 缓冲,否则首帧和心跳会被攒着
}


def _register():
    router.add_api_route("/api/v1/chat", chat, methods=["POST"])
    router.add_api_route("/api/v1/chat/resume", resume, methods=["POST"])


async def _sse_stream(
    session_id: str | None,
    make_events: Callable[[RuntimeSession], AsyncIterator[Event]],
    db: Session,
    permission_mode: str | None = None,
) -> AsyncIterator[str]:
    """把 service 层的事件流转成 SSE 帧。run_turn / resume_turn 共用:
    首帧 session → 事件帧 → 15s : ping 心跳 → 断连时干净关闭子生成器。"""
    try:
        svc = SessionService(db)
        if session_id:
            row = svc.get(session_id)
            if row is None:
                logger.warning("session_not_found", session_id=session_id)
                yield sse(ErrorEvent(
                    code=CODE_NOT_FOUND,
                    message=f"session 不存在或已删除: {session_id}",
                ).model_dump())
                return
        else:
            row = svc.create()
        # 请求里带了权限模式就先落库(新会话也能在首轮生效),再开始跑回合。
        # 放在第一次 yield 之前:SSE 已经开始后就没法再返回 422/500 了,只能吞
        if permission_mode:
            svc.set_permission(row.session_id, permission_mode)
            db.commit()
        session = get_or_create(row.session_id)

        yield sse({"type": "session", "session_id": row.session_id})
        # 大模型首 token 前可能静默数十秒,代理/客户端会掐断空闲连接;用 SSE 注释帧 : ping 保活。
        # 不用 wait_for(anext, timeout=15):它会取消传入的 awaitable,而这里被取消的是
        # "跑在生成器里的一个 __anext__"——生成器收到 CancelledError 就直接结束,流静默断掉。
        # 把 __anext__ 包成 Task,用 asyncio.wait 等:超时只是"这次没等到",Task 继续在后台跑。
        # aclosing 必须显式关:async for 在 break/异常/断连时都不会自动关子生成器,
        # 那样 run_turn 的 finally(保半截正文 + 补 tool 占位)压根不会执行(plan-v2.md §2.5/2.7)。
        async with aclosing(make_events(session)) as gen:
            events = gen.__aiter__()
            nxt: asyncio.Future = asyncio.ensure_future(events.__anext__())
            try:
                while True:
                    done, _ = await asyncio.wait({nxt}, timeout=15)
                    if not done:  # 15 秒没有新事件:发心跳,Task 不取消、继续等
                        yield ": ping\n\n"
                        continue
                    try:
                        ev = nxt.result()
                    except StopAsyncIteration:
                        break
                    yield sse(ev.model_dump())
                    nxt = asyncio.ensure_future(events.__anext__())
            finally:
                # 客户端断连/上层异常:取消挂起的 __anext__ 并 await 它跑完,
                # 让生成器的 finally 执行完再退出 aclosing;否则 aclose() 会撞上
                # "asynchronous generator is already running" 且半截正文/占位丢失。
                if not nxt.done():
                    nxt.cancel()
                    try:
                        await nxt
                    except asyncio.CancelledError:
                        pass  # 取消是预期结果,吞掉;生成器的 finally 已借这次 await 跑完
                    except Exception:  # 关流阶段不让任何异常逃出去
                        logger.warning("stream_finalize_failed", exc_info=True)
    except Exception as e:
        # 流已经开始,HTTP 状态码发不出去,统一补 error 帧(带 code)。
        logger.error(
            "sse_stream_failed",
            session_id=session_id,
            error=str(e),
            exc_info=(type(e), e, e.__traceback__),
        )
        yield sse(ErrorEvent(code=CODE_INTERNAL_ERROR, message="服务器内部错误").model_dump())


async def chat(req: ChatRequest, db: Annotated[Session, Depends(get_db)]):
    """SSE 流:data: 后跟一行 JSON(首帧 session、之后 chunk/error/done),done 后流结束"""
    return StreamingResponse(
        _sse_stream(
            req.session_id,
            lambda session: run_turn(db, session, req.content, model=req.model),
            db,
            req.permission_mode,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


async def resume(req: ResumeRequest, db: Annotated[Session, Depends(get_db)]):
    """断点续跑:用户回答确认后,从 session.pending 续跑(同一条 SSE 流)"""
    return StreamingResponse(
        _sse_stream(
            req.session_id,
            lambda session: resume_turn(
                db, session,
                {
                    "tool_call_id": req.tool_call_id,
                    "kind": req.kind,
                    "approve": req.approve,
                    "status": req.status,
                    "answer": req.answer,
                },
                model=req.model,
            ),
            db,
        ),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


_register()  # 末尾
