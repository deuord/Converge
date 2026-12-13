# llm/usage.py — 把各供应商的 usage 归一成 TokenUsage
#
# 为什么单独一层:prompt_tokens / completion_tokens / total_tokens 三家一致,
# 但"缓存命中"的字段名不一致——
#   OpenAI 兼容: usage.prompt_tokens_details.cached_tokens
#   DeepSeek 原生: usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens
# 语义相同:prompt_tokens 里命中 prefix cache 的那部分。归一之后,账本与成本核算
# 只认 TokenUsage,不再关心供应商拼写。
from dataclasses import dataclass


@dataclass(frozen=True)
class TokenUsage:
    """一次调用的用量;cached ⊂ prompt(命中缓存的输入)"""

    prompt: int
    cached: int
    completion: int
    total: int

    @property
    def cache_hit_rate(self) -> float:
        """缓存命中率 = cached / prompt;0 抽样本时返回 0.0 而不是除零"""
        return round(self.cached / self.prompt, 4) if self.prompt else 0.0


def from_sdk_usage(usage) -> TokenUsage:
    """SDK 的 usage 对象 → TokenUsage(缺失字段按 0 处理,不抛)"""
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or 0)

    # OpenAI 风格:嵌套在 prompt_tokens_details 里
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached = int(getattr(details, "cached_tokens", 0) or 0)
    # DeepSeek 风格:顶层字段;SDK 模型允许 extra 字段,所以还要查 model_extra
    if not cached:
        cached = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
    if not cached:
        extra = getattr(usage, "model_extra", None) or {}
        cached = int(extra.get("prompt_cache_hit_tokens") or 0)

    return TokenUsage(
        prompt=prompt,
        # 供应商数据异常(命中 > 总数)时钳到 prompt,否则成本会算成负数
        cached=min(cached, prompt),
        completion=completion,
        total=total or prompt + completion,
    )
