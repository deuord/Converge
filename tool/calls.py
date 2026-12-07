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
    for index in sorted(buf):
        slot = buf[index]
        if not slot["id"] or not slot["name"]:
            raise ToolCallBufferError(f"工具调用 {index} 缺少 id 或 name")
        try:
            arguments = json.loads(slot["arguments"])
        except json.JSONDecodeError as e:
            raise ToolCallBufferError(
                f"工具调用 {index}({slot['name']})的参数不是完整 JSON: {slot['arguments']!r}"
            ) from e
        calls.append({"id": slot["id"], "name": slot["name"], "arguments": arguments})

    return calls
