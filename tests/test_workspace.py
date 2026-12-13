# tests/test_workspace.py — 会话工作区:目录隔离、懒创建、路径解析、非法 sid
#
# 用户反馈的原始问题:web 端没有"打开的项目目录",agent 却直接改 Converge 源码。
# 这里的用例守住三件事:每个会话一个目录、目录只在自己根内、越界 sid 报错而不是写出去。
import pytest

from common.workspace import (
    is_inside,
    resolve_command_cwd,
    workspace_dir,
    workspace_root,
)
from config.setting import get_setting


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(get_setting(), 'workspace_root', str(tmp_path / 'ws'))
    return tmp_path / 'ws'


def test_workspace_dir_is_created_lazily_under_root(root):
    assert not (root / 's1').exists()
    d = workspace_dir('s1')
    assert d == (root / 's1').resolve() and d.is_dir()


def test_sessions_are_isolated(root):
    a, b = workspace_dir('a'), workspace_dir('b')
    assert a != b and not a.is_relative_to(b) and not b.is_relative_to(a)
    (a / 'note.txt').write_text('only-a', encoding='utf-8')
    assert not (b / 'note.txt').exists()


def test_workspace_root_reads_setting(root):
    assert workspace_root() == root


def test_is_inside_accepts_own_dir_and_rejects_sibling(root):
    d = workspace_dir('s1')
    assert is_inside(d / 'sub' / 'a.txt', 's1') is True
    assert is_inside(workspace_dir('s2') / 'a.txt', 's1') is False
    assert is_inside(root / 'a.txt', 's1') is False


@pytest.mark.parametrize('bad', ['../escape', '..'])
def test_escaping_session_id_is_rejected(root, bad):
    """session_id 只来自库,但兜一层:拼进 ../ 也不能把目录建到根外"""
    with pytest.raises(ValueError, match='非法的 session_id'):
        workspace_dir(bad)
    assert not (root.parent / 'escape').exists()


def test_nested_session_id_stays_inside_root(root):
    """'a/b' 不是逃逸(仍在根内),允许但要确认没有写到根外"""
    d = workspace_dir('a/b')
    assert d.is_relative_to(root.resolve())


def test_resolve_command_cwd_defaults_to_session_workspace(root):
    d = workspace_dir('s1')
    assert resolve_command_cwd(None, 's1') == d
    assert resolve_command_cwd('', 's1') == d
    assert resolve_command_cwd('.', 's1') == d
    assert resolve_command_cwd('sub', 's1') == (d / 'sub').resolve()


def test_resolve_command_cwd_keeps_absolute_path(root, tmp_path):
    """绝对路径原样返回,越界与否交给调用方按权限模式判(不在这里偷偷改写)"""
    outside = tmp_path / 'other'
    assert resolve_command_cwd(str(outside), 's1') == outside.resolve()