# tests/test_session_usage.py — 会话用量状态条(GET /api/v1/sessions/{id}/usage)
# 派生口径(速率/命中率/上下文占比)用纯函数单测;端点只验证接线与聚合。
from service.usage import build_usage
from store.session_store import SessionStore

MODEL = "usage-test-model"  # 不在 models.yaml 里:验证"模型已下线就不显示窗口"


def test_build_usage_derives_rates():
    """口径逐项钉死:命中率、端到端速率、平均延迟、上下文占比"""
    data = build_usage(
        "s1",
        turns=3,
        steps=7,
        prompt_tokens=4_000_000,
        cached_tokens=3_800_000,
        completion_tokens=80_000,
        total_tokens=4_080_000,
        latency_ms_sum=40_000.0,
        latency_count=7,
        last_prompt_tokens=12_000,
        context_window=128_000,
    )
    assert data["cache_hit_rate"] == 0.95
    # 80k 输出 / 40s = 2000 tok/s(含首字;不是纯解码速率)
    assert data["tokens_per_second"] == 2000.0
    assert data["avg_latency_ms"] == 5714.3
    assert data["context"] == {"tokens": 12_000, "window": 128_000, "ratio": 0.0938}


def test_build_usage_empty_session_has_no_rates():
    """空会话:没有耗时就没有速率(不返回 0,0 会被读成"极慢")"""
    data = build_usage(
        "s0",
        turns=0,
        steps=0,
        prompt_tokens=0,
        cached_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        latency_ms_sum=0.0,
        latency_count=0,
        last_prompt_tokens=0,
        context_window=None,
    )
    assert data["tokens_per_second"] is None
    assert data["avg_latency_ms"] is None
    assert data["cache_hit_rate"] == 0.0
    assert data["context"] == {"tokens": 0, "window": None, "ratio": None}


def test_usage_endpoint_aggregates_session(client, db):
    """两次提问、两次调用(一步一调) → 轮次看 user 消息,步数看账本行"""
    store = SessionStore(db)
    sid = store.create().session_id
    db.commit()
    try:
        store.append_message(None, sid, "user", "第一问")
        store.append_message(None, sid, "assistant", "第一答")
        store.append_message(None, sid, "tool", "工具结果", tool_call_id="call_1")
        store.append_message(None, sid, "user", "第二问")
        store.record_llm_call(sid, MODEL, 1, 500.0, 1000, 50, 1050, cached_tokens=800)
        store.record_llm_call(sid, MODEL, 2, 1500.0, 2000, 100, 2100, cached_tokens=1800)
        db.commit()

        body = client.get(f"/api/v1/sessions/{sid}/usage").json()
        data = body["data"]
        assert body["code"] == 200
        assert (data["turns"], data["steps"]) == (2, 2)
        assert (
            data["prompt_tokens"],
            data["completion_tokens"],
            data["total_tokens"],
        ) == (3000, 150, 3150)
        assert data["cached_tokens"] == 2600
        assert data["cache_hit_rate"] == round(2600 / 3000, 4)
        assert data["tokens_per_second"] == round(150 / 2.0, 1)
        assert data["avg_latency_ms"] == 1000.0
        # 上下文按最后一次调用算,不是两次相加的 3000
        assert data["context"]["tokens"] == 2000
        # 别名不在 models.yaml → 窗口未知,不显示百分比
        assert data["context"]["window"] is None
        assert data["context"]["ratio"] is None
    finally:
        client.delete(f"/api/v1/sessions/{sid}")


def test_usage_endpoint_404_for_missing_session(client):
    resp = client.get("/api/v1/sessions/nope-not-a-session/usage")
    assert resp.status_code == 404
    assert resp.json()["code"] == 404
