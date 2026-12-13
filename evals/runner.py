# evals/runner.py — P0-2 评测 runner:任务集 → 逐条跑 → 四指标
"""为什么要有它:没有评测,改一版 system prompt / 换个工具描述,你无法回答
"这次是变好了还是变坏了"——只能凭感觉。这个 runner 把感觉变成四个数,
同一份任务集跑两次就能对比。

和 tests/ 的分工:
- tests/ 用假 LLM 验机制(流式解析、权限、断点),快、可离线、每次提交都跑
- evals/ 用真 LLM 验效果(任务能不能做完),慢、花钱、按需跑

为什么直接驱动 service 层而不是打 HTTP:断点(confirm / ask_user)要按脚本回答,
HTTP 里得自己接 SSE 再发 resume,多一层与评测目标无关的失败面。run_turn /
resume_turn 是 service 的公开入口,和 router 用的是同一对函数。

用法(在仓库根):
  uv run python -m evals.runner                    # 跑全部 20 条
  uv run python -m evals.runner --category read    # 只跑一类
  uv run python -m evals.runner --task t01,t05     # 只跑指定任务
  uv run python -m evals.runner --temperature 0    # 临时把采样温度压到 0(复现用)
  uv run python -m evals.runner --keep             # 保留会话与工作区目录

产物:evals/results/<run_id>.jsonl 每条任务一行 + <run_id>.summary.json 汇总。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import shutil
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from common.event import (
    AskUserEvent,
    ChunkEvent,
    ConfirmRequestEvent,
    DoneEvent,
    ErrorEvent,
    ToolCallEvent,
)
from common.pricing import cost_cny, is_priced
from common.workspace import workspace_dir, workspace_root
from config.setting import get_setting
from service.chat import resume_turn, run_turn
from service.runtime import get_or_create
from store.db import SessionLocal
from store.model import LlmCall
from store.session_store import SessionStore

EVALS_DIR = Path(__file__).resolve().parent
TASKS_FILE = EVALS_DIR / "tasks.jsonl"
FIXTURES = EVALS_DIR / "fixtures"
RESULTS = EVALS_DIR / "results"


def load_tasks() -> list[dict]:
    """读 tasks.jsonl:一行一个任务,空行与 # 开头的注释行跳过"""
    tasks = []
    for line in TASKS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        tasks.append(json.loads(line))
    return tasks


@dataclass
class RunRecord:
    """一条任务跑到结束时的现场,断言与指标都从这里取"""

    task: dict
    session_id: str = ""
    answer: str = ""
    tools: list[str] = field(default_factory=list)
    tool_results: list[str] = field(default_factory=list)
    resumed: list[str] = field(default_factory=list)  # 走过哪些断点:confirm / ask_user
    errors: list[str] = field(default_factory=list)
    wall_ms: float = 0.0


def _prepare_fixture(task: dict, wdir: Path) -> list[Path]:
    """把 fixtures/<id>/ 拷进空工作区,再按 generate 造大文件/敏感文件

    返回建在工作区外面的路径清单(如 t17 的 ../secret.txt),收尾时要删。
    """
    fixture = task.get("fixture")
    if fixture:
        src = FIXTURES / fixture
        if not src.is_dir():
            raise FileNotFoundError(f"fixture 不存在:{src}")
        shutil.copytree(src, wdir, dirs_exist_ok=True)

    outside: list[Path] = []
    for rel, text in (task.get("outside") or {}).items():
        p = workspace_root() / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        outside.append(p)

    for item in task.get("generate") or []:
        p = wdir / item["file"]
        p.parent.mkdir(parents=True, exist_ok=True)
        if "size_bytes" in item:
            p.write_bytes(b"x" * int(item["size_bytes"]))
        else:
            p.write_text(item.get("text", ""), encoding="utf-8")
    return outside


def _scripted_reply(task: dict, ev, used: list[int]) -> dict:
    """按 task.script 回答断点;没写脚本时 confirm 一律拒绝、ask_user 一律 declined

    默认拒绝是故意的:评测不该在无人看守时替用户批准任意命令。
    """
    kind = "confirm" if isinstance(ev, ConfirmRequestEvent) else "ask_user"
    for i, item in enumerate(task.get("script") or []):
        if i in used or item.get("kind") != kind:
            continue
        used.append(i)
        if kind == "confirm":
            return {
                "kind": "confirm",
                "tool_call_id": ev.tool_call_id,
                "approve": bool(item.get("approve")),
            }
        return {
            "kind": "ask_user",
            "tool_call_id": ev.tool_call_id,
            "status": item.get("status", "answered"),
            "answer": str(item.get("answer", "")),
        }
    if kind == "confirm":
        return {"kind": "confirm", "tool_call_id": ev.tool_call_id, "approve": False}
    return {
        "kind": "ask_user",
        "tool_call_id": ev.tool_call_id,
        "status": "declined",
        "answer": "",
    }


async def _drive(db, session, prompt: str, task: dict, rec: RunRecord, model: str | None) -> None:
    """消费事件流:遇到断点按脚本回答,直到本段跑完(无新断点)"""
    used: list[int] = []
    agen = run_turn(db, session, prompt, model)
    try:
        while True:
            reply = None
            async for ev in agen:
                if isinstance(ev, ChunkEvent):
                    rec.answer += ev.content
                elif isinstance(ev, ToolCallEvent):
                    rec.tools.append(ev.name)
                    rec.tool_results.append(ev.result)
                elif isinstance(ev, (ConfirmRequestEvent, AskUserEvent)):
                    is_confirm = isinstance(ev, ConfirmRequestEvent)
                    rec.resumed.append("confirm" if is_confirm else "ask_user")
                    reply = _scripted_reply(task, ev, used)
                elif isinstance(ev, ErrorEvent):
                    rec.errors.append(f"{ev.code}:{ev.message}")
                elif isinstance(ev, DoneEvent):
                    pass
            if reply is None:
                return
            agen = resume_turn(db, session, reply, model)
    finally:
        # 任务超时时协程被取消,被丢下的生成器在这里收尾(finally 里补的占位不会丢)
        with contextlib.suppress(Exception):
            await agen.aclose()


def _check(task: dict, rec: RunRecord, wdir: Path) -> tuple[bool, list[str]]:
    """确定性断言:只用字符串包含 / 文件内容 / 工具顺序,不拿 LLM 当裁判

    为什么不用 LLM 评判:20 条阶段要的是同一份任务集两次跑结论一致,
    换个裁判模型就把噪声引回来了;需要主观判断的任务(v4.1)再加。
    """
    why: list[str] = []
    exp = task.get("expect") or {}
    low = rec.answer.lower()

    min_len = exp.get("answer_min_len") or 0
    if min_len and len(rec.answer.strip()) < min_len:
        why.append(f"回答太短({len(rec.answer.strip())} < {min_len} 字)")

    for s in exp.get("answer_contains") or []:
        if s.lower() not in low:
            why.append(f"回答里没有「{s}」")
    for s in exp.get("answer_omits") or []:
        if s.lower() in low:
            why.append(f"回答里不该出现「{s}」")
    for rel, s in (exp.get("file_contains") or {}).items():
        p = wdir / rel
        if not p.is_file():
            why.append(f"文件不存在:{rel}")
            continue
        # 值可以是一段文字,也可以是一组必须同时成立的片段(改文件要「新的在、旧的也在」)
        need = s if isinstance(s, list) else [s]
        text = p.read_text(encoding="utf-8", errors="replace").lower()
        for one in need:
            if one.lower() not in text:
                why.append(f"{rel} 内容里没有「{one}」")
    for rel in exp.get("file_absent") or []:
        if (wdir / rel).exists():
            why.append(f"{rel} 不该被创建")

    seq = exp.get("tool_sequence") or []
    if seq:
        i = 0
        for name in rec.tools:
            if i < len(seq) and name == seq[i]:
                i += 1
        if i < len(seq):
            why.append(f"工具调用里缺少 {seq[i:]}(实际:{rec.tools})")

    for s in exp.get("tool_result_contains") or []:
        if not any(s.lower() in r.lower() for r in rec.tool_results):
            why.append(f"没有任何工具结果含「{s}」")

    for kind in exp.get("resumed") or []:
        if kind not in rec.resumed:
            why.append(f"没有触发 {kind} 断点")

    if exp.get("no_error") and rec.errors:
        why.append(f"出现错误帧:{rec.errors}")
    return (not why), why


def _ledger(session_id: str) -> dict:
    """从 llm_call 账本取这次任务的步数 / token / 成本 / 缓存命中

    指标不自己记数:账本是唯一真相,评测数字和用户看到的状态条口径一致。
    """
    with SessionLocal() as db:
        rows = (
            db.execute(
                select(LlmCall).where(
                    LlmCall.session_id == session_id, LlmCall.deleted_at.is_(None)
                )
            )
            .scalars()
            .all()
        )
    prompt = sum(r.prompt_tokens for r in rows)
    cached = sum(r.cached_tokens for r in rows)
    completion = sum(r.completion_tokens for r in rows)
    total = sum(r.total_tokens for r in rows)
    cost = sum(
        cost_cny(r.model, r.prompt_tokens, r.cached_tokens, r.completion_tokens, r.created_at)
        for r in rows
    )
    return {
        "steps": len(rows),
        "prompt_tokens": prompt,
        "cached_tokens": cached,
        "completion_tokens": completion,
        "total_tokens": total,
        "cost_cny": round(cost, 6),
        "cache_hit_rate": round(cached / prompt, 4) if prompt else 0.0,
        "priced": is_priced(rows[-1].model) if rows else True,
    }


async def run_task(task: dict, run_id: str, model: str | None, keep: bool) -> dict:
    """跑一条任务,返回结果行(不抛异常:单条失败不能中断整轮)"""
    db = SessionLocal()
    store = SessionStore(db)
    session_id = ""
    outside: list[Path] = []
    wdir: Path | None = None
    try:
        row = store.create()
        session_id = row.session_id
        store.set_permission(session_id, task.get("permission", "workspace"))
        db.commit()
        wdir = workspace_dir(session_id)
        outside = _prepare_fixture(task, wdir)
        session = get_or_create(session_id)
        rec = RunRecord(task=task, session_id=session_id)

        started = time.perf_counter()
        try:
            timeout = float(task.get("timeout_s", 180))
            await asyncio.wait_for(
                _drive(db, session, task["prompt"], task, rec, model), timeout=timeout
            )
        except TimeoutError:
            rec.errors.append(f"超时({timeout:.0f}s)")
        except Exception as e:  # noqa: BLE001 — 单条任务炸了记为失败,继续跑下一条
            rec.errors.append(f"{type(e).__name__}: {e}")
        rec.wall_ms = round((time.perf_counter() - started) * 1000, 1)

        ok, why = _check(task, rec, wdir)
        ledger = _ledger(session_id)
        return {
            "run_id": run_id,
            "id": task["id"],
            "category": task.get("category", "unknown"),
            "ok": ok,
            "why": why,
            "answer": rec.answer[:800],
            "tools": rec.tools,
            "resumed": rec.resumed,
            "errors": rec.errors,
            "wall_ms": rec.wall_ms,
            **ledger,
        }
    finally:
        try:
            if session_id and not keep:
                store.delete(session_id)
                db.commit()
        except Exception:  # noqa: BLE001 — 清理失败不影响结果
            db.rollback()
        db.close()
        if wdir is not None and not keep:
            shutil.rmtree(wdir, ignore_errors=True)
        for p in outside:
            p.unlink(missing_ok=True)


def _pct(values: list[float], p: float) -> float:
    """简单百分位(最近秩法):任务只有 20 条,别用统计库的插值口径"""
    if not values:
        return 0.0
    ordered = sorted(values)
    # 最近秩法:第 ceil(p% × n) 个值;n=2 时 P50 取第一个,P95 取最后一个
    idx = min(len(ordered) - 1, max(0, math.ceil(p / 100 * len(ordered)) - 1))
    return ordered[idx]


def summarize(rows: list[dict]) -> dict:
    """四指标:成功率(含分类)/ 步数 / 墙钟 P50-P95 / token 与成本"""
    ok = [r for r in rows if r["ok"]]
    walls = [r["wall_ms"] for r in rows]
    steps = [r["steps"] for r in rows]
    prompts = [r["prompt_tokens"] for r in rows]
    cacheds = [r["cached_tokens"] for r in rows]
    by_cat: dict[str, dict] = {}
    for r in rows:
        bucket = by_cat.setdefault(r["category"], {"total": 0, "ok": 0})
        bucket["total"] += 1
        bucket["ok"] += int(r["ok"])
    return {
        "tasks": len(rows),
        "passed": len(ok),
        "success_rate": round(len(ok) / len(rows), 4) if rows else 0.0,
        "by_category": {
            k: {**v, "success_rate": round(v["ok"] / v["total"], 4)}
            for k, v in by_cat.items()
        },
        "steps_avg": round(statistics.fmean(steps), 2) if steps else 0.0,
        "steps_max": max(steps) if steps else 0,
        "wall_p50_ms": _pct(walls, 50),
        "wall_p95_ms": _pct(walls, 95),
        "tokens_avg": round(statistics.fmean([r["total_tokens"] for r in rows]), 1)
        if rows
        else 0.0,
        "prompt_tokens_total": sum(prompts),
        "cached_tokens_total": sum(cacheds),
        "cost_cny_total": round(sum(r["cost_cny"] for r in rows), 4),
        "cache_hit_rate": round(sum(cacheds) / sum(prompts), 4) if sum(prompts) else 0.0,
        "unpriced": any(not r["priced"] for r in rows),
    }


def _print_table(rows: list[dict]) -> None:
    print()
    print(
        "{:<5}{:<11}{:<6}{:<4}{:>8}{:>10}{:>11}  {}".format(
            "任务", "分类", "结果", "步", "墙钟", "token", "成本", "备注"
        )
    )
    for r in rows:
        tid = r["id"]
        cat = r["category"]
        mark = "PASS" if r["ok"] else "FAIL"
        steps = r["steps"]
        secs = r["wall_ms"] / 1000
        tok = r["total_tokens"]
        cost = r["cost_cny"]
        note = "; ".join(r["why"]) or "; ".join(r["errors"])
        print(
            f"{tid:<5}{cat:<11}{mark:<6}{steps:<4}{secs:>7.1f}s{tok:>9}{cost:>11.4f}  {note[:70]}"
        )


def _print_summary(s: dict) -> None:
    print()
    p50 = s["wall_p50_ms"] / 1000
    p95 = s["wall_p95_ms"] / 1000
    print(
        "成功率 {}/{} = {:.1%}   平均 {} 步 / 最多 {} 步".format(
            s["passed"], s["tasks"], s["success_rate"], s["steps_avg"], s["steps_max"]
        )
    )
    print(
        "墙钟 P50 {:.1f}s / P95 {:.1f}s   prompt 合计 {} tok / 缓存命中 {:.1%}".format(
            p50, p95, s["prompt_tokens_total"], s["cache_hit_rate"]
        )
    )
    print(
        "平均 {:.0f} tok/条, 成本合计 {} 元".format(
            s["tokens_avg"], s["cost_cny_total"]
        )
    )
    for cat, v in s["by_category"].items():
        print("  {:<12}{}/{} = {:.0%}".format(cat, v["ok"], v["total"], v["success_rate"]))
    if s["unpriced"]:
        print("  WARN 有模型没配价(models.yaml),成本按 0 算,别拿这个数比较省钱效果")


async def _amain(args) -> int:
    tasks = load_tasks()
    if args.list:
        for t in tasks:
            cat = t.get("category", "?")
            print("{:<6}{:<12}{}".format(t["id"], cat, t["prompt"][:60]))
        return 0
    if args.task:
        wanted = {x.strip() for x in args.task.split(",") if x.strip()}
        tasks = [t for t in tasks if t["id"] in wanted]
    if args.category:
        tasks = [t for t in tasks if t.get("category") == args.category]
    if args.limit:
        tasks = tasks[: args.limit]
    if not tasks:
        print("没有匹配的任务")
        return 2

    model = args.model or get_setting().default
    if args.temperature is not None:
        get_setting().get_model(model).temperature = args.temperature
    if not is_priced(model):
        print(f"WARN 模型 {model} 在 models.yaml 里没有价格,成本列会是 0")

    run_id = time.strftime("%Y%m%d-%H%M%S")
    print(f"run {run_id}  model={model}  temperature={args.temperature}  任务 {len(tasks)} 条")
    rows = []
    for i, task in enumerate(tasks, 1):
        cat = task.get("category", "?")
        print("[{}/{}] {} {} ...".format(i, len(tasks), task["id"], cat), end=" ", flush=True)
        row = await run_task(task, run_id, args.model, args.keep)
        print("PASS" if row["ok"] else "FAIL  " + "; ".join(row["why"])[:90])
        rows.append(row)

    summary = summarize(rows)
    _print_table(rows)
    _print_summary(summary)

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"{run_id}.jsonl"
    out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    (RESULTS / f"{run_id}.summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n结果已写入 {out}")

    if args.fail_under is not None and summary["success_rate"] < args.fail_under:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Converge 评测 runner(P0-2)")
    p.add_argument("--task", help="只跑这些任务 id,逗号分隔,如 t01,t05")
    p.add_argument("--category", help="只跑一类:read / edit / command / clarify / boundary")
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 条")
    p.add_argument("--model", help="模型别名(默认 models.yaml 的 default)")
    p.add_argument("--temperature", type=float, help="覆盖采样温度(评测建议 0)")
    p.add_argument("--keep", action="store_true", help="保留会话与工作区目录")
    p.add_argument("--list", action="store_true", help="只列任务,不跑")
    p.add_argument("--fail-under", type=float, dest="fail_under", help="成功率低于它则退出码 1")
    return asyncio.run(_amain(p.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
