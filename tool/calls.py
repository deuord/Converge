import json
from typing import Any


class ToolCallBufferError(ValueError):
    """工具调用分片缓冲/解析失败:调用方(runner)据此回灌清晰错误,不泄漏原始异常文本"""


def buffer_tool_calls(buf: dict[int, dict[str, str]], deltas: list[Any]) -> None:
    # 分片按 index 归位、id/name 只在首片出现、arguments 每片追加
    for delta in deltas:
        slot = buf.setdefault(delta.index, {"id": "", "name": "", "arguments": ""})
        if delta.id:
            # 同一个 index 出现两个不同 id = 上游异常(标准协议每个 call index 唯一)。
            # 静默覆盖会丢掉前一个 call 的 id/name、把两段参数粘成非法 JSON,
            # 最终报一句莫名其妙的 "Extra data"。宁可现在明确报错。
            if slot["id"] and slot["id"] != delta.id:
                raise ToolCallBufferError(
                    f"工具调用分片 index={delta.index} 出现两个不同 id"
                    f"({slot['id']} / {delta.id}),协议异常"
                )
            slot["id"] = delta.id
        if delta.function and delta.function.name:
            slot["name"] = delta.function.name
        if delta.function and delta.function.arguments:
            slot["arguments"] += delta.function.arguments


def parse_tool_calls(buf: dict[int, dict[str, str]]) -> list[dict[str, Any]]:
    # 拼接完整后才 json.loads —— 提前解析半截 json 会直接报错
    calls = []
    seen_ids: set[str] = set()
    for index in sorted(buf):
        slot = buf[index]
        if not slot["id"] or not slot["name"]:
            raise ToolCallBufferError(f"工具调用 {index} 缺少 id 或 name")
        # 同一个 id 出现在不同 index:下游会写两条相同 tool_call_id 的 tool 消息,
        # OpenAI 兼容接口直接 400;且 runner 的 unpaired.remove(id) 第二次会抛
        # ValueError 把整轮打成错误态。宁可现在明确报错,别让它流到下游。
        if slot["id"] in seen_ids:
            raise ToolCallBufferError(
                f"工具调用 index={index} 的 id={slot['id']!r} 与其他调用重复,协议异常"
            )
        seen_ids.add(slot["id"])
        try:
            # 无参工具(如 list_recent_files)部分供应商发空串,按 {} 处理;
            # 但截断的半截 JSON 仍必须报错(不能把 '{"path":' 当无参吞掉)。
            arguments = json.loads(slot["arguments"] or "{}")
        except json.JSONDecodeError as e:
            raise ToolCallBufferError(
                f"工具调用 {index}({slot['name']})的参数不是完整 JSON: {slot['arguments']!r}"
            ) from e
        # 参数必须是 JSON 对象:registry.execute 用 {**arguments} 展开,
        # null/数组会 TypeError 被工具失败兜底吞掉、白费一步;这里明确报错,
        # 让 error 帧给出准确原因而不是泛化 500。
        if not isinstance(arguments, dict):
            raise ToolCallBufferError(
                f"工具调用 {index}({slot['name']})的参数不是 JSON 对象: {arguments!r}"
            )
        calls.append({"id": slot["id"], "name": slot["name"], "arguments": arguments})

    return calls
