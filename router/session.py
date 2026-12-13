# router/session.py — 会话 CRUD 的路由注册 + handler(协议转换)
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from common.pagination import PageQuery, page_data, page_query
from common.response import CODE_NOT_FOUND, AppError, ok
from router.schema import MessageOut, PermissionUpdate, SessionOut, SessionUsageOut
from service.session import SessionService
from store.db import get_db

router = APIRouter(tags=["session"])


def _register():
    router.add_api_route("/api/v1/sessions", create, methods=["POST"])
    router.add_api_route("/api/v1/sessions", list, methods=["GET"])
    router.add_api_route("/api/v1/sessions/{session_id}/messages", list_messages, methods=["GET"])
    router.add_api_route("/api/v1/sessions/{session_id}/usage", usage, methods=["GET"])
    router.add_api_route(
        "/api/v1/sessions/{session_id}/permission", set_permission, methods=["PATCH"]
    )
    router.add_api_route("/api/v1/sessions/{session_id}", delete, methods=["DELETE"])


def create(
    db: Annotated[Session, Depends(get_db)]
) -> dict:
    """新建会话,返回带 session_id 的会话对象;之后对话请求带这个 id"""
    row = SessionService(db).create()
    db.commit()  # store 只 flush,事务边界在调用方
    return ok(SessionOut.model_validate(row).model_dump(mode="json"))


def list(
    q: Annotated[PageQuery, Depends(page_query)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """会话列表(分页);缺省 updated_at 降序,最近聊过的在前"""
    items, total = SessionService(db).list(q)
    return ok(page_data([SessionOut.model_validate(r).model_dump(mode="json") for r in items], total, q))


def list_messages(
    session_id: str,
    q: Annotated[PageQuery, Depends(page_query)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """会话历史(分页);缺省 seq 升序(时间正序)"""
    svc = SessionService(db)
    if svc.get(session_id) is None:
        raise AppError(CODE_NOT_FOUND, f"session 不存在或已删除: {session_id}")
    items, total = svc.list_messages(session_id, q)
    return ok(page_data([MessageOut.model_validate(r).model_dump(mode="json") for r in items], total, q))


def usage(
    session_id: str, db: Annotated[Session, Depends(get_db)]
) -> dict:
    """会话累计用量:前端输入框下方状态条(轮次/步数/token/缓存命中率/上下文占比)"""
    data = SessionService(db).usage(session_id)
    return ok(SessionUsageOut.model_validate(data).model_dump(mode="json"))


def set_permission(
    session_id: str, req: PermissionUpdate, db: Annotated[Session, Depends(get_db)]
) -> dict:
    """切会话的权限模式;返回更新后的会话(前端据此刷新下拉和状态)"""
    row = SessionService(db).set_permission(session_id, req.mode)
    db.commit()
    return ok(SessionOut.model_validate(row).model_dump(mode="json"))


def delete(
    session_id: str, db: Annotated[Session, Depends(get_db)]
) -> dict:
    """软删会话;不存在/重复删由 service 抛 404,全局异常处理器统一转 envelope"""
    SessionService(db).delete(session_id)
    db.commit()  # store 只 flush,事务边界在调用方
    return ok()


_register()  # 文件末尾触发注册
