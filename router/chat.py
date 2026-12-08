# router/chat.py — HTTP + SSE:收消息 → 调 service 层 → 事件转 SSE 推回
# 本层只做协议转换,不写业务:业务都在 service/chat.py
import asyncio
from contextlib import aclosing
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
                # 文案与 service/session.py、store/session_store.py 的 404 完全一致(含空格),
                # 同一个错误在 SSE 帧和普通 JSON 响应里应该长得一样
                yield sse(ErrorEvent(
                    code=CODE_NOT_FOUND,
                    message=f"session 不存在或已删除: {req.session_id}",
                ).model_dump())
                return
        else:
            row = svc.create()
        session = get_or_create(row.session_id) #拿运行时状态袋（锁/快照存在这里）

        yield sse({"type": "session", "session_id": row.session_id})
        # 大模型首 token 前可能静默数十秒,代理/客户端会掐断空闲连接;用 SSE 注释帧 : ping 保活(前端 parser 忽略)。
        #
        # 为什么不用 asyncio.wait_for(anext, timeout=15):wait_for 超时会把传入的 awaitable
        # **取消掉**,而这里被取消的是"跑在 run_turn 生成器里的一个 __anext__"——生成器内部
        # 一旦收到 CancelledError 就直接结束,整条流静默断掉(实测:模型思考超过 15 秒,
        # 流就死了,用户只看到一句"回复已中断")。
        # 正确做法是把 __anext__ 包成 Task,用 asyncio.wait 等它:超时只是"这次没等到",
        # 不取消 Task,Task 继续在后台跑,下一轮再等它。等价于 to_thread + 超时轮询的语义。
        # aclosing 必须显式关:async for 在 break/异常/断连时都不会自动关子生成器,
        # 那样 run_turn 的 finally(保半截正文 + 补 tool 占位)压根不会执行,
        # 只剩 GC 兜底=不确定(plan-v2.md §2.5/2.7)。
        async with aclosing(run_turn(db, session, req.content, model=req.model)) as gen:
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
                # 客户端断连/上层异常:把还挂着的 __anext__ 取消掉,别让后台任务泄漏。
                # cancel() 之后必须 await 它跑完:aclosing 的 __aexit__ 会调 aclose(),
                # 若生成器此刻还卡在 __anext__ 上(正在运行),aclose() 会抛
                # "asynchronous generator is already running",而且 run_turn 的 finally
                # (保半截正文 + 补 tool 占位)根本来不及执行——历史会残留无配对的
                # tool_calls,下一轮重建上下文时上游直接 400。await 让取消传播到
                # 生成器内部、finally 执行完,再退出 aclosing(实测 cancel 不 await
                # → RuntimeError 且 finally 不跑;cancel + await → finally 正常跑)。
                if not nxt.done():
                    nxt.cancel()
                    try:
                        await nxt
                    except asyncio.CancelledError:
                        pass  # 取消是预期结果,吞掉;生成器的 finally 已借这次 await 跑完
                    except Exception:  # 关流阶段不让任何异常逃出去
                        logger.warning("stream_finalize_failed", exc_info=True)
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
