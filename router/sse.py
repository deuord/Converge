# router/sse.py — SSE 帧编码(纯工具:dict → "data: {json}\n\n",不含业务)
import json


def sse(data: dict) -> str:
    # ensure_ascii=False:中文原文推回,前端 JSON.parse 直接可读
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
