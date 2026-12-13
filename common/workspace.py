# common/workspace.py — 会话工作区:每个会话一个独立目录,工具的读写与命令 cwd 都锁在这里
"""为什么需要(2026-12-13 真实踩到):workspace_root 原来直接等于仓库根,web 端又没有
"用户打开的项目目录"这个概念,于是 agent 每写一个文件都落在 Converge 源码里——仓库根
冒出过 w.py / weather.json。现在按会话隔离:

    <workspace_root>/<session_id>/        (默认 workspace_root = 仓库下 workspaces/)

一个会话的产出不串到另一个会话,也不污染仓库;工作区目录是懒创建的(第一次用到才建),
所以只看会话列表不会在磁盘上留一堆空目录。

想让它动真实项目时,正确的做法是切到「完全权限」给绝对路径,或者(以后)把会话工作区
绑到一个真实目录——不是把沙箱根改回仓库(那等于取消隔离)。
"""
from __future__ import annotations

from pathlib import Path

from config.setting import get_setting


def workspace_root() -> Path:
    return Path(get_setting().workspace_root)


def workspace_dir(session_id: str) -> Path:
    """取(必要时创建)会话工作区目录:绝对路径,已展开符号链接

    session_id 只来自库(uuid4().hex[:12]),这里仍然兜一层:万一被拼进 ../ 之类
    的字符串,resolve 后不在根内就报错,而不是把文件写到根外。
    """
    root = workspace_root().resolve()
    target = (root / session_id).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"非法的 session_id:{session_id!r}")
    target.mkdir(parents=True, exist_ok=True)
    return target


def is_inside(path: Path, session_id: str) -> bool:
    """路径(已 resolve)是否在本会话工作区内"""
    try:
        return path.resolve().is_relative_to(workspace_dir(session_id))
    except (OSError, ValueError):
        return False


def resolve_command_cwd(cwd: str | None, session_id: str) -> Path:
    """解析 run_command 的 cwd:不传/相对路径 → 会话工作区;绝对路径原样 resolve

    边界检查不在这里做(要按权限模式区分),调用方用 is_inside 判断。
    """
    root = workspace_dir(session_id)
    if not cwd or cwd in (".", "./"):
        return root
    raw = Path(cwd)
    return (raw if raw.is_absolute() else root / raw).resolve()
