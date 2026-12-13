# service/usage.py — 会话用量:把账本原始计数折叠成状态条要展示的数字
# 纯函数不碰库:数字怎么算(尤其"速率"和"上下文占比"的口径)是业务决定,值得单测。
from __future__ import annotations


def build_usage(
    session_id: str,
    *,
    turns: int,
    steps: int,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    latency_ms_sum: float,
    latency_count: int,
    last_prompt_tokens: int,
    context_window: int | None,
) -> dict:
    """一次会话的累计用量。

    tokens_per_second = 输出 token ÷ 累计调用耗时。这是**含首字**的端到端速率:
    首字要等 prefill + 网络,所以比"纯解码速率"低。状态条上用户想知道的是
    "这个模型用起来快不快",端到端才是他实际体感;要拆首字延迟需要 TTFT 采集,
    那是另一个列(见 plan P1)。

    context.ratio 的分母是 models.yaml 的 context_window,不知道就返回 None
    (前端不显示百分比),而不是拿硬编码的 128k 去猜。
    """
    seconds = latency_ms_sum / 1000
    return {
        "session_id": session_id,
        "turns": turns,
        "steps": steps,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "total_tokens": total_tokens,
        "cache_hit_rate": round(cached_tokens / prompt_tokens, 4) if prompt_tokens else 0.0,
        "tokens_per_second": round(completion_tokens / seconds, 1) if seconds > 0 else None,
        "avg_latency_ms": round(latency_ms_sum / latency_count, 1) if latency_count else None,
        "context": {
            # 累计 prompt 每轮都重发一遍历史,直接累加会得出"上下文 11M"这种假数,
            # 所以上下文占用只看最近一次调用的输入
            "tokens": last_prompt_tokens,
            "window": context_window,
            "ratio": round(last_prompt_tokens / context_window, 4) if context_window else None,
        },
    }
