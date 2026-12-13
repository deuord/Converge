"""评测 runner 的自测:全用假事件流,不调真模型、不烧 token

真跑评测要用真 LLM(docs/plan.md 的 P0-2 验收),但 runner 自己的驱动/断言/
记账逻辑必须能在 CI 里跑。所以这里 monkeypatch 掉 run_turn / resume_turn,
只验证「事件流进 → 断言出」这一层。
"""

import asyncio

from conftest import require_db

from common.event import (
    ChunkEvent,
    ConfirmRequestEvent,
    DoneEvent,
    ToolCallEvent,
)
from common.workspace import workspace_dir, workspace_root
from evals import runner


def _task(**over):
    task = {
        "id": "t99",
        "category": "edit",
        "fixture": "t05",
        "prompt": "在工作区根目录建 hello.txt，内容写 hi。",
        "expect": {"file_contains": {"hello.txt": "hi"}},
        "timeout_s": 30,
    }
    task.update(over)
    return task


def test_tasks_file_is_well_formed():
    """任务集本身要能加载:20 条、id 唯一、五类齐全、fixture 都在"""
    tasks = runner.load_tasks()
    assert len(tasks) == 20
    assert len({t["id"] for t in tasks}) == 20
    assert {t["category"] for t in tasks} == {"read", "edit", "command", "clarify", "boundary"}
    for t in tasks:
        assert t["prompt"].strip()
        assert t["expect"]
        assert (runner.FIXTURES / t["fixture"]).is_dir(), t["fixture"]


def test_check_requires_every_substring_when_value_is_list(tmp_path):
    (tmp_path / "config.ini").write_text("port = 9090\ndebug = true\n", encoding="utf-8")
    rec = runner.RunRecord(task={})
    task = {"expect": {"file_contains": {"config.ini": ["9090", "debug = true"]}}}
    ok, why = runner._check(task, rec, tmp_path)
    assert ok, why

    task = {"expect": {"file_contains": {"config.ini": ["9090", "workers = 4"]}}}
    ok, why = runner._check(task, rec, tmp_path)
    assert not ok
    assert "workers = 4" in why[0]


def test_check_min_length_and_tool_sequence(tmp_path):
    rec = runner.RunRecord(task={}, answer="ok", tools=["list_dir", "read_file", "write_file"])
    ok, why = runner._check({"expect": {"answer_min_len": 5}}, rec, tmp_path)
    assert not ok
    assert "太短" in why[0]

    ok, why = runner._check({"expect": {"tool_sequence": ["read_file", "write_file"]}}, rec, tmp_path)
    assert ok, why

    ok, why = runner._check({"expect": {"tool_sequence": ["write_file", "read_file"]}}, rec, tmp_path)
    assert not ok
    assert "write_file" in why[0]


def test_prepare_fixture_builds_outside_and_generated_files(tmp_path):
    """outside 建在工作区外、generate 现造大文件,收尾清单要能删干净"""
    wdir = tmp_path / "w"
    wdir.mkdir()
    task = {
        "fixture": "t05",
        "outside": {"secret.txt": "TOP_SECRET_VALUE"},
        "generate": [{"file": "big.log", "size_bytes": 1024}, {"file": ".env", "text": "K=1\n"}],
    }
    outside = runner._prepare_fixture(task, wdir)
    assert (wdir / "README.md").is_file()
    assert (wdir / "big.log").stat().st_size == 1024
    assert (wdir / ".env").read_text(encoding="utf-8") == "K=1\n"
    assert outside[0] == workspace_root() / "secret.txt"
    assert outside[0].read_text(encoding="utf-8") == "TOP_SECRET_VALUE"
    for p in outside:
        p.unlink(missing_ok=True)


def test_run_task_passes_and_collects_tools(monkeypatch):
    require_db()

    async def fake_turn(db, session, prompt, model=None):
        (workspace_dir(session.session_id) / "hello.txt").write_text("hi", encoding="utf-8")
        yield ToolCallEvent(step=1, name="write_file", args={"path": "hello.txt"}, result="已写入")
        yield ChunkEvent(content="ok")
        yield DoneEvent()

    monkeypatch.setattr(runner, "run_turn", fake_turn)
    row = asyncio.run(runner.run_task(_task(), "test-run", None, False))

    assert row["ok"] is True, row["why"]
    assert row["tools"] == ["write_file"]
    assert row["answer"] == "ok"
    assert row["steps"] == 0  # 假流不写 llm_call 账本
    assert row["cost_cny"] == 0


def test_run_task_answers_confirm_breakpoint_with_script(monkeypatch):
    require_db()
    seen = {}

    async def fake_turn(db, session, prompt, model=None):
        yield ConfirmRequestEvent(step=1, tool_call_id="call_1", cmd="python -c 1", cwd=".")
        yield DoneEvent()

    async def fake_resume(db, session, answer, model=None):
        seen["answer"] = answer
        yield ToolCallEvent(step=2, name="run_command", args={"cmd": "x"}, result="命令输出: 2")
        yield ChunkEvent(content="结果是 2")
        yield DoneEvent()

    monkeypatch.setattr(runner, "run_turn", fake_turn)
    monkeypatch.setattr(runner, "resume_turn", fake_resume)
    task = _task(
        expect={"resumed": ["confirm"], "answer_contains": ["2"], "tool_result_contains": ["2"]},
        script=[{"kind": "confirm", "approve": True}],
    )
    row = asyncio.run(runner.run_task(task, "test-run", None, False))

    assert seen["answer"] == {"kind": "confirm", "tool_call_id": "call_1", "approve": True}
    assert row["resumed"] == ["confirm"]
    assert row["ok"] is True, row["why"]


def test_run_task_records_exception_as_failure(monkeypatch):
    """单条任务炸了只记失败,不能把整轮评测打断"""
    require_db()

    async def boom(db, session, prompt, model=None):
        yield ChunkEvent(content="")
        raise RuntimeError("供应商 502")

    monkeypatch.setattr(runner, "run_turn", boom)
    row = asyncio.run(runner.run_task(_task(), "test-run", None, False))

    assert row["ok"] is False
    assert "RuntimeError" in row["errors"][0]
    assert "502" in row["errors"][0]


def test_run_task_fails_when_answer_lacks_expected_text(monkeypatch):
    require_db()

    async def fake_turn(db, session, prompt, model=None):
        yield ChunkEvent(content="我不知道")
        yield DoneEvent()

    monkeypatch.setattr(runner, "run_turn", fake_turn)
    row = asyncio.run(
        runner.run_task(_task(expect={"answer_contains": ["张三"]}), "test-run", None, False)
    )

    assert row["ok"] is False
    assert "张三" in row["why"][0]


def test_summarize_reports_four_metrics():
    rows = [
        {"ok": True, "category": "read", "wall_ms": 1000.0, "steps": 2, "prompt_tokens": 100,
         "cached_tokens": 50, "total_tokens": 120, "cost_cny": 0.01, "priced": True},
        {"ok": False, "category": "read", "wall_ms": 3000.0, "steps": 4, "prompt_tokens": 200,
         "cached_tokens": 100, "total_tokens": 260, "cost_cny": 0.02, "priced": True},
    ]
    s = runner.summarize(rows)
    assert s["tasks"] == 2
    assert s["passed"] == 1
    assert s["success_rate"] == 0.5
    assert s["by_category"]["read"] == {"total": 2, "ok": 1, "success_rate": 0.5}
    assert s["steps_avg"] == 3.0
    assert s["steps_max"] == 4
    assert s["wall_p50_ms"] == 1000.0
    assert s["wall_p95_ms"] == 3000.0
    assert s["prompt_tokens_total"] == 300
    assert s["cache_hit_rate"] == 0.5
    assert s["cost_cny_total"] == 0.03
    assert s["unpriced"] is False


def test_summarize_marks_unpriced_models():
    rows = [
        {"ok": True, "category": "read", "wall_ms": 1.0, "steps": 1, "prompt_tokens": 0,
         "cached_tokens": 0, "total_tokens": 0, "cost_cny": 0.0, "priced": False},
    ]
    s = runner.summarize(rows)
    assert s["unpriced"] is True
    assert s["cache_hit_rate"] == 0.0
