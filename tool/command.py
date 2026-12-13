# app/tools/command.py — 命令执行工具:只管执行,执行前的"要不要问用户"在 runner 层按权限模式裁决
from __future__ import annotations

import subprocess

# 白名单/高危判断都挪到 common/permission.py:runner 要按模式裁决,工具层只负责执行。
# 这里保留 re-export,老的 `from tool.command import is_auto_approved` 不用改
from common.permission import PermissionMode, is_auto_approved
from common.workspace import is_inside, resolve_command_cwd
from tool.registry import ToolRegistry

__all__ = ["is_auto_approved", "register", "run_command"]


def run_command(
    cmd: str,
    session_id: str,
    cwd: str | None = None,
    permission: str = "workspace",
) -> str:
    # cwd 默认是**本会话工作区**(不是进程 CWD):web 端没有"用户打开的项目目录",
    # 不指定目录时命令就该待在会话自己的沙箱里,而不是仓库根
    workdir = resolve_command_cwd(cwd, session_id)
    if not is_inside(workdir, session_id) and permission != PermissionMode.FULL.value:
        return (
            f"cwd 越界:{cwd} 不在本会话工作区,当前权限模式不允许访问工作区外;"
            "要动工作区外的目录,先让用户把权限切到「完全权限」"
        )
    try:
        r = subprocess.run(
            cmd,
            shell=True,
            check=False,  # 非零退出码是业务结果(回灌给模型自纠),不是 Python 异常
            cwd=workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,  # 执行超过30秒、超时直接终止(确认等待永不超时,与这个无关,见 plan 2.5)
        )
    except subprocess.TimeoutExpired:
        return f"命令超过30s被终止:{cmd}"
    except (FileNotFoundError, NotADirectoryError):
        return f"文件或目录不存在:{workdir}"
    out = (r.stdout or "").strip() + (r.stderr or "")
    if len(out) > 4000:  # 防止输入太长爆上下文
        out = out[:4000] + f"\n...(输出共{len(out)}字符、已截断)"
    return f"exit={r.returncode}\n{out}"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="run_command",
        description="在本机 shell 执行一条命令,返回退出码和输出。默认在当前会话工作区执行;只读命令(如 ls、cat、grep、git status/log/diff)免确认,其余命令按用户的权限模式决定是否请求确认,用户可能拒绝;命令最长运行 30 秒",
        parameters={
            "type": "object",
            "properties": {
                "cmd": {
                    "type": "string",
                    "description": "要执行的 shell 命令,例如 ls -la",
                },
                "cwd": {
                    "type": "string",
                    "description": "工作目录,不传则用当前会话工作区",
                }
            },
            "required": ["cmd"],
        },
        handler=run_command,
    )
