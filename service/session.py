from __future__ import annotations

import builtins

from sqlalchemy.orm import Session as DbSession

from common.pagination import PageQuery, parse_sort
from common.response import CODE_NOT_FOUND, AppError
from config.setting import get_setting
from service.usage import build_usage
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

    def set_permission(self,session_id: str, mode: str) -> SessionRow | None:
        """切会话的权限模式(readonly/workspace/auto/full)

        合法性已在 schema 的 pattern 里挡住(非法值 422),这里只兜"会话不存在"。
        """
        try:
            self.store.set_permission(session_id, mode)
        except ValueError as e:
            raise AppError(CODE_NOT_FOUND, str(e)) from None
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

    def usage(self, session_id: str) -> dict:
        """会话累计用量(状态条数据源);会话不存在/已删 → 404

        上下文窗口从 models.yaml 按**最近一次调用用的模型**取:中途换模型时,
        占比该按实际在跑的那个窗口算,不是按当前下拉框
        """
        if self.store.get(session_id) is None:
            raise AppError(CODE_NOT_FOUND, f"session 不存在或已删除: {session_id}")
        raw = self.store.usage(session_id)
        window: int | None = None
        if raw["last_model"]:
            try:
                window = get_setting().get_model(raw["last_model"]).context_window
            except ValueError:  # 账本里的历史别名已从 models.yaml 移除,不知道就不显示
                window = None
        return build_usage(
            session_id,
            turns=raw["turns"],
            steps=raw["steps"],
            prompt_tokens=raw["prompt_tokens"],
            cached_tokens=raw["cached_tokens"],
            completion_tokens=raw["completion_tokens"],
            total_tokens=raw["total_tokens"],
            latency_ms_sum=raw["latency_ms_sum"],
            latency_count=raw["latency_count"],
            last_prompt_tokens=raw["last_prompt_tokens"],
            context_window=window,
        )

    def list_messages(self,session_id:str,q:PageQuery)->tuple[builtins.list[Message], int]:
        """会话历史(分页):缺省 seq 升序(时间正序);seq 会话内唯一,不需要 tiebreaker"""
        q.order = parse_sort(q.sort, _MESSAGE_SORT, default=("seq", "asc"))
        return self.store.list_messages(session_id, q)
