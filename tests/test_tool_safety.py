# tests/test_tool_safety.py — 工具沙箱与工具调用缓冲的真逻辑测试(不需要 LLM/DB)
import pytest

from common.workspace import workspace_dir
from config.setting import get_setting
from tool.calls import ToolCallBufferError, buffer_tool_calls, parse_tool_calls
from tool.file import _safe_path

SID = "s1"


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    """沙箱根指向 tmp,返回**会话工作区** <root>/<sid>(工具第一次用时自建)"""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(get_setting(), "workspace_root", str(root))
    return workspace_dir(SID)


def test_safe_path_rejects_traversal(workspace, tmp_path):
    """相对/绝对越界路径必须拒绝——否则模型能读 ~/.ssh/id_rsa"""
    outside = workspace.parent / "outside.txt"
    outside.write_text("secret")
    with pytest.raises(ValueError, match="路径越界"):
        _safe_path("../outside.txt", SID)
    with pytest.raises(ValueError, match="路径越界"):
        _safe_path(str(tmp_path / "outside.txt"), SID)


def test_full_mode_allows_outside_but_still_blocks_sensitive(workspace):
    """完全权限是用户显式选择:放行区外路径,但敏感文件黑名单不因此失效"""
    outside = workspace.parent / "outside.txt"
    outside.write_text("x")
    assert _safe_path("../outside.txt", SID, "full") == outside
    (workspace / ".env").write_text("sk-real-secret")
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path(".env", SID, "full")


def test_safe_path_rejects_sensitive_files(workspace, monkeypatch):
    """.env / .git 命中黑名单,即使在根内也拒绝"""
    (workspace / ".env").write_text("MIMO_API_KEY=sk-real-secret")
    (workspace / ".git").mkdir()
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path(".env", SID)
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path(".git/config", SID)
    # 用环境变量覆写的自定义规则也生效
    monkeypatch.setattr(get_setting(), "sensitive_patterns", ["secret.txt"])
    (workspace / "secret.txt").write_text("nope")
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path("secret.txt", SID)


def test_safe_path_rejects_sensitive_files_case_insensitive(workspace):
    """大小写不敏感文件系统(默认 macOS)上 .ENV / CONFIG/MODELS.YAML 指向同一物理
    文件,但字符串匹配是大小写敏感的——不 casefold 就能绕过黑名单读到真 API key"""
    (workspace / ".ENV").write_text("sk-real-secret")
    (workspace / "CONFIG").mkdir()
    (workspace / "CONFIG" / "MODELS.YAML").write_text("api_key: sk-secret")
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path(".ENV", SID)
    with pytest.raises(ValueError, match="敏感文件"):
        _safe_path("CONFIG/MODELS.YAML", SID)


def test_safe_path_allows_normal_file(workspace):
    (workspace / "notes").mkdir()
    (workspace / "notes" / "a.md").write_text("ok")
    assert _safe_path("notes/a.md", SID) == workspace / "notes" / "a.md"


class _Delta:
    def __init__(self, index, id=None, name=None, arguments=None):
        self.index = index
        self.id = id
        self.function = type("F", (), {"name": name, "arguments": arguments})() if (name or arguments) else None


def test_buffer_rejects_duplicate_id_same_index():
    """同一 index 出现两个不同 id = 上游协议异常,必须报错而不是静默覆盖"""
    buf = {}
    buffer_tool_calls(buf, [_Delta(0, id="call_1", name="read_file", arguments='{"p":')])
    with pytest.raises(ToolCallBufferError, match="两个不同 id"):
        buffer_tool_calls(buf, [_Delta(0, id="call_2")])


def test_buffer_accumulates_fragments():
    """正常分片:arguments 逐片拼接,name/id 只在首片出现"""
    buf = {}
    buffer_tool_calls(buf, [_Delta(0, id="c1", name="read_file", arguments='{"path":')])
    buffer_tool_calls(buf, [_Delta(0, arguments='"a.md"}')])
    assert parse_tool_calls(buf) == [
        {"id": "c1", "name": "read_file", "arguments": {"path": "a.md"}}
    ]


def test_parse_rejects_incomplete_json():
    """截断时半截 JSON 必须抛 ToolCallBufferError,不能泄漏原始 JSONDecodeError"""
    buf = {0: {"id": "c1", "name": "write_file", "arguments": '{"path": "a", "content":'}}
    with pytest.raises(ToolCallBufferError, match="不是完整 JSON"):
        parse_tool_calls(buf)


def test_parse_rejects_missing_id_or_name():
    buf = {0: {"id": "", "name": "read_file", "arguments": "{}"}}
    with pytest.raises(ToolCallBufferError, match="缺少 id 或 name"):
        parse_tool_calls(buf)


def test_parse_empty_arguments_defaults_to_empty_dict():
    """部分供应商对无参工具发空串 arguments,应等价于 {} 而不是整轮 500"""
    buf = {0: {"id": "c1", "name": "list_recent_files", "arguments": ""}}
    assert parse_tool_calls(buf) == [
        {"id": "c1", "name": "list_recent_files", "arguments": {}}
    ]


def test_parse_rejects_non_object_arguments():
    """null / 数组传给 registry 的 {**arguments} 会 TypeError 被吞、白费一步,应明确报错"""
    for raw in ("null", "[]"):
        buf = {0: {"id": "c1", "name": "list_recent_files", "arguments": raw}}
        with pytest.raises(ToolCallBufferError, match="不是 JSON 对象"):
            parse_tool_calls(buf)


def test_parse_rejects_duplicate_id_across_indexes():
    """不同 index 共用同一 id → 下游两条同 tool_call_id 的 tool 消息 → 上游 400"""
    buf = {
        0: {"id": "dup", "name": "a", "arguments": "{}"},
        1: {"id": "dup", "name": "b", "arguments": "{}"},
    }
    with pytest.raises(ToolCallBufferError, match="重复"):
        parse_tool_calls(buf)
