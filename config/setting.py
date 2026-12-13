import os
import re
from datetime import time
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_VAR_PATTERN = re.compile(r"\$\{(\w+)\}")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_YAML = PROJECT_ROOT / "config" / "models.yaml"

class OffPeakPrice(BaseModel):
    """闲时(低价时段)单价:窗口按 timezone 的**本地**时间判定

    真实报价是"标准价 / 闲时价"两整套,所以这里给一整套价而不是折扣系数——
    折扣系数表达不了"只有输入打折、输出不打折"这种政策。

    windows 形如 ["00:30-08:30"],支持跨零点("22:00-02:00")。
    语义由 mode 决定(两种报价方式都存在,不能只支持一种):
      - include(默认):windows 是**闲时**窗口(如"00:30-08:30 打折");
      - exclude:windows 是**高峰**窗口,其余时间全是闲时。DeepSeek 就是这种
        ("工作日 9-12 / 14-18 高峰,其余全闲时")——硬套 include 会把周末白天
        算成高峰价,正好算反。

    days 只在这些星期几上判定 windows(ISO:1=周一 … 7=周日;空 = 每天)。
    exclude 模式下不在 days 里的日子整天算闲时(周末即此情形)。
    做不到的:中国法定节假日——配置里没有日历,节假日只能保守按高峰价算,
    或者那几天手动改配置(小账本不值得内置节假日表)。
    """

    timezone: str = "UTC"
    mode: str = "include"
    days: list[int] = []
    windows: list[str] = []
    input_price: float = 0.0
    cached_input_price: float | None = None
    output_price: float = 0.0

    # 配置错误要在启动时就炸,而不是等账单对不上才发现
    @field_validator("windows")
    @classmethod
    def _check_windows(cls, specs: list[str]) -> list[str]:
        for spec in specs:
            try:
                start_s, _, end_s = spec.partition("-")
                time.fromisoformat(start_s)
                time.fromisoformat(end_s)
            except ValueError as exc:
                raise ValueError(f"窗口格式应为 HH:MM-HH:MM,实际 {spec!r}") from exc
        return specs

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, mode: str) -> str:
        if mode not in {"include", "exclude"}:
            raise ValueError(f"mode 只能是 include / exclude,实际 {mode!r}")
        return mode

    @field_validator("days")
    @classmethod
    def _check_days(cls, days: list[int]) -> list[int]:
        for d in days:
            if not 1 <= d <= 7:
                raise ValueError(f"days 用 ISO 星期(1=周一 … 7=周日),实际 {d!r}")
        return days

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, name: str) -> str:
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"未知时区: {name!r}") from exc
        return name


class ModelConfig(BaseModel):
    """单个模型的连接配置(yaml 里 models 列表的一项)"""
    name:str
    provider:str
    api_key:str
    base_url:str
    model:str
    # 本次回复最多生成多少 token;None = 不传,用上游默认。
    # 设了它 runner 的截断检测(finish_reason == "length")才会真正触发
    max_tokens:int | None = None
    # 上下文窗口大小(token):状态条的"上下文占比" = 上一轮请求的 prompt ÷ 它。
    # None = 不知道(不显示百分比)——别猜,猜错比不显示更糟
    context_window: int | None = None
    # 采样温度:None = 不传(用上游默认)。评测(v4.0)要的是「同一条任务跑两次
    # 结论一致」,所以 runner 会显式传 0;日常聊天留 None 就好——温度 0 会让
    # 同一句话每次都回得一模一样,长对话里显得僵硬
    temperature: float | None = None
    # 计价:元 / 百万 token(供应商报价的单位)。写进 yaml 而不是代码里,
    # 调价只改配置;留 0 = 未配置,成本视图会把该模型标成 unpriced 而不是假装免费
    input_price: float = 0.0
    # 缓存命中(prefix cache read)部分的输入单价:命中通常便宜一个数量级。
    # None = 供应商没单独报价,命中部分按 input_price 计(不假装有折扣)
    cached_input_price: float | None = None
    output_price: float = 0.0
    # 闲时价(可选):不配 = 全天同价
    off_peak: OffPeakPrice | None = None

class Setting(BaseSettings):
    """全局配置:default 指向 models 里某一项的 name"""
    default:str
    models:list[ModelConfig]
    # 基础设施配置:.env / 环境变量可覆写,带默认值(本地 docker compose 那套)
    database_url: str = "postgresql+psycopg://agent:agent123@localhost:5434/mini_agent"
    log_level: str = "INFO"  # DEBUG / INFO / WARNING / ERROR
    # env 里的值(如 AGENT_MAX_STEPS)可覆写字段;extra="ignore" 忽略无关环境变量
    model_config = SettingsConfigDict(extra="ignore")
    # 单回合的步数上限:None = 不设上限(默认)。
    # 终止条件对齐业界 agent loop(DSH 的 dsh-agent-loop 的 Config 里只有
    # maxParallelToolCalls,根本没有步数上限):① 模型不再请求工具 ② 用户取消
    # ③ LLM 连续失败。次数不是「有没有进展」的代理指标,用它当安全阀会先把
    # 需要试错的正常任务砍掉(6 步时代,读错几次路径就撞顶)。
    # 真正兜死循环的是 agent_repeat_limit(同名同参重复)、agent_max_failed_steps
    # (连续几步全失败)和 agent_context_budget(上下文预算,没有压缩时的硬边界)。
    # 想设成本护栏就配数字;配了之后触顶提示会引导「继续」而不是重跑。
    agent_max_steps: int | None = None
    # 连续多少步「工具全部失败」就停:模型拿不到任何新信息还在硬试,该由人接手。
    agent_max_failed_steps: int = 3
    # 上下文预算:最近一次 prompt 占 context_window 的比例超过它就不再开新一步。
    # 这里没有做压缩(v4 的分层压缩还没做),所以窗口就是真上限——
    # 与其撞上游 400 context length,不如停在这里并把话说清楚。
    agent_context_budget: float = 0.9
    # 连续同名同参重复调用达到这个次数就判为空转,提前收尾。
    # 读文件试错不在其中(参数不同),只有反复读同一文件同一段才会被拦。
    agent_repeat_limit: int = 3
    # 工具沙箱根:每个会话在它下面有独立子目录 workspaces/<session_id>/。
    # 默认不指向仓库根(以前默认 PROJECT_ROOT,agent 干活直接写进 Converge 源码,
    # 仓库根冒出过 w.py/weather.json);要放到别处用 WORKSPACE_ROOT 覆写
    workspace_root: str = str(PROJECT_ROOT / "workspaces")
    # read_file 的大小上限(字节):超限直接拒绝,不让模型把 2GB 日志读进内存和上下文
    max_read_bytes: int = 2 * 1024 * 1024
    # CORS 白名单:本项目工具能读写文件,放开任意来源等于让任何网页都能借用户浏览器
    # 驱动你的 agent。pydantic-settings 对 list 类型按 JSON 解析(不是逗号分隔!),
    # env 覆写必须写 JSON 数组:CORS_ORIGINS='["http://a.com","http://b.com"]'
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    # 工具沙箱内的敏感文件黑名单:即使路径在 workspace_root 内,.env(真实 API key)、
    # .git(版本库)也不许工具读写。默认这些,可用 SENSITIVE_PATTERNS 覆写(JSON 数组)。
    sensitive_patterns: list[str] = [".env", ".git/", "config/models.yaml", ".ssh/"]

    def get_model(self,name:str | None = None) -> ModelConfig:
        """按名字取模型;不传取默认。chat_stream 从这里拿 base_url/api_key"""
        target = name or self.default
        for m in self.models:
            if m.name == target:
                return m
        raise ValueError(f"模型不存在: {target}")



def _expand_env(text:str) ->str:
    """把 yaml 文本里的 ${VAR} 替换成环境变量值。
    未设置的变量直接报错——漏配要在启动时炸,不要等调 LLM 才 401"""

    def repl(m:re.Match)->str:
        var = m.group(1)
        val = os.environ.get(var)
        if val is None:
            raise RuntimeError(f"models.yaml引用了未设置的环境变量{var},请检查.env")
        return val
    return _VAR_PATTERN.sub(repl, text)


@lru_cache
def get_setting() -> Setting:
    """全局配置单例:第一次调用时加载 .env + yaml,之后复用(lru_cache 缓存)"""
    # 先加载 .env 到环境变量,_expand_env 才能读到 key
    load_dotenv(PROJECT_ROOT / ".env")
    raw = _expand_env(MODELS_YAML.read_text(encoding="utf-8"))
    return Setting(**yaml.safe_load(raw))