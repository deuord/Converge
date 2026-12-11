# cli.py — v2.4 CLI:一问一答的终端交互(plan §2.6 "CLI 是一问一答")
# 断点的确认/提问在终端就地打印、读一行 input(),不走 HTTP resume 端点。
# 无超时:用户不回答就一直等(可靠性原则,见实现记录 8)。
import asyncio

from sqlalchemy.orm import Session as DbSession

from common.event import (
    AskUserEvent,
    ChunkEvent,
    ConfirmRequestEvent,
    DoneEvent,
    ErrorEvent,
    ToolCallEvent,
)
from service.chat import resume_turn, run_turn
from service.runtime import get_or_create
from service.session import SessionService
from store.db import SessionLocal, ping


def _print_event(ev) -> None:
    """把 service 事件渲染到终端"""
    if isinstance(ev, ChunkEvent):
        print(ev.content, end="", flush=True)
    elif isinstance(ev, ToolCallEvent):
        print(f"\n[工具 {ev.name}] {ev.result}")
    elif isinstance(ev, ConfirmRequestEvent):
        print(f"\n[需要确认] 命令: {ev.cmd} (目录: {ev.cwd})")
    elif isinstance(ev, AskUserEvent):
        opts = f" 选项: {ev.options}" if ev.options else ""
        print(f"\n[提问] {ev.question}{opts}")
    elif isinstance(ev, ErrorEvent):
        print(f"\n[错误 {ev.code}] {ev.message}")
    elif isinstance(ev, DoneEvent):
        print()  # 换行,回到输入提示


async def _drive(db: DbSession, session_id: str, agen) -> None:
    """消费事件流:边打印边收集,遇到需要用户输入的断点就停下,返回后从 stdin 读回答续跑"""
    pending_answer = None
    async for ev in agen:
        _print_event(ev)
        if isinstance(ev, ConfirmRequestEvent):
            pending_answer = {
                "kind": "confirm", "tool_call_id": ev.tool_call_id,
                "cmd": ev.cmd, "cwd": ev.cwd,
            }
        elif isinstance(ev, AskUserEvent):
            pending_answer = {
                "kind": "ask_user", "tool_call_id": ev.tool_call_id,
                "question": ev.question, "options": ev.options,
            }
    return pending_answer


async def _session_loop() -> None:
    db = SessionLocal()
    try:
        svc = SessionService(db)
        row = svc.create()
        db.commit()
        session = get_or_create(row.session_id)
        session_id = row.session_id
        print(f"会话 {session_id} — 输入内容开始对话，空行退出。")

        while True:
            try:
                user_text = input("\n> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not user_text:
                break

            # 第一段:正常回合(有 pending 时 run_turn 会报错提示先回答,CLI 里不该发生)
            answer = await _drive(db, session_id, run_turn(db, session, user_text))
            # 断点循环:确认/提问一问一答,直到本段跑完(无新断点)
            while answer is not None:
                if answer["kind"] == "confirm":
                    y = input("  执行? [y/N] ").strip().lower()
                    reply = {
                        "tool_call_id": answer["tool_call_id"], "kind": "confirm",
                        "approve": y in ("y", "yes"),
                    }
                else:  # ask_user
                    a = input("  你的回答(直接回车=拒绝回答，输入 /cancel 取消任务): ").strip()
                    reply = {
                        "tool_call_id": answer["tool_call_id"], "kind": "ask_user",
                        "status": ("cancelled" if a == "/cancel" else "declined" if not a else "answered"),
                        "answer": a,
                    }
                answer = await _drive(db, session_id, resume_turn(db, session, reply))
    finally:
        db.close()


def main() -> None:
    ping()  # 启动检查 DB(和 main.py lifespan 一致)
    asyncio.run(_session_loop())


if __name__ == "__main__":
    main()
