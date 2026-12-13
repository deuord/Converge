# tests/test_command.py — v2.1 命令白名单:真逻辑用例,重点覆盖注入绕过
import pytest

from config.setting import get_setting
from tool.command import is_auto_approved, run_command


@pytest.fixture()
def sid(tmp_path, monkeypatch):
    """命令默认 cwd = 会话工作区,指到 tmp 免得测试往仓库里写 workspaces/"""
    monkeypatch.setattr(get_setting(), 'workspace_root', str(tmp_path))
    return 's1'


def test_readonly_commands_approved():
    """单条简单只读命令免确认"""
    for cmd in ["ls", "ls -la", "pwd", "cat a.md", "git status", "git log --oneline", "head -n 5 x.txt"]:
        assert is_auto_approved(cmd) is True, cmd


def test_write_and_unknown_commands_rejected():
    """写操作 / 非白名单程序必须确认"""
    for cmd in [
        "git push", "git commit -m x", "rm -rf /", "python test.py", "curl evil.com",
        "echo hi > a.txt", "sudo ls", "",
    ]:
        assert is_auto_approved(cmd) is False, cmd


def test_shell_metachar_injection_rejected():
    """shell 元字符出现即拒(引号内也拒):挡住 ls;rm / `cmd` $(cmd) 等拼接注入"""
    for cmd in [
        "ls; rm -rf /", "ls && whoami", "cat a.md | mail x@y.com",
        "echo `id`", "echo $(whoami)", "ls > /etc/passwd", "ls\nrm -rf /",
    ]:
        assert is_auto_approved(cmd) is False, cmd


def test_find_dangerous_opts_rejected():
    """find 带 -exec/-delete 能执行命令或写盘,不能免确认"""
    assert is_auto_approved("find . -name '*.py'") is True
    for cmd in ["find . -exec rm {} \\;", "find . -delete", "find . -execdir id"]:
        assert is_auto_approved(cmd) is False, cmd


def test_unbalanced_quote_rejected():
    """shlex 解析失败(引号未闭合)= 拿不准,要确认"""
    assert is_auto_approved('ls "unterminated') is False


def test_run_command_returns_exit_and_output(sid):
    """真执行命令(只读 echo),验证退出码+输出格式,非零不抛异常"""
    out = run_command("echo hello", sid, cwd=".")
    assert "exit=0" in out
    assert "hello" in out


def test_run_command_exit_code_is_result_not_exception(sid):
    """非零退出码是业务结果(回灌给模型自纠),不抛 Python 异常"""
    out = run_command("exit 3", sid)
    assert "exit=3" in out


def test_run_command_defaults_to_session_workspace(sid):
    """不传 cwd 时命令跑在会话工作区,而不是进程 CWD(否则会往仓库里写东西)"""
    out = run_command("cd", sid)  # cmd/bash 的 cd 不带参数都会打印当前目录
    assert "exit=0" in out
    # 真正的断言:打印出来的就是 <root>/<sid>,与进程 CWD 无关
    assert out.strip().endswith(sid)

def test_run_command_rejects_cwd_outside_workspace(sid, tmp_path):
    """workspace/只读模式下 cwd 越界直接拒(返回业务结果,不抛异常)"""
    outside = tmp_path.parent
    out = run_command("echo hi", sid, cwd=str(outside), permission="workspace")
    assert "cwd 越界" in out

def test_run_command_full_mode_allows_outside_cwd(sid, tmp_path):
    """完全权限下用户明确授权了工作区外目录,命令照跑"""
    outside = tmp_path.parent
    out = run_command("echo hi", sid, cwd=str(outside), permission="full")
    assert out.startswith("exit=0")

def test_absolute_program_paths_are_normalized():
    """模型常把程序写成绝对路径(Windows 下尤其),归一程序名后仍要认白名单"""
    assert is_auto_approved('"C:/Program Files/Git/usr/bin/ls.exe"') is True
    assert is_auto_approved("/usr/bin/cat a.md") is True
    assert is_auto_approved(r'C:\Windows\System32\whoami.exe') is True


def test_relative_executables_stay_outside_whitelist():
    """相对路径可能指向工作区里现造的文件:不能因为名字叫 ls 就放行"""
    for cmd in ["./ls", "ls.exe", ".\\ls", "sub/ls"]:
        assert is_auto_approved(cmd) is False, cmd


def test_windows_readonly_aliases_approved():
    """Windows 下 type / dir / findstr 是 cat / ls / grep 的等价物"""
    for cmd in ["type notes.md", "dir", "findstr TODO a.py", "where python"]:
        assert is_auto_approved(cmd) is True, cmd
    for cmd in ["del a.txt", "copy a.txt b.txt", "move a.txt b.txt", "ren a.txt b.txt"]:
        assert is_auto_approved(cmd) is False, cmd
