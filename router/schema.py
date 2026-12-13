# router/schema.py — HTTP 层的数据契约(请求体/响应体),只描述"接口长什么样"
# 从 chat.py / session.py 抽出:router 文件只留注册 + handler + SSE 编排
from __future__ import annotations

import builtins
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChatRequest(BaseModel):
    # 长度上限:裸 str 能让单个 POST 塞 10MB 进 message 表并整段喂 LLM(内存/费用放大)
    content: str = Field(min_length=1, max_length=100_000)
    # None = 服务端新建会话,session_id 随第一条 SSE 帧(session 事件)推回
    # session_id 是 store 生成的 24 位 hex,限长防超长串打到 DB 查询
    session_id: str | None = Field(default=None, max_length=64)
    model: str | None = Field(default=None, max_length=64)  # models.yaml 里的别名,None 用默认
    # 权限模式:前端下拉的四档(见 common/permission.py)。带了这个字段就落库到会话,
    # 之后所有回合都按它裁决;None = 不改(沿用会话已存的档位)
    permission_mode: str | None = Field(default=None, pattern="^(readonly|workspace|auto|full)$")


class PermissionUpdate(BaseModel):
    """PATCH /api/v1/sessions/{id}/permission:切档单个会话的权限模式"""

    mode: str = Field(pattern="^(readonly|workspace|auto|full)$")


class ResumeRequest(BaseModel):
    """断点续跑请求(confirm/ask_user 共用)。关联键是 tool_call_id,迟到/重发/串题靠它挡住。

    confirm:   approve=true 执行 / false 拒绝
    ask_user:  status=answered/declined/cancelled,answer 是用户给的答案
               (无 timeout 态:用户不回答就一直等,系统不替用户做决定)
    """
    session_id: str = Field(min_length=1, max_length=64)
    tool_call_id: str = Field(min_length=1, max_length=64)
    kind: str = Field(min_length=1, max_length=32)  # confirm | ask_user
    approve: bool = False  # confirm 用
    status: str | None = Field(default=None, max_length=32)  # ask_user 用
    answer: str | None = Field(default=None, max_length=100_000)  # ask_user answered 用
    model: str | None = Field(default=None, max_length=64)


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    session_id: str
    # 列表展示用:首轮用户消息截断生成;null = 还没聊过,前端兜底"新对话"
    title: str | None
    # pending:回合断点,前端靠它渲染"待确认"状态;None = 无断点
    pending: dict[str, Any] | None
    # 权限模式:readonly/workspace/auto/full(前端输入框左下角下拉的当前值)
    permission_mode: str
    created_at: datetime
    updated_at: datetime


class ContextUsageOut(BaseModel):
    """上下文占用:最近一次请求的输入 token / 模型窗口。window=None 时不显示百分比"""

    tokens: int
    window: int | None
    ratio: float | None


class SessionUsageOut(BaseModel):
    """GET /api/v1/sessions/{id}/usage:状态条(轮次/步数/token/缓存命中/上下文)的数据源"""

    session_id: str
    turns: int
    steps: int
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    total_tokens: int
    cache_hit_rate: float
    tokens_per_second: float | None
    avg_latency_ms: float | None
    context: ContextUsageOut


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    role: str
    content: str | None
    tool_calls: builtins.list[Any] | None
    tool_call_id: str | None
    created_at: datetime
