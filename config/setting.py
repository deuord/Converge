import os
import re
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

_VAR_PATTERN = re.compile(r"\$\{(\w+)\}")
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_YAML = PROJECT_ROOT / "config" / "models.yaml"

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

class Setting(BaseSettings):
    """全局配置:default 指向 models 里某一项的 name"""
    default:str
    models:list[ModelConfig]
    # 基础设施配置:.env / 环境变量可覆写,带默认值(本地 docker compose 那套)
    database_url: str = "postgresql+psycopg://agent:agent123@localhost:5434/mini_agent"
    log_level: str = "INFO"  # DEBUG / INFO / WARNING / ERROR
    # env 里的值(如 AGENT_MAX_STEPS)可覆写字段;extra="ignore" 忽略无关环境变量
    model_config = SettingsConfigDict(extra="ignore")
    agent_max_steps: int = 6
    # 工具沙箱根:所有文件工具的路径都必须在它之内(解析符号链接后仍然成立)。
    # 默认项目根,这样 ./docs/xxx 相对路径天然可用;要读写别处用 WORKSPACE_ROOT 覆写
    workspace_root: str = str(PROJECT_ROOT)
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