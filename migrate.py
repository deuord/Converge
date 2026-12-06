#!/usr/bin/env python
"""跨平台数据库迁移入口，替代 Makefile。

用法：
    uv run python migrate.py upgrade
    uv run python migrate.py rev -m "加字段说明"
    uv run python migrate.py down              # 回退一步
    uv run python migrate.py down 298c58e5732d # 回退到指定版本
    uv run python migrate.py current
    uv run python migrate.py history
    uv run python migrate.py sql               # 预览 SQL，不落库

为什么不用 Makefile：Windows 不自带 make（macOS/Linux 自带），装 make 要额外装
choco/scoop/msys2/WSL。Python 两个平台都必然有，用 alembic 的 Python API 直接调用，
不受 PATH、虚拟环境激活状态、工作目录影响。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parent


def _config() -> Config:
    """构造 alembic 配置。

    alembic.ini 里的 `prepend_sys_path = .` 是相对当前工作目录解析的，
    这里显式把项目根塞进 sys.path，保证在任意目录下调用都能 import 到 store.model。
    """
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="migrate.py",
        description="Converge 数据库迁移（跨平台，无需 make）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    sub.add_parser("upgrade", help="升级到最新版本")

    down = sub.add_parser("down", help="回退；默认回退一步")
    down.add_argument(
        "revision",
        nargs="?",
        default="-1",
        help="目标版本号，默认 -1（回退一步）",
    )

    rev = sub.add_parser("rev", help="生成迁移脚本（只生成，不改库）")
    rev.add_argument("-m", "--message", default="auto", help="迁移说明，默认 auto")

    sub.add_parser("current", help="查看当前版本")
    sub.add_parser("history", help="查看迁移历史")
    sub.add_parser("sql", help="预览将执行的 SQL（不落库）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    cfg = _config()

    if args.cmd == "upgrade":
        command.upgrade(cfg, "head")
    elif args.cmd == "down":
        command.downgrade(cfg, args.revision)
    elif args.cmd == "rev":
        command.revision(cfg, message=args.message, autogenerate=True)
    elif args.cmd == "current":
        command.current(cfg)
    elif args.cmd == "history":
        command.history(cfg)
    elif args.cmd == "sql":
        command.upgrade(cfg, "head", sql=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
