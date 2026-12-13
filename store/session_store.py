from __future__ import annotations

import builtins
import uuid
from datetime import UTC, datetime
from typing import overload

from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from common.pagination import PageQuery, paginate

from .model import LlmCall, Message, SessionRow


class SessionStore:
    def __init__(self, db: DbSession):
        self.db = db

    def create(self) -> SessionRow:
        """新建会话,返回创建好的 ORM 对象(已 flush,拿到 id)"""
        row = SessionRow(
            session_id=uuid.uuid4().hex[:12],
        )
        self.db.add(row)
        self.db.flush()
        return row

    def get(self, session_id: str) -> SessionRow | None:
        """根据 session_id 获取会话,返回 ORM 对象(未 flush)"""
        return (
            self.db.execute(
                select(SessionRow).where(
                    SessionRow.deleted_at.is_(None), SessionRow.session_id == session_id
                )
            )
            .scalars()
            .first()
        )

    def delete(self, session_id: str):
        """根据 session_id 删除会话"""
        row = (
            self.db.execute(
                select(SessionRow).where(
                    SessionRow.session_id == session_id, SessionRow.deleted_at.is_(None)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            raise ValueError(f"session 不存在或已删除: {session_id}")
        row.deleted_at = datetime.now(UTC)
        self.db.flush()

    def list(self, q: PageQuery, *filters) -> tuple[builtins.list[SessionRow], int]:
        """通用分页查询:PageQuery 整个传,store 只管执行,业务逻辑(service 层)不在这

        filters: 额外 where 条件(软删过滤是本层 invariant,已内置,不用传)
        排序:q.order(service 层 parse_sort 产出的 order_by 列);直接构造 PageQuery
        不带 order 时用 updated_at 降序兜底(分页不排序结果不稳定)
        """
        stmt = select(SessionRow).where(SessionRow.deleted_at.is_(None), *filters)
        # 兜底排序也要带唯一列:updated_at 相同的行跨查询顺序不稳定,翻页会重复/丢行。
        # service 层 parse_sort 已带 tiebreaker,这里只防直接调 store 漏传的情况。
        stmt = stmt.order_by(
            *(q.order or [SessionRow.updated_at.desc(), SessionRow.id.desc()])
        )
        return paginate(self.db, stmt, q)

    def save_pending(self, session_id: str, pending: dict | None):
        """根据 session_id 保存会话的 pending 状态"""
        row = (
            self.db.execute(
                select(SessionRow).where(
                    SessionRow.session_id == session_id, SessionRow.deleted_at.is_(None)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            raise ValueError(f"session 不存在或已删除: {session_id}")
        row.pending = pending
        self.db.flush()

    def save_title(self, session_id: str, title: str):
        """保存会话标题(首轮用户消息截断,生成规则在 runner,见 plan §1.7)"""
        row = (
            self.db.execute(
                select(SessionRow).where(
                    SessionRow.session_id == session_id, SessionRow.deleted_at.is_(None)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            raise ValueError(f"session 不存在或已删除: {session_id}")
        row.title = title
        self.db.flush()

    def set_permission(self, session_id: str, mode: str):
        """保存会话的权限模式(readonly/workspace/auto/full,校验在 service 层)"""
        row = (
            self.db.execute(
                select(SessionRow).where(
                    SessionRow.session_id == session_id, SessionRow.deleted_at.is_(None)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            raise ValueError(f"session 不存在或已删除: {session_id}")
        row.permission_mode = mode
        self.db.flush()

    def record_llm_call(
        self,
        session_id: str,
        model_name: str,
        step: int,
        latency_ms: float | None,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        cached_tokens: int = 0,
    ) -> LlmCall:
        """记录一次 LLM 调用的用量账本(一行一次调用,已 flush) — 见 model.LlmCall

        model_name 是 models.yaml 里的模型别名,不是上游全名;
        step 是 ReAct 第几步,便于定位哪一步烧钱
        """
        row = LlmCall(
            session_id=session_id,
            model=model_name,
            step=step,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def usage(self, session_id: str) -> dict:
        """会话累计用量的原始计数(比率的推导在 service/usage.build_usage,这里只查数)

        turns 数 user 消息、steps 数 llm_call 行:一次提问可能对应多步 ReAct,
        "轮次"是人的视角,"步数"是模型的视角,两个都要有。
        """
        agg = self.db.execute(
            select(
                func.count(LlmCall.id),
                func.coalesce(func.sum(LlmCall.prompt_tokens), 0),
                func.coalesce(func.sum(LlmCall.cached_tokens), 0),
                func.coalesce(func.sum(LlmCall.completion_tokens), 0),
                func.coalesce(func.sum(LlmCall.total_tokens), 0),
                func.coalesce(func.sum(LlmCall.latency_ms), 0.0),
                func.count(LlmCall.latency_ms),
            ).where(LlmCall.session_id == session_id, LlmCall.deleted_at.is_(None))
        ).one()
        turns = self.db.execute(
            select(func.count(Message.id)).where(
                Message.session_id == session_id,
                Message.role == "user",
                Message.deleted_at.is_(None),
            )
        ).scalar_one()
        # 最近一次调用:上下文占用只能按它算(累计 prompt 把历史重发了很多遍)
        last = self.db.execute(
            select(LlmCall.model, LlmCall.prompt_tokens)
            .where(LlmCall.session_id == session_id, LlmCall.deleted_at.is_(None))
            .order_by(LlmCall.id.desc())
            .limit(1)
        ).first()
        return {
            "turns": turns,
            "steps": agg[0],
            "prompt_tokens": agg[1],
            "cached_tokens": agg[2],
            "completion_tokens": agg[3],
            "total_tokens": agg[4],
            "latency_ms_sum": float(agg[5]),
            "latency_count": agg[6],
            "last_model": last[0] if last else None,
            "last_prompt_tokens": last[1] if last else 0,
        }

    def append_message(
        self,
        model: str | None,
        session_id: str,
        role: str,
        content: str | None = None,
        tool_calls: builtins.list | None = None,
        tool_call_id: str | None = None,
    ) -> Message:
        """往指定会话追加一条消息,seq 自动递增

        seq 并发安全的做法:
        1. 先对 session 行加 FOR UPDATE 锁 —— 同一会话的并发写入在这里排队
           (注意:不能直接 SELECT MAX(seq) FOR UPDATE,PG 不允许对聚合函数加锁)
        2. 锁拿到后再查 MAX(seq),+1 写入
        message 表的 (session_id, seq) 唯一约束是第二道保险,即使锁失效也会报错而不是写重
        """
        # 第 1 步:锁 session 行,顺便校验会话存在且未删除;锁住时顺手 bump updated_at ——
        # 会话列表按 updated_at 排序的语义是"最后有消息的时间",每次追加消息都要刷新,
        # 否则聊过天的会话在列表里不会浮到最前(正常聊天只插 message 行,不碰 session 行)
        row = (
            self.db.execute(
                select(SessionRow)
                .where(
                    SessionRow.session_id == session_id, SessionRow.deleted_at.is_(None)
                )
                .with_for_update()
            )
            .scalars()
            .first()
        )
        if row is None:
            raise ValueError(f"session 不存在或已删除: {session_id}")
        row.updated_at = datetime.now(UTC)

        # 第 2 步:锁内取当前最大 seq
        max_seq = self.db.execute(
            select(func.max(Message.seq)).where(Message.session_id == session_id)
        ).scalar()

        row = Message(
            model=model,
            session_id=session_id,
            role=role,
            content=content,
            seq=(max_seq or 0) + 1,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
        )
        self.db.add(row)
        self.db.flush()
        return row

    @overload
    def list_messages(
        self, session_id: str, q: None = None, *filters
    ) -> builtins.list[Message]: ...

    @overload
    def list_messages(
        self, session_id: str, q: PageQuery, *filters
    ) -> tuple[builtins.list[Message], int]: ...

    def list_messages(
        self, session_id: str, q: PageQuery | None = None, *filters
    ) -> builtins.list[Message] | tuple[builtins.list[Message], int]:
        """查会话消息。q=None 全量返回 list[Message] —— runner 拼上下文用,一条都不能少;
        q 给了分页返回 (当前页 items, 总条数),历史拉取接口用

        filters 语义同 list_sessions;seq 升序是会话的固有顺序,q.order 缺省时按它来
        (service 层 list_messages 会在传 q 前填好 q.order)
        """
        stmt = select(Message).where(
            Message.session_id == session_id, Message.deleted_at.is_(None), *filters
        )
        stmt = stmt.order_by(*(q.order if q and q.order else [Message.seq]))
        if q is None:
            return self.db.execute(stmt).scalars().all()
        return paginate(self.db, stmt, q)
