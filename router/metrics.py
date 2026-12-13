# router/metrics.py — 观测出口
#   GET /api/metrics        进程内计数(实时,重启归零;延迟/事件次数看这里)
#   GET /api/metrics/usage  账本聚合(持久,重启不丢;token/成本/缓存命中/峰谷价看这里)
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from common.obs import snapshot
from common.pricing import cost_cny, is_priced, tier_of
from common.response import ok
from store.db import get_db
from store.model import LlmCall

router = APIRouter(tags=["metrics"])


def _register():
    router.add_api_route("/api/metrics", metrics, methods=["GET"])
    router.add_api_route("/api/metrics/usage", usage, methods=["GET"])


def metrics() -> dict:
    """返回进程内计数快照:事件次数 + 累计 token/延迟。"""
    snap = snapshot()
    turns = snap.get("turn", 0)
    llm_calls = snap.get("llm_call", 0)
    data = {
        "events": {k: v for k, v in snap.items() if not k.endswith("_total")},
        "totals": {k: v for k, v in snap.items() if k.endswith("_total")},
        "derived": {
            "avg_turn_latency_ms": round(
                snap.get("turn_latency_ms_total", 0) / turns, 1
            )
            if turns
            else 0,
            "avg_llm_latency_ms": round(
                snap.get("llm_latency_ms_total", 0) / llm_calls, 1
            )
            if llm_calls
            else 0,
            "avg_human_wait_ms": round(
                snap.get("human_wait_ms_total", 0)
                / (snap.get("confirm", 0) + snap.get("ask_user", 0)),
                1,
            )
            if (snap.get("confirm", 0) + snap.get("ask_user", 0))
            else 0,
        },
    }
    return ok(data)


def _empty_bucket() -> dict:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_cny": 0.0,
        "latency_ms_sum": 0.0,
        "latency_count": 0,
    }


def _finalize(bucket: dict) -> dict:
    """补齐派生字段:缓存命中率、平均延迟、四舍五入成本"""
    out = dict(bucket)
    out["cache_hit_rate"] = (
        round(bucket["cached_tokens"] / bucket["prompt_tokens"], 4)
        if bucket["prompt_tokens"]
        else 0.0
    )
    out["avg_latency_ms"] = (
        round(bucket["latency_ms_sum"] / bucket["latency_count"], 1)
        if bucket["latency_count"]
        else None
    )
    out["cost_cny"] = round(bucket["cost_cny"], 4)
    out.pop("latency_ms_sum")
    out.pop("latency_count")
    return out


def _accumulate(bucket: dict, *, prompt: int, cached: int, completion: int,
                total: int, cost: float, latency_ms: float | None) -> None:
    bucket["calls"] += 1
    bucket["prompt_tokens"] += prompt
    bucket["cached_tokens"] += cached
    bucket["completion_tokens"] += completion
    bucket["total_tokens"] += total
    bucket["cost_cny"] += cost
    if latency_ms is not None:
        bucket["latency_ms_sum"] += latency_ms
        bucket["latency_count"] += 1


def usage(
    db: Annotated[DbSession, Depends(get_db)],
    days: Annotated[
        int, Query(ge=1, le=90, description="回看天数,最近 N 天(含今天)")
    ] = 7,
) -> dict:
    """从 llm_call 账本聚合 token、缓存命中率与成本(按模型 / 按天 / 按价档)。

    为什么取调用级数据在 Python 里算,而不是 SQL 直接 group by:
    成本取决于"这次调用落在峰时还是闲时",而闲时窗口是按模型配置的本地时区 +
    非整点边界(00:30-08:30)。在 SQL 里拼时区窗口既难读也难测;个人账本量级
    (万级/周)取回内存折叠完全够用。真到百万级,改成写时落 cost_tier + 日粒度物化。

    和 GET /api/metrics 的分工:那边是进程内内存计数(实时、重启归零),
    这边查库(持久、重启不丢)。要"成本趋势"只能看这边。
    """
    now = datetime.now(UTC)
    since = now - timedelta(days=days)
    rows = db.execute(
        select(
            LlmCall.model,
            LlmCall.created_at,
            LlmCall.prompt_tokens,
            LlmCall.cached_tokens,
            LlmCall.completion_tokens,
            LlmCall.total_tokens,
            LlmCall.latency_ms,
        )
        .where(LlmCall.created_at >= since, LlmCall.deleted_at.is_(None))
        .order_by(LlmCall.created_at)
    ).all()

    by_model: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    by_tier: dict[str, dict] = {}
    total = _empty_bucket()
    unpriced: set[str] = set()
    for r in rows:
        day = r.created_at.astimezone(UTC).date().isoformat()
        tier = tier_of(r.model, r.created_at)
        cost = cost_cny(
            r.model, r.prompt_tokens, r.cached_tokens, r.completion_tokens, r.created_at
        )
        if r.total_tokens and not is_priced(r.model):
            unpriced.add(r.model)
        for bucket in (
            by_model.setdefault(r.model, {"model": r.model, **_empty_bucket()}),
            by_day.setdefault(day, {"date": day, **_empty_bucket()}),
            by_tier.setdefault(tier, {"tier": tier, **_empty_bucket()}),
            total,
        ):
            _accumulate(
                bucket,
                prompt=r.prompt_tokens,
                cached=r.cached_tokens,
                completion=r.completion_tokens,
                total=r.total_tokens,
                cost=cost,
                latency_ms=r.latency_ms,
            )

    today = now.date().isoformat()
    data = {
        "window": {"days": days, "since": since.isoformat(), "until": now.isoformat()},
        "today": _finalize(by_day.get(today, {"date": today, **_empty_bucket()})),
        "total": _finalize(total),
        "by_model": [
            _finalize(v)
            for v in sorted(by_model.values(), key=lambda x: -x["total_tokens"])
        ],
        "by_day": [_finalize(by_day[k]) for k in sorted(by_day)],
        # 峰时/闲时各自花了多少:调价窗口改动是否真的省钱,看这一栏
        "by_tier": [_finalize(by_tier[k]) for k in sorted(by_tier)],
        # 有 token 但没配价格 → 成本偏低,前端/看板必须显式提示,不然就是假数字
        "unpriced_models": sorted(unpriced),
    }
    return ok(data)


_register()
