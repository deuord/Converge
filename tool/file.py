from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from common.permission import PermissionMode
from common.workspace import workspace_dir
from config.setting import get_setting
from store.model import RecentFile
from tool.registry import ToolRegistry


def _safe_path(path: str, session_id: str, permission: str = "workspace") -> Path:
    """把模型给的路径收敛到**本会话工作区**之内,越界按权限模式处置。

    为什么必须做:模型(或被提示词注入劫持的模型)可以传任意路径,没有校验就能
    读写 ~/.ssh/id_rsa、../../.env 这类文件。相对路径先按 workspace 根解析(而不是
    按进程 CWD,否则 CWD 一变沙箱就跟着跑)。

    用 resolve() 是因为要先展开 .. 和符号链接再判断——只看字面路径的话,workspace
    内一个指向 /etc 的软链就能绕过去。is_relative_to 比 str.startswith 稳
    (前缀相同但不同目录,比如 /a/workspace-evil,不会被误判为在根内)。

    根是**会话工作区** <workspace_root>/<session_id>/ 而不是仓库根:web 端没有
    "用户打开的项目目录",agent 的产出该落在自己的会话目录里(否则直接写进 Converge
    源码,仓库根冒出过 w.py)。只有 full 模式放行工作区外的绝对路径——那是用户明确
    选了"完全权限"的结果,不是默认行为。
    """
    root = workspace_dir(session_id)
    raw = Path(path)
    target = (raw if raw.is_absolute() else root / raw).resolve()
    inside = target.is_relative_to(root)
    if not inside and permission != PermissionMode.FULL.value:
        raise ValueError(
            f"路径越界:{path} 不在本会话工作区 {root} 之内。"
            "当前权限模式只允许工作区内路径;要访问工作区外,先让用户把权限切到「完全权限」"
        )
    # 敏感文件二次拦截:即使路径在根内,.env(真实 API key)、.git/、config/models.yaml
    # 也不许碰。否则提示词注入一句 read_file(".env") 就把密钥塞进 LLM 上下文和 SSE 帧。
    # 按"相对根的路径"匹配,避免误伤名字里恰好含 .env 的普通文件。
    rel = target.relative_to(root).as_posix() if inside else target.as_posix()
    # 双侧 casefold:macOS 默认文件系统大小写不敏感,.ENV / CONFIG/MODELS.YAML
    # 与 .env / config/models.yaml 是同一个物理文件,却能在大小写敏感的字符串
    # 匹配下绕过黑名单(实测 blocked=False 且文件存在)。Linux 生产无此问题,
    # 但开发者常在 Mac 上跑,统一按大小写无关匹配最稳。
    folded_rel = rel.casefold()
    for pattern in get_setting().sensitive_patterns:
        pat = pattern.rstrip("/").casefold()
        if inside:
            hit = folded_rel == pat or folded_rel.startswith(pat + "/")
        else:
            # 工作区外(full 模式)按整条路径与路径分段匹配:防止
            # read_file("C:/Users/me/.ssh/id_rsa") 这种按文件名就命中的写法
            hit = (
                folded_rel == pat
                or folded_rel.endswith("/" + pat)
                or ("/" + pat + "/") in ("/" + folded_rel + "/")
            )
        if hit:
            raise ValueError(f"敏感文件拒绝访问:{path} 命中保护规则 {pattern!r}")
    return target


def _record(db:DBSession,session_id:str,op:str,path:Path) -> None:
    db.add(RecentFile(
        session_id=session_id,
        op=op,
        path=str(path),
        accessed_at=datetime.now(UTC),
    ))
    db.flush()


def read_file(
    path: str, db: DBSession, session_id: str, permission: str = "workspace"
) -> str:
    p = _safe_path(path, session_id, permission)
    # 先看大小再读:超限直接拒绝,不然一个 2GB 日志会同时撑爆内存和 LLM 上下文
    size = p.stat().st_size
    limit = get_setting().max_read_bytes
    if size > limit:
        raise ValueError(f"文件过大:{path} 有 {size} 字节,超过上限 {limit} 字节,拒绝读取")
    text = p.read_text(encoding="utf-8")
    _record(db, session_id, "read", p)
    return text


def _check_write_size(text: str, path: str) -> None:
    """写盘前的大小校验:字符数 × 4 是 UTF-8 最坏字节数,超限拒绝。

    为什么必须做:write_file 原来无上限,模型能一次写 100MB 把磁盘撑爆;
    edit_file 更隐蔽——整文件 read_text() 全量读入,2GB 日志直接撑爆内存,
    完全绕过 read_file 的 max_read_bytes。三者统一用同一上限。
    """
    limit = get_setting().max_read_bytes
    if len(text.encode("utf-8")) > limit:
        raise ValueError(f"内容过大:{path} 写入后超过上限 {limit} 字节,拒绝")


def write_file(
    path: str, content: str, db: DBSession, session_id: str, permission: str = "workspace"
) -> str:
    p = _safe_path(path, session_id, permission)
    _check_write_size(content, path)
    p.parent.mkdir(parents=True,exist_ok=True) # 父目录不存在自动建,模型没有 mkdir 工具,不建会卡住
    p.write_text(content,encoding="utf-8")
    _record(db, session_id, "write", p)
    return f"已写入文件{path},共{len(content)}个字符"

def edit_file(
    path: str,
    old_str: str,
    new_str: str,
    db: DBSession,
    session_id: str,
    permission: str = "workspace",
) -> str:
    if not old_str:
        raise ValueError("old_str 不能为空,否则替换位置不明确")
    p = _safe_path(path, session_id, permission)
    # 先看文件大小再读:和 read_file 同一道防护,别让 2GB 文件绕过上限
    size = p.stat().st_size
    if size > get_setting().max_read_bytes:
        raise ValueError(f"文件过大:{path} 有 {size} 字节,超过上限,拒绝编辑")
    text = p.read_text(encoding="utf-8")
    _check_write_size(text.replace(old_str, new_str, 1), path)
    n = text.count(old_str)
    if n == 0:
        raise ValueError(f"old_str在{path}里找不到、无法替换")
    if n > 1:
        raise ValueError(f"old_str在{path}里有多个匹配项,请多带几个字进行匹配")
    p.write_text(text.replace(old_str,new_str,1),encoding="utf-8")
    _record(db, session_id, "edit", p)
    return f"已替换文件{path}里的目标文本（1处）"

def list_recent_files(db:DBSession,session_id:str,limit:int = 20)->str:
     # 上界必须设:模型传 limit=1000000 会把一百万行拉进内存再塞进上下文
     rows = db.execute(
        select(RecentFile)
        .where(RecentFile.session_id == session_id)
        .order_by(RecentFile.accessed_at.desc())
         .limit(min(max(1, limit), 200))
     ).scalars().all()
     if not rows:
        return "暂无最近访问记录"
     lines = [
        f"{i+1}. [{r.op}] {r.path}  ({r.accessed_at.strftime('%Y-%m-%d %H:%M:%S')})"
        for i, r in enumerate(rows)
     ]
     return f"最近访问（{len(rows)} 条,最新在前）:\n" + "\n".join(lines)


def list_dir(session_id: str, path: str = ".", permission: str = "workspace") -> str:
    # 只读列目录:结构化、不经过 shell,所以 runner 不拦截、无需用户确认
    # (run_command 跑 ls 仍每次确认;引导模型看目录用本工具,见 plan 2.2 / ADR-0004 边界1)
    p = _safe_path(path, session_id, permission)
    if not p.exists():
        return f"路径不存在:{path}"
    if not p.is_dir():
        return f"不是目录:{path}"
    entries = sorted(p.iterdir(), key=lambda x:(not x.is_dir(), x.name.lower()))  # 子目录排在前
    names = [(e.name + "/") if e.is_dir() else e.name for e in entries]
    head = f"{path}（共{len(names)}项,目录在前）"
    if len(names) > 200:  # node_modules 这类可能几千项,截断防爆上下文
        return head + ":\n" + "\n".join(names[:200]) + f"\n...(共{len(names)}项,只显示前200)"
    return head + ":\n" + "\n".join(names)

def register(registry:ToolRegistry)->None:
    registry.register(
        name="read_file",
        description="读取一个文本文件，返回文件完整内容",
        parameters={
            "type":"object",
            "properties":{
                "path":{
                    "type":"string",
                    "description":"文件路径;相对路径按本会话工作区解析,绝对路径仅完全权限模式可用",
                }
            },
            "required":["path"],
        },
        handler=read_file,
    )
    registry.register(
        name="write_file",
        description="创建或覆盖写入一个 UTF-8 文本文件,父目录不存在会自动创建",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径;相对路径按本会话工作区解析",
                },
                "content": {
                    "type": "string",
                    "description": "文件的完整内容,会整体覆盖原文件",
                },
            },
            "required": ["path", "content"],
        },
        handler=write_file,
    )
    registry.register(
        name="edit_file",
        description="在文件里做一次精确字符串替换:old_str 必须在文件中唯一出现,整段换 new_str。局部小改动用它,大改用 write_file",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径;相对路径按本会话工作区解析",
                },
                "old_str": {
                    "type": "string",
                    "description": "要被替换的原文,必须在文件里唯一出现",
                },
                "new_str": {
                    "type": "string",
                    "description": "替换成的新文本",
                },
            },
            "required": ["path", "old_str", "new_str"],
        },
        handler=edit_file,
    )
    registry.register(
        name="list_recent_files",
        description="列出最近被读取/写入/编辑过的文件(按访问时间倒序,最新在前),用于回顾动过哪些文件",
        parameters={
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "返回条数,默认 20",
                },
            },
        },
        handler=list_recent_files,
    )
    registry.register(
        name="list_dir",
        description="列出一个目录下的文件和子目录(子目录名以 / 结尾、排在前面),只读、无需用户确认。查看目录结构时优先用本工具,不要用 run_command 执行 ls/dir/find——走 run_command 的命令每次都要用户确认",
        parameters={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "目录路径,默认会话工作区根;相对路径按工作区解析",
                },
            },
        },
        handler=list_dir,
    )