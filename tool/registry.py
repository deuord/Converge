import inspect
from collections.abc import Callable
from typing import Any


class ToolRegistry:
    def __init__(self)->None:
        self._definitions: list[dict[str, Any]] = []
        self.handlers: dict[str, Callable[...,Any]] = {}

    def register(
            self,
            name:str,
            description:str,
            parameters:dict[str,Any],
            handler:Callable[...,Any],
            )->None:
                if name in self.handlers:
                    raise ValueError(f"工具 {name} 已注册")
                self._definitions.append({
                    "type":"function",
                    "function":{
                    "name":name,
                    "description":description,
                    "parameters":parameters,
                    },
                })
                self.handlers[name] = handler

    @property
    def definitions(self)->list[dict[str, Any]]:
        return self._definitions

    def execute(self,name:str,arguments:dict[str,Any],context:dict[str,Any] | None = None) -> Any:
        handler = self.handlers.get(name)
        if handler is None:
            raise ValueError(f"工具 {name} 未注册")
        merged = {**arguments, **(context or {})}
        sig = inspect.signature(handler)
        # 只传 handler 声明过的参数:context 里的 db/session_id 对 list_dir
        # 这种不接它们的工具要过滤掉,否则 TypeError。等价于业界 ToolRuntime
        # "框架只注入工具声明的依赖"。
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return handler(**merged)
        allowed = {k: v for k, v in merged.items() if k in sig.parameters}
        return handler(**allowed)


# 模块级单例:进程内只有一份注册表(告诉模型的定义 + 按 name 找 handler 必须同一份,
# 分两份会出现"模型能看见工具但执行不到")。放在 registry.py 自己文件里而不是
# tool/__init__.py,是为了避开一个坑:如果 __init__.py 里写 registry = ToolRegistry(),
# 就会把"tool.registry 这个子模块"这个名字遮住,别处 import tool.registry 拿到的是实例,
# 一路 AttributeError(这也是之前 module has no attribute 'register' 的一种变体)。
registry = ToolRegistry()
