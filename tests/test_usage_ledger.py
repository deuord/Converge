# tests/test_usage_ledger.py — P0-1:token 按次落库 + 成本视图(GET /api/metrics/usage)
# LLM 一律用假流替换(monkeypatch),不真调上游;账本行直接走 SessionStore 造,数字可控。
# 断言只认自己造的 session_id / 模型别名,不假设库里已有多少数据。
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from common.pricing import cost_cny, is_priced, tier_of
from config.setting import OffPeakPrice
from llm.usage import TokenUsage
from store.model import LlmCall
from store.session_store import SessionStore

MODEL_STREAM = "p0-1-stream-model"  # 假流用的别名
MODEL_AGG = "p0-1-agg-model"  # 端点聚合用的别名
MODEL_UNPRICED = "p0-1-unpriced-model"  # 未配价格用的别名


def _frames(resp) -> list[dict]:
    """SSE 响应体 → JSON 帧列表(data: 后跟一行 JSON)"""
    return [
        json.loads(line.removeprefix("data: "))
        for line in resp.text.splitlines()
        if line.startswith("data: ")
    ]


def _fake_stream(texts, usage=(11, 7), cached=0, latency_ms=123.4):
    """假 LLM 流:吐文本增量,流末按真实契约回调 on_usage

    真实 chat_stream 在 finally 里回调(见 llm/chat_stream.py),所以假流也要在
    生成器结束前调;usage=None 表示上游没发 usage chunk(断流/供应商不支持)。
    回调参数是归一后的 TokenUsage,不是 SDK 原始对象。
    """

    async def fake(messages, model=None, tools=None, on_usage=None, system_suffix=None):
        for t in texts:
            yield SimpleNamespace(content=t, tool_calls=None), None
        if on_usage is not None and usage is not None:
            prompt, completion = usage
            on_usage(
                MODEL_STREAM,
                TokenUsage(
                    prompt=prompt,
                    cached=cached,
                    completion=completion,
                    total=prompt + completion,
                ),
                latency_ms,
            )

    return fake


def _count_rows(db, session_id: str) -> int:
    return db.execute(
        select(func.count())
        .select_from(LlmCall)
        .where(LlmCall.session_id == session_id)
    ).scalar_one()


def test_one_row_per_llm_call(client, db, monkeypatch):
    """一次对话 → 账本一行,字段与回调参数逐项对齐(step 从 1 开始)"""
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["一答"]))
    sid = _frames(client.post("/api/v1/chat", json={"content": "hi"}))[0]["session_id"]

    rows = db.execute(select(LlmCall).where(LlmCall.session_id == sid)).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.model, row.step) == (MODEL_STREAM, 1)
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (11, 7, 18)
    assert row.cached_tokens == 0
    assert row.latency_ms == 123.4


def test_cached_tokens_are_recorded(client, db, monkeypatch):
    """缓存命中数必须落库:它是成本里唯一"便宜的那部分",丢了没法补"""
    monkeypatch.setattr(
        "service.chat.chat_stream", _fake_stream(["一答"], usage=(100, 5), cached=80)
    )
    sid = _frames(client.post("/api/v1/chat", json={"content": "hi"}))[0]["session_id"]
    row = db.execute(select(LlmCall).where(LlmCall.session_id == sid)).scalar_one()
    assert (row.prompt_tokens, row.cached_tokens) == (100, 80)


def test_no_usage_chunk_writes_no_row(client, db, monkeypatch):
    """上游没发 usage chunk → 不落库(宁可少一行账,也不写 total=0 的假账)"""
    monkeypatch.setattr("service.chat.chat_stream", _fake_stream(["一答"], usage=None))
    frames = _frames(client.post("/api/v1/chat", json={"content": "hi"}))
    sid = frames[0]["session_id"]
    assert [f["type"] for f in frames] == ["session", "chunk", "done"]
    assert _count_rows(db, sid) == 0


def test_usage_endpoint_aggregates(client, db, monkeypatch):
    """端点按模型/按天/按价档聚合;成本用现价算,平均延迟按有延迟的行算"""
    # 价格来源固定住:成本断言不能依赖 config/models.yaml 里填了什么
    monkeypatch.setattr(
        "router.metrics.cost_cny",
        lambda alias, p, cached, c, at: round((p + c) / 1_000_000, 6),
    )
    monkeypatch.setattr("router.metrics.is_priced", lambda alias: True)

    def _agg(model: str) -> dict:
        resp = client.get("/api/metrics/usage?days=1")
        assert resp.status_code == 200
        data = resp.json()["data"]
        for row in data["by_model"]:
            if row["model"] == model:
                return row
        return {"calls": 0, "total_tokens": 0, "cost_cny": 0.0, "avg_latency_ms": None}

    # 测试连的是真库,库里可能留着上次跑的行;断言用"前后差值"而不是绝对总数,
    # 否则第二次跑测试就必然失败(踩过)。
    before = _agg(MODEL_AGG)

    sid = client.post("/api/v1/sessions").json()["data"]["session_id"]
    store = SessionStore(db)
    store.record_llm_call(sid, MODEL_AGG, 1, 100.0, 1_000_000, 0, 1_000_000)
    store.record_llm_call(sid, MODEL_AGG, 2, 300.0, 0, 1_000_000, 1_000_000)
    db.commit()

    after = _agg(MODEL_AGG)
    assert after["calls"] - before["calls"] == 2
    assert after["total_tokens"] - before["total_tokens"] == 2_000_000
    # 每行成本 (p+c)/1M:1M → 1.0,两行共 2.0
    assert round(after["cost_cny"] - before["cost_cny"], 6) == 2.0
    assert after["avg_latency_ms"] is not None

    data = client.get("/api/metrics/usage?days=1").json()["data"]
    assert data["unpriced_models"] == []
    assert data["by_day"], "按天聚合不该为空"
    assert data["today"]["calls"] >= 2
    # 每条账本行都归到某一档价(没配价格=unpriced),不能漏桶
    assert sum(b["calls"] for b in data["by_tier"]) == data["total"]["calls"]


def test_cache_hit_rate_in_bucket(client, db, monkeypatch):
    """桶里 prompt=1M、cached=800k → 命中率 0.8;缓存命中要能被看见"""
    monkeypatch.setattr("router.metrics.cost_cny", lambda *a: 0.0)
    monkeypatch.setattr("router.metrics.is_priced", lambda alias: True)
    monkeypatch.setattr("router.metrics.tier_of", lambda alias, at: "standard")

    sid = client.post("/api/v1/sessions").json()["data"]["session_id"]
    store = SessionStore(db)
    store.record_llm_call(
        sid, MODEL_AGG, 1, 10.0, 1_000_000, 1, 1_000_001, cached_tokens=800_000
    )
    db.commit()

    data = client.get("/api/metrics/usage?days=1").json()["data"]
    row = next(r for r in data["by_model"] if r["model"] == MODEL_AGG)
    assert row["cached_tokens"] >= 800_000
    assert row["cache_hit_rate"] == round(row["cached_tokens"] / row["prompt_tokens"], 4)
    assert any(b["tier"] == "standard" for b in data["by_tier"])


def test_unpriced_model_is_flagged_not_silently_free(client, db, monkeypatch):
    """没配价格的模型:成本算 0,但必须出现在 unpriced_models 里"""
    monkeypatch.setattr("router.metrics.cost_cny", lambda *a: 0.0)
    monkeypatch.setattr("router.metrics.is_priced", lambda alias: False)

    sid = client.post("/api/v1/sessions").json()["data"]["session_id"]
    SessionStore(db).record_llm_call(sid, MODEL_UNPRICED, 1, 10.0, 5, 3, 8)
    db.commit()

    data = client.get("/api/metrics/usage?days=1").json()["data"]
    assert MODEL_UNPRICED in data["unpriced_models"]


def _cfg(**kw) -> SimpleNamespace:
    """构造一份价格配置;默认 = 标准价 1.0 / 缓存命中 0.1 / 输出 2.0,无闲时"""
    defaults = {
        "input_price": 1.0,
        "cached_input_price": 0.1,
        "output_price": 2.0,
        "off_peak": None,
    }
    defaults.update(kw)
    return SimpleNamespace(**defaults)


def test_cost_formula(monkeypatch):
    """元/百万 token:未命中 1M @1.0 + 输出 0.5M @2.0 = 2.0"""
    monkeypatch.setattr("common.pricing._price_of", lambda alias: _cfg())
    at = datetime(2026, 12, 13, 4, 0, tzinfo=UTC)
    assert cost_cny("any", 1_000_000, 0, 500_000, at) == 2.0
    assert cost_cny("any", 0, 0, 0, at) == 0.0
    assert is_priced("any") is True


def test_cache_hit_is_cheaper(monkeypatch):
    """1M prompt 里 800k 命中:200k@1.0 + 800k@0.1 = 0.28,而不是 1.0"""
    monkeypatch.setattr("common.pricing._price_of", lambda alias: _cfg())
    at = datetime(2026, 12, 13, 4, 0, tzinfo=UTC)
    assert cost_cny("any", 1_000_000, 800_000, 0, at) == 0.28
    # 命中数超过 prompt 是脏数据:钳到 prompt,不能算出负数
    assert cost_cny("any", 1_000_000, 2_000_000, 0, at) == 0.1


def test_off_peak_window_by_local_timezone(monkeypatch):
    """闲时价按配置时区的本地时间判定;跨零点窗口两段都算命中"""
    op = OffPeakPrice(
        timezone="Asia/Shanghai",
        windows=["00:30-08:30", "22:00-02:00"],
        input_price=0.5,
        cached_input_price=0.05,
        output_price=1.0,
    )
    monkeypatch.setattr("common.pricing._price_of", lambda alias: _cfg(off_peak=op))
    tz = timezone(timedelta(hours=8))

    # 北京 03:00 在 00:30-08:30 内 → 闲时
    peak = datetime(2026, 12, 13, 3, 0, tzinfo=tz)
    assert tier_of("any", peak) == "off_peak"
    assert cost_cny("any", 1_000_000, 0, 0, peak) == 0.5
    # 北京 12:00 → 标准价
    day = datetime(2026, 12, 13, 12, 0, tzinfo=tz)
    assert tier_of("any", day) == "standard"
    assert cost_cny("any", 1_000_000, 0, 0, day) == 1.0
    # 边界左闭右开:00:30 算,08:30 不算
    assert tier_of("any", datetime(2026, 12, 13, 0, 30, tzinfo=tz)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 13, 8, 30, tzinfo=tz)) == "standard"
    # 跨零点窗口:23:00 与 01:00 命中,21:00 不命中
    assert tier_of("any", datetime(2026, 12, 13, 23, 0, tzinfo=tz)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 13, 1, 0, tzinfo=tz)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 13, 21, 0, tzinfo=tz)) == "standard"


def test_naive_datetime_is_utc(monkeypatch):
    """naive 时间按 UTC 解释:UTC 20:00 = 北京次日 04:00,命中闲时"""
    op = OffPeakPrice(
        timezone="Asia/Shanghai",
        windows=["00:30-08:30"],
        input_price=0.5,
        output_price=1.0,
    )
    monkeypatch.setattr("common.pricing._price_of", lambda alias: _cfg(off_peak=op))
    assert tier_of("any", datetime(2026, 12, 13, 20, 0)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 13, 4, 0)) == "standard"


def test_unknown_model_is_unpriced(monkeypatch):
    """别名不在 models.yaml(改过名/删了)→ 未知即未定价,不能抛异常"""
    monkeypatch.setattr("common.pricing._price_of", lambda alias: None)
    at = datetime(2026, 12, 13, 4, 0, tzinfo=UTC)
    assert cost_cny("gone", 1_000_000, 0, 1_000_000, at) == 0.0
    assert tier_of("gone", at) == "unpriced"
    assert is_priced("gone") is False


def test_off_peak_exclude_mode_models_deepseek_peak_windows(monkeypatch):
    """exclude 模式:windows 是高峰(DaySeek 式:工作日 9-12 / 14-18),其余含周末全闲时

    这种报价用 include 模式写不出来(得把"高峰之外"枚举成窗口,周末必错)。
    """
    op = OffPeakPrice(
        timezone="Asia/Shanghai",
        mode="exclude",
        days=[1, 2, 3, 4, 5],
        windows=["09:00-12:00", "14:00-18:00"],
        input_price=1.0,
        cached_input_price=0.02,
        output_price=4.0,
    )
    monkeypatch.setattr(
        "common.pricing._price_of",
        lambda alias: _cfg(
            input_price=2.0, cached_input_price=0.04, output_price=8.0, off_peak=op
        ),
    )
    tz = timezone(timedelta(hours=8))

    # 2026-12-14 周一 10:00(高峰窗口内)→ 标准价 2.0;缓存命中 0.04
    monday_ten = datetime(2026, 12, 14, 10, 0, tzinfo=tz)
    assert tier_of("any", monday_ten) == "standard"
    assert cost_cny("any", 1_000_000, 0, 0, monday_ten) == 2.0
    assert cost_cny("any", 1_000_000, 1_000_000, 0, monday_ten) == 0.04
    # 左闭右开:09:00 已在高峰,12:00 已出高峰
    assert tier_of("any", datetime(2026, 12, 14, 9, 0, tzinfo=tz)) == "standard"
    assert tier_of("any", datetime(2026, 12, 14, 12, 0, tzinfo=tz)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 14, 13, 59, tzinfo=tz)) == "off_peak"
    assert tier_of("any", datetime(2026, 12, 14, 14, 0, tzinfo=tz)) == "standard"
    # 周一夜间 → 闲时 1.0
    assert cost_cny("any", 1_000_000, 0, 0, datetime(2026, 12, 14, 20, 0, tzinfo=tz)) == 1.0
    # 2026-12-19 周六 10:00:不在 days 里 → exclude 模式下整天闲时
    saturday_ten = datetime(2026, 12, 19, 10, 0, tzinfo=tz)
    assert tier_of("any", saturday_ten) == "off_peak"
    assert cost_cny("any", 1_000_000, 0, 0, saturday_ten) == 1.0


def test_off_peak_include_mode_respects_days(monkeypatch):
    """include 模式(默认):窗口只挂在 days 里的日子上,周末同一个钟点用标准价"""
    op = OffPeakPrice(
        timezone="Asia/Shanghai",
        days=[1, 2, 3, 4, 5],
        windows=["00:30-08:30"],
        input_price=0.5,
        output_price=1.0,
    )
    monkeypatch.setattr("common.pricing._price_of", lambda alias: _cfg(off_peak=op))
    tz = timezone(timedelta(hours=8))
    assert tier_of("any", datetime(2026, 12, 14, 3, 0, tzinfo=tz)) == "off_peak"  # 周一
    assert tier_of("any", datetime(2026, 12, 19, 3, 0, tzinfo=tz)) == "standard"  # 周六


def test_off_peak_config_rejects_bad_mode_and_days():
    """配置错误在加载时就炸:拼错的 mode / 不是 ISO 星期的 days 不该静默生效"""
    with pytest.raises(ValidationError):
        OffPeakPrice(timezone="Asia/Shanghai", mode="peak", windows=["09:00-12:00"])
    with pytest.raises(ValidationError):
        OffPeakPrice(timezone="Asia/Shanghai", days=[0], windows=["09:00-12:00"])
