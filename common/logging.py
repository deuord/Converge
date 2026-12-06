import logging
import sys
import time
import uuid

import structlog


def setup_logging(level: str = "INFO"):
    """初始化日志:一行一条 JSON 输出到 stdout,启动时调一次(main.lifespan)"""
    log_level = getattr(logging, level.upper(), logging.INFO)
    # 标准 logging 兜底:uvicorn/sqlalchemy 等第三方库的日志也统一级别输出
    logging.basicConfig(level=log_level, format="%(message)s", stream=sys.stdout, force=True)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,  # 自动带上 request_id 等上下文
            structlog.processors.add_log_level,  # 级别字段,INFO/WARNING/ERROR 自动分级
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,  # exc_info=(...) 渲染成 traceback 字符串
            structlog.processors.JSONRenderer(ensure_ascii=False),  # 中文原文,不转义
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(sys.stdout),
        cache_logger_on_first_use=True,
    )

class RequestLogMiddleware:
    """请求级访问日志(纯 ASGI 实现):响应消息只"路过"不重放,SSE 流式响应逐帧透传

    不用 BaseHTTPMiddleware 的原因:它会把响应体拆进内存管道、再包一层迭代器重放,
    对 SSE 这种逐帧下发的流既增加每帧调度开销,又让 duration 在首帧时就打完日志。
    这里直接包 send:start 处贴 X-Request-ID,最后一条 body(more_body=False)时记日志。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        request_id = headers.get("x-request-id") or uuid.uuid4().hex[:12]
        token = structlog.contextvars.bind_contextvars(request_id=request_id)
        logger = structlog.get_logger("common.request")
        start = time.perf_counter()
        status_code = None

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                resp_headers = list(message.get("headers", []))
                if not any(k.lower() == b"x-request-id" for k, _ in resp_headers):
                    resp_headers.append((b"X-Request-ID", request_id.encode()))
                message = {**message, "headers": resp_headers}

            await send(message)

            if (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
            ):
                logger.info(
                    "request",
                    method=scope["method"],
                    path=scope["path"],
                    status=status_code,
                    duration_ms=round((time.perf_counter() - start) * 1000, 1),
                )

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # 走到这的是没被异常处理器兜住的(如流中途断掉);记一条再抛给上层
            logger.error(
                "request_failed",
                method=scope["method"],
                path=scope["path"],
                duration_ms=round((time.perf_counter() - start) * 1000, 1),
                error=str(exc),
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            raise
        finally:
            structlog.contextvars.reset_contextvars(**token)