from __future__ import annotations

import builtins

from sqlalchemy.orm import Session as DbSession

from common.pagination import PageQuery, parse_sort
from common.response import CODE_NOT_FOUND, AppError
from store.model import Message, SessionRow
from store.session_store import SessionStore

# 本模块允许排序的列:sort 是外部字符串,列名没法参数化,靠枚举收口(防注入/防乱序扫库)
_SESSION_SORT = {
    "created_at": SessionRow.created_at,
    "updated_at": SessionRow.updated_at,
}
_MESSAGE_SORT = {"seq": Message.seq}

class SessionService:
    def __init__(self,db:DbSession):
        self.store = SessionStore(db)

    def create(self) -> SessionRow:
        return self.store.create()

    def get(self,session_id: str) -> SessionRow | None:
        return self.store.get(session_id)

    def delete(self,session_id: str) -> None:
        try:
            self.store.delete(session_id)
        except ValueError as e:
            raise AppError(CODE_NOT_FOUND, str(e)) from None

    def list(self,q:PageQuery) -> tuple[builtins.list[SessionRow], int]:
        """会话列表:缺省 updated_at 降序(最近聊过的在前);updated_at 非唯一列,
        必须带 id 兜底,否则排序键相同的行翻页会重复/丢行"""
        q.order = parse_sort(
            q.sort, _SESSION_SORT, default=("updated_at", "desc"), tiebreaker=SessionRow.id
        )
        return self.store.list(q)

    def list_messages(self,session_id:str,q:PageQuery)->tuple[builtins.list[Message], int]:
        """会话历史(分页):缺省 seq 升序(时间正序);seq 会话内唯一,不需要 tiebreaker"""
        q.order = parse_sort(q.sort, _MESSAGE_SORT, default=("seq", "asc"))
        return self.store.list_messages(session_id, q)
