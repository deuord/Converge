# router/schema.py — HTTP 层的数据契约(请求体/响应体),只描述"接口长什么样"
# 从 chat.py / session.py 抽出:router 文件只留注册 + handler + SSE 编排
from __future__ import annotations

import builtins
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class ChatRequest(BaseModel):
    content: str
    # None = 服务端新建会话,session_id 随第一条 SSE 帧(session 事件)推回
    session_id: str | None = None
    model: str | None = None  # models.yaml 里的别名,None 用默认


class SessionRequest(BaseModel):
    """创建会话请求;model 已移到消息层(ChatRequest.model),这里暂无字段"""


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    session_id: str
    # 列表展示用:首轮用户消息截断生成;null = 还没聊过,前端兜底"新对话"
    title: str | None
    # pending:回合断点,前端靠它渲染"待确认"状态;None = 无断点
    pending: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seq: int
    role: str
    content: str | None
    tool_calls: builtins.list[Any] | None
    tool_call_id: str | None
    created_at: datetime
