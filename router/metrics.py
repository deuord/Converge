# router/metrics.py — GET /api/metrics:聚合进程内观测计数(plan-common §1.6)
from fastapi import APIRouter

from common.obs import snapshot
from common.response import ok

router = APIRouter(tags=["metrics"])


def _register():
    router.add_api_route("/api/metrics", metrics, methods=["GET"])


def metrics() -> dict:
    """返回进程内计数快照:事件次数 + 累计 token/延迟。"""
    snap = snapshot()
    turns = snap.get("turn", 0)
    llm_calls = snap.get("llm_call", 0)
    data = {
        "events": {k: v for k, v in snap.items() if not k.endswith("_total")},
        "totals": {k: v for k, v in snap.items() if k.endswith("_total")},
        "derived": {
            "avg_turn_latency_ms": round(snap.get("turn_latency_ms_total", 0) / turns, 1) if turns else 0,
            "avg_llm_latency_ms": round(snap.get("llm_latency_ms_total", 0) / llm_calls, 1) if llm_calls else 0,
            "avg_human_wait_ms": round(
                snap.get("human_wait_ms_total", 0) / (snap.get("confirm", 0) + snap.get("ask_user", 0)), 1
            ) if (snap.get("confirm", 0) + snap.get("ask_user", 0)) else 0,
        },
    }
    return ok(data)


_register()
