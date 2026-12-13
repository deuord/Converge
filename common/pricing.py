# common/pricing.py — 成本核算;价格来源是 config/models.yaml,代码里不写死
#
# 真实账单不是"tokens × 单价"一件事,这里处理三个维度:
#   1. 输入分两档:缓存未命中按 input_price,命中 prefix cache 的部分按 cached_input_price
#      (命中通常便宜一个数量级;不单独记 cached_tokens 就永远算不出来)
#   2. 时段分两档:闲时(如 00:30-08:30 北京时间)是一整套独立单价,不是简单打折
#   3. 价格会变:所以账本只存 usage,成本按**查询时刻**读到的价格算
# 单位统一为 元 / 百万 token(与供应商报价一致)。
from dataclasses import dataclass
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.setting import ModelConfig, OffPeakPrice, get_setting

_MILLION = 1_000_000


@dataclass(frozen=True)
class UnitPrice:
    """某一时刻生效的一套单价(元/百万 token)及它属于哪一档"""

    input: float
    cached_input: float
    output: float
    tier: str  # "standard" / "off_peak"


def _price_of(alias: str) -> ModelConfig | None:
    """按模型别名取配置;别名不存在返回 None(历史账本里可能有已删除的模型)"""
    for m in get_setting().models:
        if m.name == alias:
            return m
    return None


def _cached_price(explicit: float | None, fallback: float) -> float:
    """没单独报缓存价 = 命中部分按未命中价算(高估,不假装有折扣)"""
    return fallback if explicit is None else explicit


def _windows(op: OffPeakPrice) -> list[tuple[time, time]]:
    out: list[tuple[time, time]] = []
    for spec in op.windows:
        start_s, _, end_s = spec.partition("-")
        out.append((time.fromisoformat(start_s), time.fromisoformat(end_s)))
    return out


def _in_window(t: time, start: time, end: time) -> bool:
    """左闭右开;start > end 表示跨零点(22:00-02:00)"""
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def _local_dt(at: datetime, tz_name: str) -> datetime:
    """把调用时刻换算到闲时窗口所在的本地时区;naive 时间按 UTC 解释"""
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = UTC  # 配置加载时已校验过,这里只是兜底(Windows 缺 tzdata)
    return at.astimezone(tz)


def _is_off_peak(op: OffPeakPrice, at: datetime) -> bool:
    """这一刻是否按闲时价算;include / exclude 两种窗口语义见 OffPeakPrice"""
    local = _local_dt(at, op.timezone)
    if op.days and local.isoweekday() not in op.days:
        # windows 只挂在 days 里的日子上:不在这些天 → exclude 模式下整天闲时,
        # include 模式下整天标准价
        return op.mode == "exclude"
    hit = any(_in_window(local.time(), s, e) for s, e in _windows(op))
    return not hit if op.mode == "exclude" else hit


def resolve_price(alias: str, at: datetime) -> UnitPrice | None:
    """某次调用在 at 时刻该用哪套价;模型未配置价格返回 None"""
    mcfg = _price_of(alias)
    if mcfg is None:
        return None

    op = mcfg.off_peak
    if op is not None and _is_off_peak(op, at):
        return UnitPrice(
            input=op.input_price,
            cached_input=_cached_price(op.cached_input_price, op.input_price),
            output=op.output_price,
            tier="off_peak",
        )

    return UnitPrice(
        input=mcfg.input_price,
        cached_input=_cached_price(mcfg.cached_input_price, mcfg.input_price),
        output=mcfg.output_price,
        tier="standard",
    )


def cost_of(
    price: UnitPrice, prompt_tokens: int, cached_tokens: int, completion_tokens: int
) -> float:
    """已有单价时直接算(调用级聚合时省一次配置查找)"""
    cached = min(cached_tokens, prompt_tokens)
    miss = prompt_tokens - cached
    return round(
        (miss * price.input + cached * price.cached_input + completion_tokens * price.output)
        / _MILLION,
        6,
    )


def cost_cny(
    alias: str,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    at: datetime,
) -> float:
    """一次调用的成本(元);未配价返回 0.0,调用方用 is_priced 区分"没配价"和"真免费"""
    price = resolve_price(alias, at)
    if price is None:
        return 0.0
    return cost_of(price, prompt_tokens, cached_tokens, completion_tokens)


def tier_of(alias: str, at: datetime) -> str:
    """该调用落在哪一档价:standard / off_peak / unpriced"""
    price = resolve_price(alias, at)
    return price.tier if price is not None else "unpriced"


def is_priced(alias: str) -> bool:
    """yaml 里给这个模型填过价(标准价或闲时价都算)"""
    mcfg = _price_of(alias)
    if mcfg is None:
        return False
    if mcfg.input_price or mcfg.output_price:
        return True
    op = mcfg.off_peak
    return bool(op and (op.input_price or op.output_price))
