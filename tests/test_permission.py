# tests/test_permission.py — 四档权限的裁决矩阵(纯逻辑,不连库/不连 LLM)
#
# 这里的契约:decide 只回答"这一次工具调用该放行/该问/该拒",不做路径检查
# (路径边界在 tool/file.py::_safe_path)。所以用真 PermissionMode 枚举,不用字符串——
# decide 内部是 `mode is PermissionMode.X` 的身份比较,传字符串会静默落进 CONFIRM。
import pytest

from common.permission import (
    ALLOW,
    CONFIRM,
    DENY,
    PermissionMode,
    decide,
    is_auto_approved,
    is_high_risk,
)


@pytest.mark.parametrize(
    'mode',
    [PermissionMode.READONLY, PermissionMode.WORKSPACE, PermissionMode.AUTO, PermissionMode.FULL],
)
def test_read_tools_allowed_in_every_mode(mode):
    """只读工具任何模式都放行:只读模式也得能看文件回答问题"""
    for tool in ('read_file', 'list_dir', 'list_recent_files'):
        assert decide(mode, tool, {'path': '.'}).action == ALLOW
    assert decide(mode, 'ask_user', {'question': '?'}).action == ALLOW


def test_readonly_rejects_writes_with_actionable_reason():
    """拒绝不是沉默失败:reason 会被回灌给模型,得告诉它该怎么让用户配合"""
    for tool in ('write_file', 'edit_file'):
        d = decide(PermissionMode.READONLY, tool, {'path': 'a.txt'})
        assert d.action == DENY
        assert '只读' in d.reason


@pytest.mark.parametrize(
    'mode', [PermissionMode.WORKSPACE, PermissionMode.AUTO, PermissionMode.FULL]
)
def test_writes_allowed_outside_readonly(mode):
    assert decide(mode, 'write_file', {'path': 'a.txt'}).action == ALLOW


def test_whitelisted_command_allowed_even_in_readonly():
    """只读模式不等于把命令关掉:ls/cat/git status 这类照样能跑"""
    for cmd in ('ls -la', 'cat notes.md', 'git status'):
        assert decide(PermissionMode.READONLY, 'run_command', {'cmd': cmd}).action == ALLOW


def test_readonly_denies_non_whitelisted_command():
    d = decide(PermissionMode.READONLY, 'run_command', {'cmd': 'python train.py'})
    assert d.action == DENY
    assert '只读命令' in d.reason


def test_workspace_mode_asks_for_non_whitelisted_command():
    """默认档:不在白名单就落断点问用户,不擅自执行"""
    assert decide(PermissionMode.WORKSPACE, 'run_command', {'cmd': 'python train.py'}).action == CONFIRM
    assert decide(PermissionMode.WORKSPACE, 'run_command', {'cmd': 'git commit -m x'}).action == CONFIRM


def test_auto_mode_allows_ordinary_dev_commands_inside_workspace():
    """auto 的价值就是这些日常命令不再弹窗"""
    for cmd in ('mkdir out', 'mv a.txt b.txt', 'python -V', 'pytest -q', 'git add -A'):
        assert decide(PermissionMode.AUTO, 'run_command', {'cmd': cmd}, cwd_inside=True).action == ALLOW, cmd


def test_auto_mode_still_asks_for_high_risk_or_outside_cwd():
    for cmd in ('rm -rf build', 'pip install requests', 'curl http://x', 'git push'):
        assert decide(PermissionMode.AUTO, 'run_command', {'cmd': cmd}, cwd_inside=True).action == CONFIRM, cmd
    # 越界 cwd:哪怕命令本身无害也要问——可能改到用户真实项目的文件
    assert decide(PermissionMode.AUTO, 'run_command', {'cmd': 'python a.py'}, cwd_inside=False).action == CONFIRM


def test_full_mode_never_asks():
    """完全权限是用户显式选的;敏感文件仍由 _safe_path 拦,不靠这里"""
    for cmd in ('rm -rf /tmp/x', 'npm install', 'sudo ls'):
        assert decide(PermissionMode.FULL, 'run_command', {'cmd': cmd}).action == ALLOW, cmd
    assert decide(PermissionMode.FULL, 'run_command', {'cmd': 'x'}, cwd_inside=False).action == ALLOW


def test_parse_falls_back_to_workspace_on_garbage():
    """库里/请求里可能是 None 或旧版本留下的脏字符串,不能因此落到 full"""
    assert PermissionMode.parse(None) is PermissionMode.WORKSPACE
    assert PermissionMode.parse('') is PermissionMode.WORKSPACE
    assert PermissionMode.parse('yolo') is PermissionMode.WORKSPACE
    assert PermissionMode.parse('full') is PermissionMode.FULL


def test_unknown_tool_defaults_to_allow():
    """未来新增的工具若不登记,按放行处理;边界收紧写在工具自身(保持向后兼容)"""
    assert decide(PermissionMode.READONLY, 'some_new_tool', {}).action == ALLOW


def test_high_risk_tokens_and_whitelist_regression():
    assert is_auto_approved('ls -la') and not is_high_risk('ls -la')
    assert is_high_risk('git push origin main')
    assert is_high_risk('sudo cat /etc/shadow')
    assert is_high_risk('git status && rm -rf /')  # 元字符 → 不自动放行