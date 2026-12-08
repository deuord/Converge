import json
from collections.abc import AsyncIterator

import structlog
from sqlalchemy.orm import Session as DbSession

from common.event import ChunkEvent, DoneEvent, ErrorEvent, Event, ToolCallEvent
from common.response import CODE_AGENT_INCOMPLETE, CODE_INTERNAL_ERROR, CODE_LLM_ERROR
from config.setting import get_setting
from llm.chat_stream import LLMError, chat_stream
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
    model:   models.yaml 里的模型别名,None 用默认模型(每次请求自带,见 ChatRequest.model)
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
        #    收尾三态:done(模型给了纯文本)/ max_steps(步数用尽仍未完成)/ error(异常);
        #    每条路都要给前端一个显式终态帧,不能让流默默断掉
        content = ""
        turn_status = "max_steps"  # 默认按"未完成"处理,下面走到哪是哪
        # 已落库 assistant(tool_calls) 但还没配对 tool 结果的 call id。
        # 断流(GeneratorExit)/异常时 finally 要给它们补占位,否则下次请求
        # 上下文里 assistant 带 tool_calls 却没有对应 tool 消息 → 上游直接 400。
        # 用 set + discard 而不是 list + remove:上游异常若让同一 id 出现两次,
        # remove 第二次会抛 ValueError 把整轮打成错误态,discard 则幂等无害。
        unpaired: set[str] = set()
        try:
            for step in range(1, max_steps + 1):
                # 一轮 LLM:收正文 + 按 index 攒 tool_calls 分片。
                # finish_reason 是流末标记:若是 length,说明本轮被 max_tokens 截断,
                # 不是正常完成——直接跳过工具阶段,由收尾把截断情况告知用户
                buf: dict[int, dict[str, str]] = {}
                truncated = False
                async for delta, finish_reason in chat_stream(
                    session.messages,
                    model=model,
                    tools=registry.definitions,  # 一份注册表两用:这里给模型看
                ):
                    if delta.content:
                        content += delta.content
                        yield ChunkEvent(content=delta.content)
                    if delta.tool_calls:
                        calls.buffer_tool_calls(buf, delta.tool_calls)
                    if finish_reason == "length":
                        truncated = True  # 输出被 max_tokens 截断,不算正常完成

                if truncated:
                    # 输出被 max_tokens 截断:本轮没有完整结论,不能再往下走。
                    # 必须**在 parse 之前** break——被截断时模型常常正输出到 tool_call
                    # 的 arguments JSON 中间('{"path": "abc'),此时 parse_tool_calls 会
                    # 抛 JSONDecodeError,被外层 except 吞成 502 裸文本,用户看不到"截断"
                    # 提示、半截正文也标成"已中断"。先判截断、再解析,顺序不能反。
                    # 另外此时 assistant(tool_calls) 还没落库(在 parse 之后),直接 break
                    # 不会留下残缺的 tool 调用历史。
                    turn_status = "truncated"
                    break

                # 流末才 json.loads,拿到完整的扁平 calls
                calls_list = calls.parse_tool_calls(buf)
                if not calls_list:
                    turn_status = "done"  # 模型给了纯文本回复,循环结束
                    break

                api_calls = _to_api_tool_calls(calls_list)

                # assistant(tool_calls) 落库 + 进上下文;库里存扁平、上下文放 API 格式。
                # 本步正文(模型调工具前说的话)必须一并落库,且落完立即清空 content,
                # 否则多步下第 1 步的文本会粘到第 2 步前、前端看到的和服务端历史不一致
                store.append_message(
                    model, session.session_id, role="assistant",
                    content=content or None, tool_calls=calls_list,
                )
                session.messages.append({
                    "role": "assistant", "content": content or None,
                    "tool_calls": api_calls,
                })
                content = ""
                # 立即提交:后面任何工具炸了,模型的调用意图也已经落库,
                # 不会跟着工具的失败一起被 rollback 掉
                db.commit()

                # 本步所有 call 先记为"待配对";每执行完一个就移除,
                # 断流/异常时剩下的由 finally 补占位(plan-v2.md §2.5/2.7)
                unpaired = {c["id"] for c in calls_list}

                # 逐个执行工具 + 回灌 tool 消息(id 必须和 call 一一对应,否则 400)
                # 工具执行失败是**业务结果**,不是异常流程:就地包装成错误文本回灌,
                # 让模型自己看到、决定改参数重试;单个工具失败不影响其他工具执行
                for c in calls_list:
                    try:
                        result = await registry.execute(
                            c["name"],
                            c["arguments"],
                            context={"db": db, "session_id": session.session_id},
                        )
                        tool_content = str(result)
                    except Exception as tool_err:  # noqa: BLE001 — 工具可能抛任意异常,一律当业务失败回灌
                        logger.warning(
                            "tool_exec_failed",
                            session_id=session.session_id,
                            tool=c["name"],
                            args=c["arguments"],
                            error=str(tool_err),
                        )
                        # 工具内部可能已经执行过 SQL(如 _record 的 flush),失败会让
                        # PG 事务进入 aborted 状态,后续任何 SQL 都报 InFailedSqlTransaction。
                        # 必须先 rollback 让 Session 恢复可用,这条工具的副作用(最近文件记录)
                        # 丢弃是可接受的——它本来就没成功
                        db.rollback()
                        tool_content = f"工具执行失败: {tool_err!s}"
                    # 不管成功还是失败,**必须**给每个 tool_call_id 塞一条 tool 消息
                    # 否则模型下一轮会看到自己调了工具但结果凭空消失
                    session.messages.append({
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "content": tool_content,
                    })
                    store.append_message(
                        model, session.session_id, role="tool",
                        content=tool_content, tool_call_id=c["id"],
                    )
                    # 每条 tool 消息单独提交:一条工具失败不会连累已成功的那些
                    db.commit()
                    unpaired.discard(c["id"])  # 已配对,不再需要占位(discard 幂等,重复 id 不炸)
                    yield ToolCallEvent(
                        step=step,
                        name=c["name"],
                        args=c["arguments"],
                        result=tool_content,
                    )
        except Exception as e:
            turn_status = "error"  # except 里 yield 过 error 帧,末尾不再收尾
            # 异常发生时事务可能已 abort,先 rollback 让 Session 恢复可用,
            # 否则后续任何 SQL 都会报 InFailedSqlTransaction
            db.rollback()
            # 原始异常文本可能带 api_key/请求体片段,只进日志、绝不回灌 SSE。
            # 上游 LLM 故障给 502 + 安全话术,其余内部错误给 500 + 兜底话术。
            logger.error(
                "react_turn_failed",
                session_id=session.session_id,
                model=model,
                error=str(e),
                exc_info=(type(e), e, e.__traceback__),
            )
            if isinstance(e, LLMError):
                yield ErrorEvent(code=CODE_LLM_ERROR, message="大模型调用失败,请稍后重试")
            else:
                yield ErrorEvent(code=CODE_INTERNAL_ERROR, message="服务器内部错误")
        finally:
            # GeneratorExit(前端断流/aclose)不走 except Exception,所以未配对 call
            # 的占位补在这里:否则历史里 assistant(tool_calls) 没有配对 tool 消息,
            # 下次请求重建上下文时上游直接 400(plan-v2.md §2.5/2.7 一致性兜底)。
            # 注意:GeneratorExit 是正常关闭信号,不要捕获它。
            for cid in unpaired:
                try:
                    store.append_message(
                        model, session.session_id, role="tool",
                        content="（中断，未执行）", tool_call_id=cid,
                    )
                    db.commit()
                except Exception as placeholder_err:  # noqa: BLE001
                    logger.error("tool_placeholder_failed", tool_call_id=cid, error=str(placeholder_err))
                    try:
                        db.rollback()
                    except Exception as rb_err:  # noqa: BLE001
                        logger.error("placeholder_rollback_failed", error=str(rb_err))

            # 正常结束/截断/报错/步数耗尽四条路都要落已生成的正文(plan §2.5)。
            # 这一步同样可能失败(事务已 abort / 连接断),必须自己兜底,
            # 否则异常会从 finally 裸奔出去 — except 已结束,没有任何地方能接
            if content:
                if turn_status == "done":
                    text = content
                elif turn_status == "truncated":
                    text = content + "\n\n（回复因长度上限被截断）"
                else:
                    text = content + "\n\n（回复已中断）"
                try:
                    store.append_message(
                        model, session.session_id, role="assistant", content=text
                    )
                    db.commit()
                except Exception as final_err:
                    logger.error(
                        "final_persist_failed",
                        session_id=session.session_id,
                        error=str(final_err),
                        exc_info=(type(final_err), final_err, final_err.__traceback__),
                    )
                    # rollback 恢复 Session 可用;这里再炸(如连接已断)就没救了,
                    # 记一行日志后吞掉——finally 里不能有异常逃出去
                    try:
                        db.rollback()
                    except Exception as rb_err:  # noqa: BLE001
                        logger.error("final_rollback_failed", error=str(rb_err))

        # 每条路都有显式终态帧,前端状态机不会停在"生成中":
        #   done → 正常完成;truncated → 输出被 max_tokens 截断;
        #   max_steps → 步数用尽未完成;error → except 已发过,这里不补
        if turn_status == "done":
            yield DoneEvent()
        elif turn_status == "truncated":
            yield ErrorEvent(
                code=CODE_AGENT_INCOMPLETE,
                message="回复被 max_tokens 截断,内容可能不完整,请换个说法或加大模型的 max_tokens 再试",
            )
        elif turn_status == "max_steps":
            yield ErrorEvent(
                code=CODE_AGENT_INCOMPLETE,
                message=f"已达到最大对话步数({max_steps}步),任务未完成,请换个说法再试",
            )