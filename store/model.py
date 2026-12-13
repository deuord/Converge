from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utcnow() -> datetime:
    """UTC 当前时间(带时区)。default/onupdate 需要可调用对象,统一用它
    不用 datetime.utcnow():返回 naive 时间,官方已不推荐(ruff DTZ003)"""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    """所有业务表统一七件套:created_at / updated_at / created_user_nickname / updated_user_nickname /created_user_id / updated_user_id / deleted_at
    公司规范,一张业务表都不能漏。
    对应 Go 里 GORM 的 gorm.Model + 审计字段 + gorm.DeletedAt
    deleted_at vs deleted(0/1):选 deleted_at,因为能审计"什么时候删的"
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        comment="创建时间，utc",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        comment="更新时间,UTC",
    )
    created_user_nickname: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="创建用户昵称"
    )
    updated_user_nickname: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="更新用户昵称"
    )
    created_user_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="创建用户ID"
    )
    updated_user_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="更新用户ID"
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="软删除时间,UTC;NULL=存活,非 NULL=已删除",
    )


class SessionRow(Base, TimestampMixin):
    """会话表:一个 SessionRow = 一串消息 + 可能的断点

    为什么 messages 不在这表里?见 messages 表注释 + plan §2.4:
      - 上生产的对话产品全是独立消息表,支持分页/编辑/搜索
      - pending 是回合级断点,一个会话同时只有一份,整存整取,留这里合理
    """

    __tablename__ = "session"
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)

    # session_id = 应用侧生成的 uuid4().hex[:12],业务唯一键,暴露给前端/日志/API
    # 不用做主键是因为:所有表 id 字段统一做技术主键,业务键独立为 UNIQUE
    session_id: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)

    # pending:回合断点(用户需要确认才能续跑的场景)。None = 无断点
    # nullable=True 允许空 JSONB
    pending: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # 会话标题:首轮用户消息截断生成(runner),列表展示用;None = 还没聊过,前端兜底"新对话"
    # 以后升级 LLM 生成标题只换赋值处,列不用动
    title: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="会话标题,首轮用户消息截断生成;NULL=尚未生成"
    )

    # 权限模式(见 common/permission.py):readonly / workspace / auto / full。
    # 会话级而不是全局配置:同一个用户的两次对话可以一个只读、一个完全权限。
    # 字符串存库不用 Enum 类型:加档位是纯应用层改动,不用迁移 PG 的类型
    permission_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="workspace",
        server_default="workspace",
        comment="权限模式:readonly/workspace/auto/full",
    )


class Message(Base, TimestampMixin):
    """消息表:一列一条 LLM 消息(user / assistant / tool)

    为什么独立表而不是 JSONB 整存:
      - 支持分页加载、单条编辑、跨会话搜索、消息级埋点统计
      - seq 列保证排序,比自增 id 更可靠(删除/补录时 id 不连续)
      - assistant 带 tool_calls 时,content 可能为空,tool_calls JSONB 存调用列表
      - role=tool 时,tool_call_id 指向对应的 tool_call.id,成对关联
    """

    __tablename__ = "message"

    # PostgreSQL 的 id 列推荐用 GENERATED ALWAYS AS IDENTITY
    # SQLAlchemy 2.0 语法: autoincrement 留空就行,PG 会自动生成
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)

    # session_id 外键,级联硬删:session 被定时任务硬删时 message 自动全删
    # session 软删(deleted_at IS NOT NULL)时 message 还在,但查询 session 时已过滤,前端自然看不到
    session_id: Mapped[str] = mapped_column(
        String(24),
        ForeignKey("session.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    # role 取值: system / user / assistant / tool
    role: Mapped[str] = mapped_column(String(16), nullable=False)

    # content:消息正文。assistant 有 tool_calls 时 content 可能为空字符串
    content: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 模型
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # seq:会话内序号,从 0 或 1 开始连续递增
    # LLM 拼 prompt 时 ORDER BY seq,比 ORDER BY id 可靠(删除/补录时 id 不连续)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)

    # tool_calls:assistant 的工具调用列表,v2 起有值
    # 结构:[{"id":"call_xxx","type":"function","function":{"name":"run_command","arguments":"..."}}]
    tool_calls: Mapped[list | None] = mapped_column(JSONB, nullable=True)

    # tool_call_id:role=tool 时指向对应的 tool_call.id,成对关联
    tool_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # 同一会话内 seq 必须唯一,防止并发写入时序号冲突
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_messages_session_seq"),
    )


class RecentFile(Base, TimestampMixin):
    """最近访问记录:read/write/edit 成功时记一条"""

    __tablename__ = "recent_file"

    # PostgreSQL 的 id 列推荐用 GENERATED ALWAYS AS IDENTITY
    # SQLAlchemy 2.0 语法: autoincrement 留空就行,PG 会自动生成
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)

    session_id: Mapped[str] = mapped_column(
        String(24),
        ForeignKey("session.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    # path 可能很长(用户项目深层目录),Text 比 String(255)稳
    path: Mapped[str] = mapped_column(Text, nullable=False)

    # op 取值只有 read/write/edit 三种,够用了;不做 enum,简单字符串
    op: Mapped[str] = mapped_column(String(16), nullable=False)

    # 倒序查最近访问时走这个索引,比全表扫描快得多
    # 注意:accessed_at 是业务时间(访问发生的时间),不是 created_at(记录创建时间)
    # 两者语义相同,这里保留 accessed_at 名字是因为工具签名 list_recent_files 用的就是这个概念
    accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        comment="访问发生时间,UTC",
    )

    __table_args__ = (
        Index("idx_recent_files_session_accessed", "session_id", "accessed_at"),
    )


class LlmCall(Base, TimestampMixin):
    """每次 LLM 调用的用量账本:token + 延迟,一行一次调用

    为什么独立表而不是给 message 加列:一次回合可能调多次 LLM(ReAct 多步),
    message 只有一条 assistant,token 却是 3 次调用之和——想按调用查成本就拆表。
    cost 不落库:价格随供应商变动,存下来就是历史快照,查询时用 models.yaml 现价算
    (见 common/pricing.py),这样调价不用回填数据。
    """

    __tablename__ = "llm_call"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)

    session_id: Mapped[str] = mapped_column(
        String(24),
        ForeignKey("session.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    # models.yaml 里的别名,不是上游全名:别名是"我们这一侧"的概念,换供应商不用改账本
    model: Mapped[str] = mapped_column(String(64), nullable=False)

    # 第几步 ReAct(从 1 开始),便于定位"哪一步最烧钱"
    step: Mapped[int] = mapped_column(Integer, nullable=False)

    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # prompt 里命中 prefix cache 的部分(⊂ prompt_tokens):命中单价远低于未命中,
    # 不记这一列就永远算不出真实成本,也看不出"改 prompt 前缀导致命中率掉"这类回归
    cached_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 端到端延迟(毫秒):从 create 前到流结束。NULL = 老数据/未采到
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("idx_llm_call_session", "session_id"),
        Index("idx_llm_call_created", "created_at"),
    )
