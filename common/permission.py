# common/permission.py — 权限模式:把"一次工具调用"判成 放行 / 待确认 / 直接拒绝
"""四档权限,对应前端输入框的左下角下拉(2026-12-13 加):

- readonly  只读:文件工具只能读;命令只跑只读白名单,其余直接拒(不打扰用户)
- workspace 工作区可写:可写本会话工作区的文件;非白名单命令先问用户
- auto      自主审查:工作区内、且不在高危名单上的命令自动放行;越界/高危仍问
- full      完全权限:命令一律不问;文件路径不限(敏感文件仍然拦,见 tool/file.py)

为什么做成"模式"而不是给每个工具配开关:用户心智只有一档("我现在要让 agent 多大胆"),
拆成一堆布尔开关既难理解也难测;四个档位互斥、能一眼讲清。
auto 的静态规则定位是"减少打扰",不是安全边界——真正的隔离要靠容器(P2),注释写清,
免得以后把它当安全机制。
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from enum import Enum

ALLOW = "allow"
CONFIRM = "confirm"
DENY = "deny"


class PermissionMode(str, Enum):
    READONLY = "readonly"
    WORKSPACE = "workspace"
    AUTO = "auto"
    FULL = "full"

    @classmethod
    def parse(cls, value: str | None) -> PermissionMode:
        """库/请求里存的是字符串。非法值回落到 workspace:它是"能用但不失控"的中间档,
        比回落到 full(危险)和 readonly(把 agent 废掉)都合理"""
        try:
            return cls(value or cls.WORKSPACE.value)
        except ValueError:
            return cls.WORKSPACE


@dataclass(frozen=True)
class Decision:
    action: str  # ALLOW / CONFIRM / DENY
    reason: str = ""  # DENY 时回灌给模型看的原因(模型据此改做法,不是给用户弹窗)


# 只读工具:任何模式都放行(list_dir 结构化列目录、read_file 有大小上限)
READ_TOOLS = frozenset({"read_file", "list_dir", "list_recent_files"})
# 写工具:只读模式直接拒,其余模式放行(路径边界由 tool/file.py 的 _safe_path 管)
WRITE_TOOLS = frozenset({"write_file", "edit_file"})
# 不改变文件系统的工具:任何时候都能用,否则只读模式下模型连问题都问不出来
ALWAYS_ALLOWED = frozenset({"ask_user"})

# ---- 只读命令白名单(从 tool/command.py 挪来):定位是"减少打扰",不是安全边界 ----
# 只放行"单条简单只读命令",任何复合结构/元字符/拿不准的一律不批
_READONLY_CMDS = frozenset({
    "ls", "pwd", "cat", "head", "tail", "grep", "rg", "find", "wc", "stat", "file",
    "which", "whereis", "echo", "date", "whoami", "hostname", "tree", "du", "df",
    "ps", "uptime", "uname",
    # Windows 下的等价只读命令:模型在 cmd 里天然会写 type / dir / findstr,
    # 不认它们就会把「读一个文件」变成一次无谓的确认弹窗(2026-12-13 评测 t10 实测)
    "type", "dir", "findstr", "where", "ver",
})
# git 只放只读子命令(push/commit/checkout/reset 等写操作不在内)
_READONLY_GIT_SUBCMDS = frozenset({"status", "log", "diff", "show", "blame", "ls-files"})
# find 带这些参数能执行命令或写盘,不能放行
_FIND_FORBIDDEN_OPTS = frozenset({
    "-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fls", "-fls0",
})
# 出现即拒的 shell 元字符:命令连接/管道/重定向/命令替换/子 shell/换行。
# 引号内出现也拒(如 echo "a;b")——保守误伤可接受,漏判不可接受
_FORBIDDEN_CHARS = frozenset(";|&<>`$()\n\r")

# ---- auto 模式的高危名单:命中就退回"问用户",不自动放行 ----
# 思路不是穷举危险命令,而是让"日常开发里常见的写/构建/测试命令"(python、pytest、mkdir、
# mv、cp、git add/commit)不用问,把确认留给真正可能伤到系统的:提权、删除、装包、
# 联网下载、进程/服务管理。仍然只是启发式:模型能绕过,所以只用于减少打扰
_HIGH_RISK_TOKENS = frozenset({
    "sudo", "su", "doas", "rm", "rmdir", "dd", "mkfs", "shutdown", "reboot", "halt",
    "poweroff", "chmod", "chown", "chgrp", "kill", "pkill", "killall", "taskkill",
    "reg", "sc", "crontab", "systemctl", "service", "mount", "umount", "fdisk", "parted",
    "iptables", "curl", "wget", "ssh", "scp", "rsync", "pip", "pip3", "uv", "npm", "pnpm",
    "yarn", "apt", "apt-get", "brew", "winget", "choco", "npx", "powershell", "pwsh",
})
_HIGH_RISK_SUBSTRINGS = ("git push", "git reset", "git checkout", "git clean", "git rebase")


def _program_name(token: str) -> str:
    """取程序名:绝对路径只看 basename 并去掉 .exe("C:/.../ls.exe" → "ls")

    为什么只归一绝对路径:相对路径("./ls"、"ls.exe")可以指向工作区里现造的文件,
    归一成 "ls" 会把「模型自己写的可执行文件」当成系统命令放行。
    """
    norm = token.replace("\\", "/")
    absolute = norm.startswith("/") or (len(norm) > 2 and norm[1] == ":")
    if not absolute:
        return norm.lower()
    name = norm.rsplit("/", 1)[-1]
    if name.lower().endswith(".exe"):
        name = name[: -len(".exe")]
    return name.lower()


def is_auto_approved(cmd: str) -> bool:
    """判断命令是否属于可免确认的"单条简单只读命令";拿不准一律返回 False(要确认)

    不用 startswith 前缀匹配(`ls;rm` 会绕过),而是:先拒元字符 → shlex 严格分词 → 程序名精确匹配
    """
    if not cmd or any(ch in cmd for ch in _FORBIDDEN_CHARS):
        return False
    try:
        # 先把反斜杠统一成 /:shlex 的 posix 模式把 \ 当转义符,C:\Windows\x.exe 会被
        # 吃成 C:Windowsx.exe,白名单就永远认不出 Windows 的绝对路径
        tokens = shlex.split(cmd.replace("\\", "/"))  # 引号未闭合会抛 ValueError → 拿不准,要确认
    except ValueError:
        return False
    if not tokens:
        return False
    prog = _program_name(tokens[0])
    if prog == "git":
        return len(tokens) >= 2 and tokens[1] in _READONLY_GIT_SUBCMDS
    if prog not in _READONLY_CMDS:
        return False
    return not (prog == "find" and any(t in _FIND_FORBIDDEN_OPTS for t in tokens))


def is_high_risk(cmd: str) -> bool:
    """auto 模式的启发式高危判断:命中一条就交还给用户确认(宁严勿宽)"""
    lowered = cmd.lower()
    if any(s in lowered for s in _HIGH_RISK_SUBSTRINGS):
        return True
    try:
        tokens = shlex.split(cmd)
    except ValueError:  # 引号都不闭合,不自动放行
        return True
    return any(t.lower() in _HIGH_RISK_TOKENS for t in tokens)


def decide(mode: PermissionMode, tool: str, args: dict, *, cwd_inside: bool = True) -> Decision:
    """一次工具调用的裁决:ALLOW 直接跑 / CONFIRM 落断点等用户 / DENY 直接拒

    cwd_inside:run_command 的 cwd 是否在本会话工作区内;auto 模式靠它决定能否放行
    (工作区外的命令哪怕看着无害也要问,因为可能改到用户真实项目的文件)
    """
    if tool in ALWAYS_ALLOWED or tool in READ_TOOLS:
        return Decision(ALLOW)
    if tool in WRITE_TOOLS:
        if mode is PermissionMode.READONLY:
            return Decision(
                DENY, "当前是只读模式,写文件被拒绝。要改文件请让用户把权限切到「工作区可写」"
            )
        return Decision(ALLOW)
    if tool == "run_command":
        cmd = str(args.get("cmd", ""))
        if is_auto_approved(cmd):
            return Decision(ALLOW)
        if mode is PermissionMode.READONLY:
            return Decision(
                DENY, "当前是只读模式,只放行只读命令(ls/cat/grep/git status 等)"
            )
        if mode is PermissionMode.FULL:
            return Decision(ALLOW)
        if mode is PermissionMode.AUTO and cwd_inside and not is_high_risk(cmd):
            return Decision(ALLOW)
        return Decision(CONFIRM)
    # 未来新增的工具默认放行:边界收紧写在工具自己身上(read_file 的大小、_safe_path 的路径)
    return Decision(ALLOW)
