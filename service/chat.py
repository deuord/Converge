import json
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

import structlog
from sqlalchemy.orm import Session as DbSession

from common.event import (
    AskUserEvent,
    ChunkEvent,
    ConfirmRequestEvent,
    DoneEvent,
    ErrorEvent,
    Event,
    ToolCallEvent,
)
from common.obs import add_metric, log_event, now_monotonic
from common.permission import CONFIRM, DENY, PermissionMode, decide
from common.response import (
    CODE_AGENT_INCOMPLETE,
    CODE_BAD_REQUEST,
    CODE_INTERNAL_ERROR,
    CODE_LLM_ERROR,
)
from common.workspace import is_inside, resolve_command_cwd, workspace_dir
from config.setting import get_setting
from llm.chat_stream import LLMError, chat_stream
from service.runtime import RuntimeSession
from store.session_store import SessionStore
from tool import calls
from tool.ask_user import register as register_ask_user_tools
from tool.command import register as register_command_tools
from tool.file import register as register_file_tools
from tool.registry import registry

logger = structlog.get_logger(__name__)

# 工具注册:模块导入时执行一次。registry 是模块级单例,definitions() 给模型看、
# execute() 按 name 分发,共用同一份注册表,不会出现"告诉模型有这工具但执行不到"。
register_file_tools(registry)
register_command_tools(registry)  # v2.1:run_command 也进注册表(确认在 runner 层做)
register_ask_user_tools(registry)  # v2.2:ask_user 进注册表(拦截在 runner 层做)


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


def _call_signature(call: dict) -> str:
    """一次工具调用的指纹:工具名 + 规范化后的参数。

    用来判断「这一步和刚才几步是不是在做同一件事」——参数里键序不同但内容相同
    也算同一件事,所以 sort_keys;时间戳之类不能 json 化的值退化成 str。
    """
    args = json.dumps(call.get("arguments"), sort_keys=True, ensure_ascii=False, default=str)
    return f"{call.get('name')}|{args}"


def _session_title(text: str) -> str:
    """列表标题 = 第一条用户消息的截断(业界默认做法,ChatGPT 同款);
    取首行去空白,30 字符封顶(列宽 64,中文不会截半——Python 按字符切)"""
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line[:30]


def _session_mode(store: SessionStore, session_id: str) -> PermissionMode:
    """读会话的权限模式(库是唯一真相,进程内存不缓存:用户可以随时切档)"""
    row = store.get(session_id)
    return PermissionMode.parse(row.permission_mode if row is not None else None)


def _cwd_inside(args: dict, session_id: str) -> bool:
    """run_command 的 cwd 是否落在本会话工作区;auto 模式靠它决定能否自动放行"""
    try:
        return is_inside(resolve_command_cwd(args.get("cwd"), session_id), session_id)
    except (OSError, ValueError):
        return False


def _permission_hint(mode: PermissionMode, session_id: str) -> str:
    """把"当前模式 + 工作区路径"补进系统提示:模型得知道边界在哪,才不会先写再被拒"""
    ws = workspace_dir(session_id)
    rules = {
        PermissionMode.READONLY: (
            "当前权限是「只读」:只能读文件和执行只读命令,写文件会被直接拒绝,不要尝试写。"
        ),
        PermissionMode.WORKSPACE: (
            "当前权限是「工作区可写」:可以读写工作区内的文件;非只读命令会先请求用户确认。"
        ),
        PermissionMode.AUTO: (
            "当前权限是「自主审查」:工作区内的常规命令会自动执行,"
            "越界或高危命令仍会请求用户确认。"
        ),
        PermissionMode.FULL: (
            "当前权限是「完全权限」:命令不再请求确认,也能访问工作区外的路径(敏感文件除外),"
            "所以每一步都要自己把风险想清楚。"
        ),
    }
    return f"{rules[mode]}\n当前会话工作区:{ws}(相对路径都相对它解析)"


def _load_pending(store: SessionStore, session: RuntimeSession) -> dict | None:
    """从库读断点——库是唯一真相:进程重启/断线重连后内存快照已丢,
    只有 session.pending(JSONB)还在。顺手同步内存镜像供 GET 会话列表展示。"""
    row = store.get(session.session_id)
    pending = row.pending if row is not None else None
    session.pending = pending
    return pending


def _save_pending(
    store: SessionStore,
    db: DbSession,
    session: RuntimeSession,
    pending: dict | None,
) -> None:
    """写断点:内存镜像 + 库,立即 commit(断点必须比本段流结束更持久)"""
    session.pending = pending
    store.save_pending(session.session_id, pending)
    db.commit()


def _rebuild_messages(store: SessionStore, session: RuntimeSession) -> None:
    """从库重建上下文快照(库是唯一真相,快照回合结束作废)。
    tool_calls 扁平格式转回 API 格式;tool_call_id 原样带回去。"""
    session.messages = []
    for m in store.list_messages(session.session_id):
        msg = {"role": m.role, "content": m.content or ""}
        if m.tool_calls:
            msg["tool_calls"] = _to_api_tool_calls(m.tool_calls)
        if m.tool_call_id:
            msg["tool_call_id"] = m.tool_call_id
        session.messages.append(msg)


async def _react(
    db: DbSession,
    session: RuntimeSession,
    model: str | None,
    step_start: int = 1,
    pending_calls: list[dict] | None = None,
    call_start: int = 0,
) -> AsyncIterator[Event]:
    """ReAct 循环:调 LLM → 执行工具 → 回灌 → 再决策,直到结束或遇断点。

    pending_calls/call_start 非空 = 从断点续跑:本步跳过 LLM 决策,直接从
    call_start 继续执行剩下的 calls(plan-v2.md §2.7)。断点精确到第几个 call,
    call_index 之前的工具结果已在库里,恢复时绝不会重跑。
    """
    store = SessionStore(db)
    # 每回合现读一次权限模式:用户可能刚在界面上切了档,不能缓存
    mode = _session_mode(store, session.session_id)
    system_suffix = _permission_hint(mode, session.session_id)
    max_steps = get_setting().agent_max_steps  # None = 不设上限(默认)
    repeat_limit = get_setting().agent_repeat_limit
    max_failed_steps = get_setting().agent_max_failed_steps
    context_budget = get_setting().agent_context_budget
    recent_sigs: list[str] = []  # 本回合已执行工具的指纹,用来识别空转
    last_prompt_tokens = 0  # 最近一次 LLM 调用的 prompt 大小,用来看上下文预算
    failed_streak = 0  # 连续几步工具全失败
    step_ok = 0  # 本步成功次数,每步开头归零
    step_fail = 0  # 本步失败次数(含被拒/抛异常)
    started = now_monotonic()  # v2.4 观测:回合耗时
    tool_calls_ok = 0
    tool_calls_fail = 0
    steps_used = 0
    content = ""
    turn_status = "unfinished"  # 默认按"未完成"处理,下面走到哪是哪
    # 已落库 assistant(tool_calls) 但还没配对 tool 结果的 call id。
    # 断流/异常时 finally 要给它们补占位,否则下次请求上下文里
    # assistant 带 tool_calls 却没有对应 tool 消息 → 上游直接 400。
    # set + discard:重复 id 幂等无害(remove 会抛 ValueError 把整轮打成错误态)。
    unpaired: set[str] = set()
    if pending_calls is not None:
        unpaired = {c["id"] for c in pending_calls[call_start:]}

    calls_list = pending_calls
    i = call_start
    # 本轮 LLM 的用量回调收在这里。定义在循环外:lambda 捕获循环内变量会晚绑定
    # (ruff B023),下一轮把上一轮的账记成本轮。
    usage_rows: list[tuple] = []
    # 上下文窗口提前取一次:循环里要用它算预算,收尾时还要用它写提示语
    context_window = get_setting().get_model(model).context_window
    step = step_start - 1
    try:
        while True:
            step += 1
            # 只有在显式配置了 agent_max_steps 时才有这条退出路径(默认 None)
            if max_steps is not None and step > max_steps:
                turn_status = "max_steps"
                break
            if calls_list is None:
                # 上下文预算:没有压缩时窗口就是真上限。宁可在这里停下并说清楚,
                # 也不要拿一个超长 prompt 去撞上游 400(那种错误对用户毫无信息量)。
                if context_window and last_prompt_tokens / context_window >= context_budget:
                    turn_status = "context_full"
                    log_event(
                        "turn_context_budget_exhausted",
                        session_id=session.session_id,
                        prompt_tokens=last_prompt_tokens,
                        context_window=context_window,
                    )
                    break
                step_ok = 0
                step_fail = 0
                # 一轮 LLM:收正文 + 按 index 攒 tool_calls 分片。
                # finish_reason 是流末标记:若是 length,说明本轮被 max_tokens 截断,
                # 不是正常完成——直接跳过工具阶段,由收尾把截断情况告知用户
                buf: dict[int, dict[str, str]] = {}
                truncated = False
                usage_rows.clear()  # 上一轮的账已落库,这里重新收;一轮可能多次调用,列表按轮清
                async for delta, finish_reason in chat_stream(
                    session.messages,
                    model=model,
                    tools=registry.definitions,  # 一份注册表两用:这里给模型看
                    on_usage=lambda m, u, l: usage_rows.append((m, u, l)),
                    system_suffix=system_suffix,
                ):
                    if delta.content:
                        content += delta.content
                        yield ChunkEvent(content=delta.content)
                    if delta.tool_calls:
                        calls.buffer_tool_calls(buf, delta.tool_calls)
                    if finish_reason == "length":
                        truncated = True  # 输出被 max_tokens 截断,不算正常完成
                # 记账是旁路:失败只警告,不能把已经生成完的回答打成 500/502。
                # 这里 rollback 是安全的——本轮用户消息/工具消息都已逐条提交过。
                try:
                    for m_name, u, lat in usage_rows:
                        store.record_llm_call(
                            session.session_id,
                            m_name,
                            step=step,
                            latency_ms=lat,
                            prompt_tokens=u.prompt,
                            cached_tokens=u.cached,
                            completion_tokens=u.completion,
                            total_tokens=u.total,
                        )
                    db.commit()
                except Exception as usage_err:  # noqa: BLE001
                    db.rollback()
                    logger.warning("llm_usage_persist_failed", error=str(usage_err))
                if truncated:
                    # 必须**在 parse 之前** break——被截断时模型常常正输出到 tool_call
                    # 的 arguments JSON 中间,parse_tool_calls 会抛错被外层吞成 502 裸文本。
                    # 此时 assistant(tool_calls) 还没落库,直接 break 不留残缺历史。
                    turn_status = "truncated"
                    break

                # 最近一次 prompt 多大:上下文预算的输入。收 usage 时才准,
                # 所以放在流结束后而不是调用前。
                if usage_rows:
                    last_prompt_tokens = usage_rows[-1][1].prompt

                # 流末才 json.loads,拿到完整的扁平 calls
                calls_list = calls.parse_tool_calls(buf)
                if not calls_list:
                    turn_status = "done"  # 模型给了纯文本回复,循环结束
                    break

                api_calls = _to_api_tool_calls(calls_list)

                # assistant(tool_calls) 落库 + 进上下文;库里存扁平、上下文放 API 格式。
                # 本步正文(模型调工具前说的话)必须一并落库,落完立即清空 content,
                # 否则多步下第 1 步的文本会粘到第 2 步,历史和前端不一致。
                store.append_message(
                    model,
                    session.session_id,
                    role="assistant",
                    content=content or None,
                    tool_calls=calls_list,
                )
                session.messages.append(
                    {
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": api_calls,
                    }
                )
                content = ""
                # 立即提交:后面任何工具炸了,模型的调用意图也已经落库
                db.commit()
                unpaired = {c["id"] for c in calls_list}
                i = 0  # 新的一步,从第 0 个 call 开始

            # 逐个执行本步的 tool_calls。用 while 而非 for:
            # 断点续跑要从 call_start 继续,且执行中可能再次遇断点而提前 return。
            steps_used = step
            while i < len(calls_list):
                c = calls_list[i]

                # ---- 按会话权限模式裁决这一步工具调用:ALLOW 直接执行 / CONFIRM 断点 /
                # DENY 直接拒(见 common/permission.py)。只读命令白名单在四个模式里都免确认。
                # 确认不挂起连接:断点落 session.pending(JSONB),用户回答后由新请求
                # POST /api/chat/resume 续跑。
                decision = decide(
                    mode,
                    c["name"],
                    c["arguments"],
                    cwd_inside=_cwd_inside(c["arguments"], session.session_id),
                )
                if decision.action == CONFIRM:
                    pending = {
                        "kind": "confirm",
                        "step": step,
                        "call_index": i,
                        "calls": calls_list,  # 存整批 calls,恢复时直接从 call_index+1 续,不反解析历史
                        "tool_call_id": c[
                            "id"
                        ],  # 关联键,兼作回执校验(迟到/重发/串题都靠它挡)
                        "name": c["name"],
                        "args": c["arguments"],
                        "created_at": time.time(),
                        "expires_at": None,  # confirm 永不超时(安全确认不能自动放行)
                        "model": model,
                    }
                    _save_pending(store, db, session, pending)
                    log_event(
                        "confirm",
                        session_id=session.session_id,
                        action="requested",
                        cmd=pending["args"].get("cmd"),
                    )
                    # 断点接管了当前及后续 call:不当成"中断丢结果"补占位,
                    # resume 会按顺序补 tool 消息;这里清空避免 finally 抢先写占位。
                    unpaired = set()
                    yield ConfirmRequestEvent(
                        step=step,
                        tool_call_id=c["id"],
                        cmd=str(c["arguments"].get("cmd", "")),
                        cwd=str(c["arguments"].get("cwd", ".")),
                    )
                    return  # 结束本段,不执行、不挂起连接

                # ---- v2.2 断点拦截:ask_user → 存断点 + AskUserEvent + 结束本段 ----
                # 与 confirm 同构,只是断点 kind 不同。不走 registry.execute。
                # 无超时:expires_at 恒 None,用户不回答就一直等——超时后系统
                # 自动替用户选默认值会降低可靠性(见实现记录 8)。
                if c["name"] == "ask_user":
                    pending = {
                        "kind": "ask_user",
                        "step": step,
                        "call_index": i,
                        "calls": calls_list,
                        "tool_call_id": c["id"],
                        "name": c["name"],
                        "args": c["arguments"],
                        "created_at": time.time(),
                        "expires_at": None,  # 永不超时:用户不回答就一直等
                        "model": model,
                    }
                    _save_pending(store, db, session, pending)
                    log_event(
                        "ask_user",
                        session_id=session.session_id,
                        action="requested",
                        question=pending["args"].get("question"),
                    )
                    unpaired = set()  # 断点接管,resume 会补 tool 消息
                    yield AskUserEvent(
                        step=step,
                        tool_call_id=c["id"],
                        question=str(c["arguments"].get("question", "")),
                        options=c["arguments"].get("options"),
                    )
                    return  # 结束本段,等用户回答

                if decision.action == DENY:
                    # 拒绝也是**业务结果**:照常回灌给模型(它据此换个做法),不弹确认、不重试。
                    # 只读模式下模型想写文件就走这条路,而不是把整轮打成 500。
                    tool_calls_fail += 1
                    step_fail += 1
                    log_event("tool_denied", tool=c["name"], reason=decision.reason)
                    tool_content = f"工具调用被拒绝:{decision.reason}"
                else:
                    # 普通工具直接执行;同步 handler 走线程池不卡事件循环。
                    # 工具失败是**业务结果**,就地包装成错误文本回灌,让模型自纠。
                    try:
                        result = await registry.execute(
                            c["name"],
                            c["arguments"],
                            context={
                                "db": db,
                                "session_id": session.session_id,
                                # 权限进 context:文件工具据此决定放不放行工作区外路径
                                "permission": mode.value,
                            },
                        )
                        tool_content = str(result)
                        tool_calls_ok += 1
                        step_ok += 1
                        log_event("tool_call", tool=c["name"], ok=True)
                    except Exception as tool_err:  # noqa: BLE001 — 工具可能抛任意异常,一律当业务失败回灌
                        tool_calls_fail += 1
                        step_fail += 1
                        log_event("tool_call", tool=c["name"], ok=False)
                        logger.warning(
                            "tool_exec_failed",
                            session_id=session.session_id,
                            tool=c["name"],
                            args=c["arguments"],
                            error=str(tool_err),
                        )
                        # 工具内部可能已 flush SQL,失败让事务进入 aborted 状态,
                        # 必须 rollback 恢复 Session 可用(最近文件记录丢失可接受)
                        db.rollback()
                        tool_content = f"工具执行失败: {tool_err!s}"

                # 不管成功失败,**必须**给每个 tool_call_id 塞一条 tool 消息
                session.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": c["id"],
                        "content": tool_content,
                    }
                )
                store.append_message(
                    model,
                    session.session_id,
                    role="tool",
                    content=tool_content,
                    tool_call_id=c["id"],
                )
                db.commit()  # 每条 tool 消息单独提交,一条失败不连累已成功的
                unpaired.discard(c["id"])
                yield ToolCallEvent(
                    step=step,
                    name=c["name"],
                    args=c["arguments"],
                    result=tool_content,
                )
                i += 1

                # ---- 死循环防护:同名同参连着跑够 repeat_limit 次 = 在空转 ----
                # 这不是「步数太多」,是「每一步都一模一样」:模型拿同样的结果反复决策,
                # 再跑 20 步也只会得到同样的失败。读文件试错不会命中(参数不同),
                # 只有反复读同一段/反复跑同一条命令才会。
                recent_sigs.append(_call_signature(c))
                tail = recent_sigs[-repeat_limit:]
                if len(tail) >= repeat_limit and len(set(tail)) == 1:
                    log_event(
                        "tool_loop_detected",
                        session_id=session.session_id,
                        tool=c["name"],
                        repeat=repeat_limit,
                    )
                    turn_status = "loop_detected"
                    break

            if turn_status == "loop_detected":
                break  # 跳出 step 循环;本批剩余 call 由 finally 补占位,不重跑

            # ---- 进展判据之二:连续几步「工具全失败」= 模型在原地撞墙 ----
            # 和步数无关:失败一步不稀奇(路径写错、只读模式被拒),连着三步一次都没成,
            # 说明它拿不到新信息、只是换个姿势重试,该由人接手而不是继续烧 token。
            if step_fail and not step_ok:
                failed_streak += 1
                log_event(
                    "turn_failed_streak",
                    session_id=session.session_id,
                    step=step,
                    streak=failed_streak,
                )
                if failed_streak >= max_failed_steps:
                    turn_status = "tool_failures"
                    break
            else:
                failed_streak = 0

            # 本步跑完 → 下一轮重新决策
            calls_list = None
            i = 0
            unpaired = set()
    except Exception as e:
        turn_status = "error"  # except 里 yield 过 error 帧,末尾不再收尾
        db.rollback()  # 事务可能已 abort,先恢复 Session 可用
        # 原始异常文本可能带 api_key/请求体片段,只进日志、绝不回灌 SSE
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
        # v2.4 观测:回合埋点放 finally,确保 done/截断/步数耗尽/断点/断连
        # 所有路径都记到(断点路径是 return,不会走末尾的终态帧)。
        latency_ms = round((now_monotonic() - started) * 1000, 1)
        log_event(
            "turn",
            session_id=session.session_id,
            status=turn_status,
            steps=steps_used,
            tools_ok=tool_calls_ok,
            tools_fail=tool_calls_fail,
            latency_ms=latency_ms,
        )
        add_metric("turn_latency_ms_total", latency_ms)

        # GeneratorExit(前端断流/aclose)不走 except Exception,所以未配对 call
        # 的占位补在这里:否则历史里 assistant(tool_calls) 没有配对 tool 消息,
        # 下次请求重建上下文时上游直接 400(plan-v2.md §2.5/2.7 一致性兜底)。
        for cid in unpaired:
            try:
                store.append_message(
                    model,
                    session.session_id,
                    role="tool",
                    content="（中断，未执行）",
                    tool_call_id=cid,
                )
                db.commit()
            except Exception as placeholder_err:  # noqa: BLE001
                logger.error(
                    "tool_placeholder_failed",
                    tool_call_id=cid,
                    error=str(placeholder_err),
                )
                try:
                    db.rollback()
                except Exception as rb_err:  # noqa: BLE001
                    logger.error("placeholder_rollback_failed", error=str(rb_err))

        # 正常结束/截断/报错/步数耗尽四条路都要落已生成的正文(plan §2.5)。
        # 用户屏幕上看到的内容必须和历史一致;这里失败必须自己兜底,
        # 否则异常会从 finally 裸奔出去(except 已结束,没人接)。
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
                try:
                    db.rollback()
                except Exception as rb_err:  # noqa: BLE001
                    logger.error("final_rollback_failed", error=str(rb_err))

    # 每条路都有显式终态帧,前端状态机不会停在"生成中"。注意:
    # 断点路径走的是上面的 return,不会执行到这里(不误发 done)。
    if turn_status == "done":
        yield DoneEvent()
    elif turn_status == "truncated":
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message="回复被 max_tokens 截断,内容可能不完整,请换个说法或加大模型的 max_tokens 再试",
        )
    elif turn_status == "loop_detected":
        # 语义与 max_steps 不同:这条是「我停了,因为看不出进展」,
        # 该由人接手,而不是让用户换说法重跑同样的事。
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message=(
                f"检测到连续 {repeat_limit} 次重复调用同一个工具(同样的参数),"
                "已停下避免空转。可以直接告诉我下一步做什么,或换个问法"
            ),
        )
    elif turn_status == "context_full":
        # 没有压缩(v4 的分层压缩还没做),窗口就是硬边界——所以这里不能
        # 让用户「回复继续」(再继续只会撞上游 400),要说清楚换会话接着做。
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message=(
                f"这一轮已经吃掉约 {context_budget:.0%} 的上下文"
                f"({last_prompt_tokens}/{context_window} tokens),再往下跑会挤掉前面的历史。"
                "新开一个会话接着做效果更好,或者告诉我先做哪一步"
            ),
        )
    elif turn_status == "tool_failures":
        # 有进展才继续;一直失败说明模型手里的信息/权限不足以完成,交回给用户。
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message=(
                f"连续 {max_failed_steps} 步工具调用全部失败(可能是被权限拒绝、路径不对或命令不可用),"
                "我先停下了。把报错贴给我,或者告诉我换条路"
            ),
        )
    elif turn_status == "max_steps":
        # 每回合都从库里重建上下文,所以「继续」就是接着做,已完成的步骤不会重跑。
        # 提示语必须说清楚这一点,否则用户以为输了、从头再来一遍。
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message=(
                f"本回合已跑满 {max_steps} 步还没收尾。回复「继续」我就接着做,"
                "已完成的步骤不会重跑"
            ),
        )
    elif turn_status == "error":
        pass  # except 分支已经发过 error 帧,这里不重复发
    else:
        # 兜底:每条路都该有结论,别让前端停在「生成中」
        yield ErrorEvent(
            code=CODE_AGENT_INCOMPLETE,
            message="回合结束了但没有明确结论,请重试或换个说法",
        )


async def run_turn(
    db: DbSession, session: RuntimeSession, user_text: str, model: str | None = None
) -> AsyncIterator[Event]:
    """第一段:已有断点不许插新消息 → 追加用户消息 → 从库重建上下文 → _react"""
    async with session.lock:  # 同一会话串行;与 resume_turn 共用这把锁
        store = SessionStore(db)

        # v2.1:上个断点没回答完,不许插新消息(plan §2.5)
        if _load_pending(store, session) is not None:
            yield ErrorEvent(
                code=CODE_BAD_REQUEST, message="还有待处理的确认/提问,请先回答"
            )
            return

        # 用户消息先落库再调 LLM:LLM 挂了用户说过的话也不能丢
        store.append_message(model, session.session_id, role="user", content=user_text)
        db.commit()

        _rebuild_messages(store, session)

        # 首轮给会话起标题(LLM 调用前落库,首轮 LLM 挂了标题也在)
        if len(session.messages) == 1:
            store.save_title(session.session_id, _session_title(user_text))
            db.commit()

        async with aclosing(_react(db, session, model, step_start=1)) as gen:
            async for ev in gen:
                yield ev


async def resume_turn(
    db: DbSession, session: RuntimeSession, answer: dict, model: str | None = None
) -> AsyncIterator[Event]:
    """后续段:从 session.pending 续跑。校验回执 → 清断点 → 补上那条 tool 结果
    → 从 call_index+1 继续 _react(plan-v2.md §2.5 / §2.7)"""
    async with session.lock:  # 与 run_turn 同一把锁:续跑期间不许别的请求插队
        store = SessionStore(db)
        pending = _load_pending(store, session)
        if not pending:
            yield ErrorEvent(code=CODE_BAD_REQUEST, message="没有待回答的断点")
            return
        # 关联键就是 tool_call_id:迟到/重发/串题都在这挡住
        if answer.get("tool_call_id") != pending.get("tool_call_id") or answer.get(
            "kind"
        ) != pending.get("kind"):
            yield ErrorEvent(
                code=CODE_BAD_REQUEST, message="断点不匹配（可能已回答或已过期）"
            )
            return

        # v2.4 观测:人机交互等待时长 + 回答分布
        wait_ms = round(
            (time.time() - pending.get("created_at", time.time())) * 1000, 1
        )
        log_event(
            pending.get("kind", "unknown"),
            session_id=session.session_id,
            action="answered",
            wait_ms=wait_ms,
            status=answer.get("status"),  # ask_user 三态;confirm 为 None
            approve=answer.get("approve"),  # confirm 二态
        )
        add_metric("human_wait_ms_total", wait_ms)

        # 先清断点,再补结果:即使后续执行失败,断点也不会卡住用户
        _save_pending(store, db, session, None)

        # 断线重连后内存快照是空的,从库重建(含断点前已执行完的 tool 消息)
        _rebuild_messages(store, session)

        use_model = model or pending.get("model")
        kind = pending.get("kind")
        # 续跑时重新读模式:用户可能在看确认弹窗期间把权限切走
        mode = _session_mode(store, session.session_id)
        cancelled = False

        if kind == "confirm":
            # confirm 二态:approve=true 执行命令,false 拒绝
            if bool(answer.get("approve")):
                try:
                    result = await registry.execute(
                        pending["name"],
                        pending["args"],
                        context={
                            "db": db,
                            "session_id": session.session_id,
                            "permission": mode.value,
                        },
                    )
                    result_text = str(result)
                except Exception as e:  # noqa: BLE001 — 工具失败当业务结果回灌
                    db.rollback()
                    logger.warning(
                        "resume_tool_failed",
                        session_id=session.session_id,
                        tool=pending["name"],
                        error=str(e),
                    )
                    result_text = f"工具执行失败: {e!s}"
            else:
                result_text = "用户拒绝执行该命令"
        elif kind == "ask_user":
            # ask_user 三态:answered / declined / cancelled。无 timeout 态:
            # 用户不回答就一直等,系统不替用户做决定(可靠性原则)。
            status = answer.get("status", "answered")
            if status == "cancelled":
                # 取消也要写 tool 结果,否则 assistant(tool_calls) 无配对 → 下次 400
                result_text = "用户取消了整个任务"
                cancelled = True
            elif status == "declined":
                result_text = "用户拒绝回答此问题,请基于合理假设继续"
            else:  # answered:拿用户给的答案
                result_text = str(answer.get("answer", ""))
        else:
            # 未知 kind:当业务错误回灌,不裸崩
            result_text = f"未知的断点类型:{kind}"

        # 补上断点那条 call 的 tool 消息;id 必须和 pending 的 call 一致,否则 400
        session.messages.append(
            {
                "role": "tool",
                "tool_call_id": pending["tool_call_id"],
                "content": result_text,
            }
        )
        store.append_message(
            use_model,
            session.session_id,
            role="tool",
            content=result_text,
            tool_call_id=pending["tool_call_id"],
        )
        db.commit()
        yield ToolCallEvent(
            step=pending["step"],
            name=pending["name"],
            args=pending["args"],
            result=result_text,
        )

        if cancelled:
            # 用户取消整个任务:tool 结果已补、历史合法,直接收尾,不再调 LLM
            yield DoneEvent()
            return

        # 从 call_index+1 继续:之前的 call 结果已在库里,绝不重跑
        async with aclosing(
            _react(
                db,
                session,
                use_model,
                step_start=pending["step"],
                pending_calls=pending["calls"],
                call_start=pending["call_index"] + 1,
            )
        ) as gen:
            async for ev in gen:
                yield ev
