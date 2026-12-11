from typing import Literal, TypeAlias

from pydantic import BaseModel


class ChunkEvent(BaseModel):
    type:Literal["chunk"] = "chunk"
    content: str = ""

class DoneEvent(BaseModel):
    type: Literal["done"] = "done"


class ErrorEvent(BaseModel):
    type: Literal["error"] = "error"
    code: int = 500  # 与统一返回 envelope 同一套错误码(取值见 common/response.py)
    message: str = ""


class ToolCallEvent(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    step: int = 0
    name: str = ""
    args: dict = {}
    result: str = ""


class ConfirmRequestEvent(BaseModel):
    # 命令确认请求:yield 出这个事件后本段立即结束,等调用方发 resume(见 plan §2.5)
    type: Literal["confirm_request"] = "confirm_request"
    step: int = 0
    tool_call_id: str = ""  # 关联键就是它,不再另造 confirm_id
    cmd: str = ""
    cwd: str = ""


class AskUserEvent(BaseModel):
    # 澄清提问请求:yield 出这个事件后本段立即结束,等调用方发 resume(见 plan §2.6)
    # 无超时字段:用户不回答就一直等。超时后由系统替用户做决定会降低可靠性,
    # 这是明确的可靠性原则裁决(见实现记录 8),不要再加回 timeout_seconds。
    type: Literal["ask_user"] = "ask_user"
    step: int = 0
    tool_call_id: str = ""  # 关联键,与 confirm 一致
    question: str = ""
    options: list[str] | None = None  # None = 无选项、自由输入


# runner 的返回类型:消费方(async for ev in run_turn(...))拿到的就是这个联合类型之一
Event: TypeAlias = (
    ChunkEvent
    | DoneEvent
    | ErrorEvent
    | ToolCallEvent
    | ConfirmRequestEvent
    | AskUserEvent
)
