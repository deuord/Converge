import json
from typing import Any


def buffer_tool_calls(buf:dict[int,dict[str,str]],deltas:list[Any]) -> None:
    #分片按index归位、id/name 只在首片出现arguments每片追加
    for delta in deltas:
        slot = buf.setdefault(delta.index,{"id":"","name":"","arguments":""})
        if delta.id:
            slot["id"] = delta.id
        if delta.function and delta.function.name:
            slot["name"] = delta.function.name
        if delta.function and delta.function.arguments:
            slot["arguments"] += delta.function.arguments

def parse_tool_calls(buf:dict[int,dict[str,str]]) -> list[dict[str,Any]]:
    #拼接完整后才json.loads --提前解析半截json会直接报错
    calls = []
    for index in sorted(buf):
        slot = buf[index]
        if not slot["id"] or not slot["name"]:
            raise ValueError(f"工具调用 {index} 缺少 id 或 name")
        calls.append({"id":slot["id"],"name":slot["name"],"arguments":json.loads(slot["arguments"])})

    return calls

