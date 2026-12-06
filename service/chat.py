import json
from collections.abc import AsyncIterator

import structlog
from sqlalchemy.orm import Session as DbSession

from common.event import ChunkEvent, DoneEvent, ErrorEvent, Event, ToolCallEvent
from common.response import CODE_LLM_ERROR
from config.setting import get_setting
from llm.chat_stream import chat_stream
from service.runtime import RuntimeSession
from store.session_store import SessionStore
from tool import calls
from tool.file import register as register_file_tools
from tool.registry import registry

logger = structlog.get_logger(__name__)

# 工具注册:模块导入时执行一次。registry 是模块级单例,definitions() 给模型看、
# execute() 按 name 分发,共用同一份注册表,不会出现"告诉模型有这工具但执行不到"。
register_file_tools(registry)


def _to_api_tool_calls(tool_calls: list[dict]) -> list[dict]:
    """扁平格式 → OpenAI 原生 tool_calls 格式。

    我们自己存 [{id,name,arguments(dict)}] 方便执行;喂回 API 必须是
    [{id,type,function:{name,arguments(json字符串)}}],否则 400。
    """
    return [
        {
            "id": c["id"],
            "type": "function",
            "function": {
                "name": c["name"],
                "arguments": json.dumps(c["arguments"], ensure_ascii=False),
            },
        }
        for c in tool_calls
    ]


def _session_title(text:str)->str:
    """列表标题 = 第一条用户消息的截断(业界默认做法,ChatGPT 同款);
    取首行去空白,30 字符封顶(列宽 64,中文不会截半——Python 按字符切)"""
    #TODO
    #后续可以优化成触发压缩的时候、更新标题
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:30]


async def run_turn(db:DbSession,session:RuntimeSession,user_text:str,model:str | None = None) -> AsyncIterator[Event]:
    """一次回合:追加用户消息 → ReAct 循环调 LLM/执行工具 → 落库回复;过程中 yield 事件

    db:      SQLAlchemy 会话(来自 get_db / SessionLocal);store 只 flush,commit 由本函数负责
    session: 进程内存的运行时会话(lock / messages 快照在这,见 service/runtime.py)
    model:   models.yaml 里的模型别名,None 用默认模型(会话级切换见 plan §2.2)
    """
    # MAX_STEPS 兜底:防止模型互相调工具无限循环,到顶强制收尾
    max_steps = get_setting().agent_max_steps
    async with session.lock: #同一会话协程级别异步串行:
        store = SessionStore(db)

        # 1. 用户消息先落库再调 LLM:LLM 挂了用户说过的话也不能丢(不回滚,见 plan §2.5)
        store.append_message(model,session.session_id, role="user", content=user_text)
        db.commit()

        # 2. 从库重建本回合上下文快照(库是唯一真相,快照回合结束作废)
        #    tool_calls 从扁平格式转回 API 格式;tool_call_id 原样带回去
        session.messages = []
        for m in store.list_messages(session.session_id):
            msg = {"role": m.role, "content": m.content or ""}
            if m.tool_calls:
                msg["tool_calls"] = _to_api_tool_calls(m.tool_calls)
            if m.tool_call_id:
                msg["tool_call_id"] = m.tool_call_id
            session.messages.append(msg)

        # 3. 首轮给会话起标题(LLM 调用前落库,首轮 LLM 挂了标题也在)
        if len(session.messages) == 1:
            store.save_title(session.session_id, _session_title(user_text))
            db.commit()

        # 4. ReAct 循环:模型不调工具就结束;调了就执行、回灌、再调下一轮
        content = ""
        completed = False
        try:
            for step in range(1, max_steps + 1):
                # 一轮 LLM:收正文 + 按 index 攒 tool_calls 分片
                buf: dict[int, dict[str, str]] = {}
                async for delta in chat_stream(
                    session.messages,
                    model=model,
                    tools=registry.definitions,  # 一份注册表两用:这里给模型看
                ):
                    if delta.content:
                        content += delta.content
                        yield ChunkEvent(content=delta.content)
                    if delta.tool_calls:
                        calls.buffer_tool_calls(buf, delta.tool_calls)

                # 流末才 json.loads,拿到完整的扁平 calls
                calls_list = calls.parse_tool_calls(buf)
                if not calls_list:
                    completed = True  # 模型给了纯文本回复,循环结束
                    break

                api_calls = _to_api_tool_calls(calls_list)

                # assistant(tool_calls) 落库 + 进上下文;库里存扁平、上下文放 API 格式
                store.append_message(
                    model, session.session_id, role="assistant", tool_calls=calls_list
                )
                session.messages.append({
                    "role": "assistant", "content": None, "tool_calls": api_calls
                })

                # 逐个执行工具 + 回灌 tool 消息(id 必须和 call 一一对应,否则 400)
                for c in calls_list:
                    result = registry.execute(
                        c["name"],
                        c["arguments"],
                        context={"db": db, "session_id": session.session_id},
                    )
                    session.messages.append({
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "content": str(result),
                    })
                    store.append_message(
                        model, session.session_id, role="tool",
                        content=str(result), tool_call_id=c["id"],
                    )
                    yield ToolCallEvent(
                        step=step,
                        name=c["name"],
                        args=c["arguments"],
                        result=str(result),
                    )
                db.commit()
        except Exception as e:
            # LLM/工具任意一步炸了统一转 error 事件;不回滚,半截留历史里由用户决定
            logger.error(
                "react_turn_failed",
                session_id=session.session_id,
                model=model,
                error=str(e),
                exc_info=(type(e), e, e.__traceback__),
            )
            yield ErrorEvent(code = CODE_LLM_ERROR,message=str(e))
        finally:
            # 正常结束/报错/被掐断三条路都要落已生成的正文:屏幕和历史一致(plan §2.5)
            if content:
                text = content if completed else content + "\n\n（回复已中断）"
                store.append_message(model, session.session_id, role="assistant", content=text)
            db.commit()

        if completed:  # 出错时上面已 yield 过 error,不再收尾 done
            yield DoneEvent()
