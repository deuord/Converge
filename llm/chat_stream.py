# llm/chat_stream.py — OpenAI 兼容协议流式调用
# OpenAI SDK = "OpenAI 协议"的通用客户端。协议是指 /v1/chat/completions 这套
# 请求/响应格式,已成为事实标准:DeepSeek、mimo、通义、Kimi、Ollama、vLLM...
# 几乎所有国内外模型都实现这套协议,所以换个 base_url + api_key 就能切换供应商,
# 这就是"OpenAI 兼容"的含义——代码不用改,改的只是配置
import asyncio

import structlog
from openai import AsyncOpenAI

from config.setting import get_setting

logger = structlog.get_logger(__name__)


class LLMError(Exception):
    """上游 LLM 调用失败(网络/限流/上游 5xx)。

    对外只暴露安全话术,原始异常文本只进日志——上游错误里可能带 api_key、
    请求体片段,原样回灌 SSE 会泄漏。runner 据此码转 502,其余异常转 500。
    """

# ---------------- client 仓库:每个模型一个实例,建一次用到进程结束 ----------------
# AsyncOpenAI 内部包着 httpx.AsyncClient = 一层连接池,复用 = TCP/TLS 握手只做一次。
# 以前"每次调用现场新建、用完 close":并发一起来每个请求都重新 DNS/TCP/TLS 握手,
# 连接一个都用不上;现在改为模块级缓存,创建一次、全程复用,统一在 main.py
# lifespan 的 shutdown 里回收。
# 为什么按模型别名各建一个:每个模型 base_url/api_key 不同(一家店一条专线),
# 一个 client 只认一套地址和 key,不能全局共用一个。
_clients: dict[str, tuple[asyncio.AbstractEventLoop, AsyncOpenAI]] = {}


def _get_client(mcfg) -> AsyncOpenAI:
    """按 models.yaml 的模型配置取 client;没有 / 所在 event loop 已换才新建。

    event loop("打工人")维度:uvicorn 单进程单 loop,生产上永远同一个,缓存直接复用。
    测试/脚本里反复 asyncio.run() 会换 loop,旧 loop 里建的 client 再拿去用会报
    "Event loop is closed"——发现 loop 变了就丢弃重建(LangChain 踩过的坑)。
    """

    loop = asyncio.get_running_loop()
    entry = _clients.get(mcfg.name)
    if entry is not None and entry[0] is loop:
        return entry[1]  # 同一 loop 里建过 → 直接复用
    # 首次创建;或 loop 已换(旧 client 绑在已关闭的旧 loop 上,无法安全 close,直接弃用)
    client = AsyncOpenAI(
        api_key=mcfg.api_key,
        base_url=mcfg.base_url,
        max_retries=3,  # 429/5xx/连接错退避重试 3 次;400/401/403 天然不重试(SDK 默认,plan §1.2)
        timeout=120.0,  # 首字节/字节间隔超时,防上游假死把请求挂住(与注释一致)
    )
    _clients[mcfg.name] = (loop, client)
    return client


async def close_clients() -> None:
    """关停所有缓存客户端(由 main.py lifespan shutdown 在进程退出前调用)"""

    for _, client in _clients.values():
        await client.close()
    _clients.clear()


async def chat_stream(messages, model=None, tools=None):
    """流式调 LLM,逐段 yield delta 对象(async 生成器)

    model: models.yaml 里的模型别名,None 用默认模型
    tools: OpenAI function 定义列表,传给 API 让模型能发起 tool_calls(v2.3 用)
    """

    # ---------------- client:从模块级缓存取,不再每次新建 ----------------
    # 创建细节(api_key/base_url/max_retries/timeout)在模块顶部 _get_client,
    # 这里只负责"按模型别名取现成的";连接池复用 → TCP/TLS 握手只做一次
    mcfg = get_setting().get_model(model)
    client = _get_client(mcfg)

    # ---------------- create:对应 POST /v1/chat/completions 的请求体 ----------------
    # 常用参数(v1.0 用到的 + 之后会用到的,都在这认识一遍):
    #   model:        模型全名(发给服务端路由用),不是我们 yaml 里的别名
    #   messages:     对话历史,[{"role":"user","content":"..."}, ...]。
    #                 role 有三种:system(人设/规则)、user(用户)、assistant(AI 回复)。
    #                 服务端是无状态的,每轮都要把完整历史重发,上下文全靠这里拼
    #   stream:       True = SSE 流式,服务端边生成边推,客户端逐块收;
    #                 False = 等全部生成完一次性返回(阻塞久,桌面助手体验差)
    #   stream_options: 流式的附加开关。include_usage=True 让服务端在流末尾多发
    #                 一个空 choices 的 chunk,里面带本次 token 用量(计费用;
    #                 默认不发,所以要显式打开)
    #   tools:        function 定义列表,把"可以调用的工具"(如执行命令/读文件)
    #                 告诉模型。模型不直接执行,只是产出 tool_calls 结构说"我想
    #                 调 XX 工具、参数是 YY",由 runner 执行后把结果塞回 messages
    #                 再继续对话(v2.3 的 ReAct 循环靠它)
    #   tool_choice:  何时强制调工具:"auto"=模型自己决定(默认);
    #                 {"type":"function",...}=强制调指定函数;"none"=禁止调用
    #   temperature:  随机性 0~2,0≈稳定可复现,1≈发散。默认 1,一般不用动
    #   max_tokens:   本次回复最多生成多少 token,防止跑飞(如模型开始复读时截断)
    #   response_format: {"type":"json_object"} 强制返回 JSON(结构化输出用)
    # 注意各兼容供应商支持度不一:参数发了对方不认识会被忽略或报错,
    # 所以 v1.0 只发协议最通用的几个,别家的私有参数(如 mimo 的 thinking)
    # 不写死在这里,将来要开就进 models.yaml 按模型配置
    # 流式 create 要 await,返回 AsyncStream;异常时 stream 未赋值
    try:
        stream = await client.chat.completions.create(
            model=mcfg.model,  # 发给 API 的是模型全名,不是入参别名
            messages=messages,
            stream=True,
            stream_options={"include_usage": True},
            tools=tools,
            # max_tokens 只在 models.yaml 配了才发:None 传过去上游会报错。
            # 不配就用上游默认(此时 finish_reason 基本不会是 length,截断检测不触发)
            max_tokens=mcfg.max_tokens,
        )
    except Exception as e:
        # 上游网络/限流/5xx:原始异常文本可能带 api_key/请求体,只进日志不外泄
        logger.error("llm_create_failed", model=mcfg.name, error=str(e))
        raise LLMError("大模型调用失败") from e

    # ---------------- 读流:AsyncStream 像异步版的文件对象 ----------------
    # async for 每轮拿到一个 chunk(= 服务端一条 "data: {...}" 的 SSE 帧),
    # 结构:chunk.choices[0].delta —— 只有"增量",不是全文!
    #   delta.content:    文本增量,如 "你"、"好"。正常回复时有值
    #   delta.tool_calls: 工具调用增量(v2.3 用)。模型决定调工具时 content
    #                    为空,tool_calls 里有 name/arguments
    #   delta.reasoning_content: 思考模型(DeepSeek-R1 等)的推理过程增量
    # 流末尾服务端会发一个 finish_reason 标记(stop/tool_calls/length),
    # runner 靠它判断"正常结束还是被截断"。把它和 delta 绑成元组透传:
    # 只有最后一个 chunk 上 finish_reason 非空,其余都是 None,消费方照常用
    #
    # 收尾顺序不能反:finally 而不是正常结束才关——调用方中途 break(用户取消/断连)
    # 时生成器被关闭也会走到这,否则连接泄漏。只关 SSE 流不关 client(client 在
    # 模块级缓存复用,进程退出时由 main.py lifespan shutdown 统一回收)。
    try:
        async for chunk in stream:
            if not chunk.choices:
                # 末尾空 choices 的 chunk 带 usage(include_usage=True 才有)。
                # 之前直接 continue 丢掉了——token 用量是计费/观测的关键数据,
                # 这里至少记进日志,将来接 metrics(plan §1.6)也有出口。
                if getattr(chunk, "usage", None) is not None:
                    logger.info(
                        "llm_usage",
                        model=mcfg.name,
                        prompt_tokens=chunk.usage.prompt_tokens,
                        completion_tokens=chunk.usage.completion_tokens,
                        total_tokens=chunk.usage.total_tokens,
                    )
                continue
            choice = chunk.choices[0]
            yield choice.delta, choice.finish_reason
    finally:
        await stream.close()