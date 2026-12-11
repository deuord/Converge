# tests/test_obs.py — v2.4 观测:内存计数 + 聚合端点(真计数,不造假数据)
import pytest

from common import obs


@pytest.fixture(autouse=True)
def clean_counts():
    """每个测试前后清空计数,避免互相污染"""
    obs.reset()
    yield
    obs.reset()


def test_log_event_counts():
    obs.log_event("turn", session_id="s1", status="done")
    obs.log_event("turn", session_id="s2", status="done")
    assert obs.snapshot()["turn"] == 2


def test_add_metric_accumulates():
    obs.add_metric("llm_tokens_total", 100)
    obs.add_metric("llm_tokens_total", 50)
    assert obs.snapshot()["llm_tokens_total"] == 150


def test_metrics_endpoint_aggregates(tmp_path, monkeypatch):
    """GET /api/metrics 真聚合计数:埋点后读端点,断言 derived 算对"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from router.metrics import router as metrics_router

    obs.reset()
    obs.log_event("turn", session_id="s1")
    obs.log_event("turn", session_id="s2")
    obs.add_metric("turn_latency_ms_total", 300)  # 平均 150
    obs.log_event("llm_call", model="m")
    obs.log_event("ask_user", session_id="s1", action="answered")
    obs.add_metric("human_wait_ms_total", 5000)  # ask_user 1 次 → 平均 5000

    app = FastAPI()
    app.include_router(metrics_router)
    c = TestClient(app)
    body = c.get("/api/metrics").json()

    assert body["code"] == 200
    assert body["data"]["events"]["turn"] == 2
    assert body["data"]["derived"]["avg_turn_latency_ms"] == 150
    assert body["data"]["derived"]["avg_human_wait_ms"] == 5000
