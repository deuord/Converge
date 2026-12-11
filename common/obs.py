# common/obs.py — 全链路可观测:结构化 JSON 日志 + 内存计数器(plan-common §1.6)
# 约定:不手写 metrics.jsonl,structlog 已经把 JSON 打到标准输出;这里只额外维护
# 一组进程内计数器,供 GET /api/metrics 聚合查询。后期可换 Prometheus/Grafana。
# runner 禁 print,但允许调 log_event()——观测不违反传输无关纪律。
from collections import Counter
from threading import Lock
from time import monotonic

import structlog

logger = structlog.get_logger(__name__)

# 进程内计数器。key 是事件名/指标名,value 是累计值。用 Lock 保护:
# 工具 handler 跑在 to_thread 线程池里,埋点可能从多线程并发写。
_counts: Counter[str] = Counter()
_lock = Lock()


def log_event(event: str, **fields) -> None:
    """记一条结构化事件 + 对应计数 +1。

    event 命名:llm_call / turn / tool_call / confirm / ask_user / llm_retry 等。
    fields 里的敏感信息(api_key/原始异常)由调用方负责不传进来。
    """
    with _lock:
        _counts[event] += 1
    logger.info(event, **fields)


def add_metric(name: str, value: float) -> None:
    """累加一个数值型指标(token 数、耗时毫秒等)"""
    with _lock:
        _counts[name] += value


def snapshot() -> dict[str, float]:
    """返回当前计数快照(供 /api/metrics)。复制一份,避免外部改到内部 Counter。"""
    with _lock:
        return dict(_counts)


def reset() -> None:
    """清空计数器(测试用;生产不调用)"""
    with _lock:
        _counts.clear()


# ---- 计时辅助:用 monotonic 不受系统时钟调整影响 ----
def now_monotonic() -> float:
    return monotonic()
