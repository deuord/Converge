# Converge 踩坑记录

> 复刻 ConvergeAll/Converge 过程中遇到的**纯技术坑**。每条按「现状 / 原因 / 后果 / 解法」四段记录，报错原文尽量保留，方便按错误关键字搜索定位。
>
> 按遇到顺序编号。定位问题时用编辑器搜索报错关键字（如 `NoSuchModuleError`、`无效的类型实参`）直接跳到对应条目。

---

## 01. `uv python pin` 与 `pyproject.toml` 的 `requires-python` 冲突

**现状**：执行 `uv python pin 3.12` 报错：

```
error: The requested Python version `3.12` is incompatible with the project `requires-python` value of `>=3.14`.
```

**原因**：`pyproject.toml` 里 `requires-python = ">=3.14"` 是"宪法"，`.python-version` 和 `.venv` 都必须服从它。pin 3.12 之前没先改这个文件。

**后果**：环境版本根本锁不上，后续 `uv sync` 会一直用 3.14，与参考项目（3.12）不一致，可能出现 wheel 不兼容。

**解法**：**先改 `pyproject.toml`** 为 `requires-python = ">=3.12"`，再依次 `uv python pin 3.12`、`uv venv --python 3.12`、`uv sync`。顺序不能反。

---

## 02. `uv add` 把标准库函数/内置模块当成第三方包

**现状**：执行 `uv add select` 报：

```
error: No solution found when resolving dependencies:
Because there are no versions of select...
hint: The module `select` is included in the Python standard library and usually should not be added as a dependency
```

`pyproject.toml` 一度堆进 `select`、`datetime`、`base`、`logging`、`uuid`、`apperror`、`paginate` 等垃圾依赖。

**原因**：`select` 是 `sqlalchemy.select` 函数，`datetime`/`logging`/`uuid` 是标准库模块——它们都不是 PyPI 上要独立安装的包（PyPI 上恰有同名的 `datetime`、`logging`，是无关的东西）。

**后果**：依赖污染，`uv.lock` 里塞进错误包，轻则解析失败，重则装上的同名包覆盖标准库导致 import 行为诡异。

**解法**：`uv remove datetime base logging uuid apperror paginate`。规则：**`uv add` 只加独立第三方包**；标准库模块、已装库里的函数都只写 `import`，不加依赖。判断法：写 `import X` 能直接用就别 `uv add`。

---

## 03. `python-dotenv` 装错成 `load-dotenv`，且配置文件名拼错

**现状**：从 `load-dotenv` 包 `import load_dotenv` 后调用报：

```
TypeError: 'module' object is not callable. Did you mean: 'load_dotenv.load_dotenv(...)'?
```

同时文件名是 `config/setting.py`、`config/model.yaml`、`.env.exaple`，导致 `ModuleNotFoundError: No module named 'config.settings'`。

**原因**：① 真正提供 `from dotenv import load_dotenv` 的包叫 `python-dotenv`，`load-dotenv` 是另一个东西；② 文件名手误拼错。

**后果**：配置层完全跑不起来；即便包对了，文件名不一致也会让 import 失败。

**解法**：`uv remove load-dotenv path` → `uv add python-dotenv` → 代码写 `from dotenv import load_dotenv`；文件名统一为 `models.yaml`、`.env.example`（`setting.py` 保留单数是我们主动的选择，只要 import 一致即可）。`path` 也是垃圾依赖（`from pathlib import Path` 是标准库，无需安装）。

---

## 04. `create_engine` 多套一层括号 → `SyntaxError`

**现状**：

```python
engine = create_engine((get_setting().database_url, pool_pre_ping=True))
```

报错：

```
SyntaxError: invalid syntax. Maybe you meant '==' or ':=' instead of '='?
```

**原因**：外层多了一对括号，把 URL 和 `pool_pre_ping=True` 包成了元组，关键字参数不能出现在元组里。

**后果**：`store/db.py` 连 import 都过不了。

**解法**：去掉多余括号：`create_engine(get_setting().database_url, pool_pre_ping=True)`。

---

## 05. `Mapped` 列用等号赋值 + 把列参数塞进 `DateTime()`

**现状**：

```python
created_at = Mapped[datetime] = mapped_column(DateTime(timezone=True, nullable=False, default=_utcnow, comment="创建时间"))
```

报两类错：

```
TypeError: DateTime.__init__() got an unexpected keyword argument 'nullable'
TypeError: 'type' object does not support item assignment
```

**原因**：① SQLAlchemy 2.x 的注解列必须用**冒号** `created_at: Mapped[datetime] = ...`，用等号是链式赋值，会把 `Mapped[datetime]` 当赋值目标；② `nullable`/`default`/`comment` 是 `mapped_column()` 的参数，不是 `DateTime()` 的参数。

**后果**：模型类定义时就抛异常，整个 ORM 层无法加载。

**解法**：

```python
created_at: Mapped[datetime] = mapped_column(
    DateTime(timezone=True), nullable=False, default=_utcnow, comment="创建时间,UTC"
)
```

`nullable` 其实可由 `Mapped[datetime]`（非 Optional）自动推断为 False。

---

## 06. `default=datetime.now(UTC)` 传的是值而非可调用 → 所有行同一时间戳

**现状**：用 `default=datetime.now(UTC)`（带括号，立即求值）建多行，所有行的 `created_at` 完全相同（实测 id=1、id=2 都是 `05:48:54.364345`）。

**原因**：SQLAlchemy 的 `default`/`onupdate` 需要**可调用对象**；`datetime.now(UTC)` 在类定义时就算出一个固定 datetime，之后每行都填这个冻结值。

**后果**：所有记录的时间戳一样，审计信息失真，且很难排查。

**解法**：传函数本身 `default=_utcnow`，其中 `def _utcnow() -> datetime: return datetime.now(UTC)`。用 `lambda: datetime.now(UTC)` 也行，但具名函数能集中说明、便于测试时 monkeypatch、只改一处。另：不要用已废弃的 `datetime.utcnow()`（生成 naive 时间，与 `DateTime(timezone=True)` 不匹配）。

---

## 07. zsh 行内 `#` 注释被当成命令行参数

**现状**：执行

```bash
uv run alembic revision --autogenerate -m "init"   # 生成脚本
```

报：

```
alembic: error: unrecognized arguments: # 生成脚本
```

**原因**：macOS 默认 zsh 不把行内 `#` 当注释（需开启 `INTERACTIVE_COMMENTS`），于是 `# 生成脚本` 被原样传给 alembic。

**后果**：命令执行失败，初学者会误以为是 alembic 或配置问题。

**解法**：注释单独起一行以 `#` 开头，或直接删掉行内注释。同类坑也出现在 Makefile/命令里。

---

## 08. `alembic.ini` 保留 `driver://` 占位符 → `NoSuchModuleError`

**现状**：执行 `alembic` 命令报：

```
sqlalchemy.exc.NoSuchModuleError: Can't load plugin: sqlalchemy.dialects:driver
```

**原因**：`alembic init` 生成的 `alembic.ini` 第 89 行是模板占位 `sqlalchemy.url = driver://user:pass@localhost/dbname`，`env.py` 的 `engine_from_config` 真去用它，`driver` 被当成方言名解析。

**后果**：所有迁移命令都连不上库。

**解法**：把 `sqlalchemy.url` 改成真实连接串，如 `postgresql+psycopg://agent:agent123@localhost:5434/mini_agent`（注意端口 5434，5433 被参考项目的容器占用）。更彻底的做法是让 `env.py` 复用 `store.db.engine`，从 `.env` 读，避免两处连接串。

---

## 09. `env.py` 的 `target_metadata = None` → autogenerate 拒绝执行

**现状**：`alembic revision --autogenerate` 报：

```
ERROR [alembic.util.messaging] Can't proceed with --autogenerate option; environment script ... does not provide a MetaData object or sequence of objects to the context.
```

**原因**：`target_metadata` 是 autogenerate 的"目标蓝图"——它对比"数据库现状"与"模型声明"生成差异脚本。设为 None 就没有蓝图，生成器拒绝工作。

**后果**：无法自动生成迁移脚本。

**解法**：

```python
from store.model import Base
target_metadata = Base.metadata
```

`Base.metadata` 是代码里所有 `Table` 声明的注册表，不碰数据库；真正建表靠 `alembic upgrade head`。

---

## 10. 迁移里手工补 IDENTITY，流程不对

**现状**：autogenerate 生成的 id 列是 `id BIGINT DEFAULT nextval(...)`（BIGSERIAL），要每次手补两句 `ALTER TABLE ... DROP DEFAULT` + `ADD GENERATED ALWAYS AS IDENTITY`。

**原因**："我要 IDENTITY"这个意图只在开发者脑子里，`store/model.py` 没写，生成器只能产出默认的 BIGSERIAL。

**后果**：每次生成迁移都要手改脚本，容易漏、容易改错，违背"model.py 是唯一真相源"。

**解法**：把意图写进 `model.py`，让生成即正确：

```python
id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
```

autogenerate 会原生产出 `sa.Identity(always=True)` → `id BIGINT GENERATED ALWAYS AS IDENTITY`，零手改。`always=True` 对应参考项目的 `GENERATED ALWAYS`（省略 id 都自增，显式插 id 会报错——参考项目从不手动插 id，所以安全）。

---

## 11. `from datetime import time` → `datetime.time` 没有 `perf_counter`

**现状**：`common/logging.py` 里 `from datetime import time`，请求日志中间件执行时报：

```
AttributeError: type object 'datetime.time' has no attribute 'perf_counter'
```

**原因**：`time.perf_counter()` 要的是标准库 `time` 模块，结果导入了 `datetime.time` 类型。

**后果**：每个请求经过日志中间件就崩。

**解法**：改成 `import time`（标准库模块）。

---

## 12. 误以为 `asyncio.Lock` 是线程级锁

**现状**：把 `async with session.lock` 理解成"线程锁"，纠结它和 `threading.Lock` 的区别。

**原因**：Python 有两种锁，作用域不同：`threading.Lock`（线程级）与 `asyncio.Lock`（协程级/事件循环级）。本项目 `service/runtime.py` 用的是 `asyncio.Lock()`。

**后果（理解层面）**：用错锁会出事——在单线程事件循环里用 `threading.Lock` 会把整个循环卡死；多 uvicorn worker 时 `asyncio.Lock` 又锁不住跨进程（各进程独立字典+独立锁）。

**解法**：`asyncio.Lock` 用 `async with`（它实现 `__aenter__/__aexit__`，没有同步 `__enter__`，普通 `with` 会报 `TypeError: 'Lock' object does not support the context manager protocol`）。它是协程级锁：同一 session_id 的并发回合排队串行，等待时让出事件循环。单进程内有效；跨进程需 Redis 分布式锁（后期项，当前不做）。

---

## 13. 三个 `Session` 同名 → `NameError` 与改名 `SessionRow`

**现状**：

```
NameError: name 'Session' is not defined. Did you mean: 'DbSession'?
```

**原因**：项目里有多个同名概念：ORM 数据行 `store.model.Session`、DB 连接 `sqlalchemy.orm.Session`（别名 `DbSession`）、内存状态袋 `service.runtime.Session`。类内注解 `def create(...) -> Session:` 在类定义时求值，引用的对象被遮蔽或不存在。

**后果**：store 层 import/定义就失败。

**解法**：分层消歧义——
- ORM 行 → 改名 `SessionRow`（表名仍是 `session`，不影响数据库）；
- 内存状态袋 → 改名 `RuntimeSession`；
- DB 连接 → 保留别名 `DbSession`；
- 仓储 → `SessionStore`。

现在数据/内存/连接/仓储四层名字各不相同，不再混淆。

---

## 14. 正则批量改名误伤 `sqlalchemy.orm.Session as DbSession`

**现状**：批量把 `Session` 改成 `SessionRow` 时，连 SQLAlchemy 的导入也被改：

```
ImportError: cannot import name 'SessionRow' from 'sqlalchemy.orm'
```

**原因**：正则 `Session` → `SessionRow` 是纯文本替换，把 `from sqlalchemy.orm import Session as DbSession` 也改成了 `SessionRow as DbSession`。

**后果**：`store/session_store.py` 无法导入。

**解法**：还原该行为 `from sqlalchemy.orm import Session as DbSession`。教训：**批量改名后用 `grep -rn "SessionRow"` 逐处核对**，尤其检查第三方库的导入行；不要盲信全局替换。

---

## 15. `.Where` 大写 / `.scalar().first()` → 查询报错

**现状**：`store/session_store.py` 里写成 `.Where(...)` 和 `.scalar().first()`。

**原因**：① SQLAlchemy 的方法是小写 `.where()`；② 取首行是 `.scalars().first()`（`.scalars()` 把 Row 压平为模型对象），`.scalar()` 返回单个值、没有 `.first()`。

**后果**：查询抛 `AttributeError`，数据访问层不可用。

**解法**：改为 `.where(...)` 和 `.scalars().first()`。

---

## 16. 类内 `def list` 遮蔽内建 `list` → "无效的类型实参"

**现状**：`SessionStore` 类里定义了方法 `def list(self, q, *filters):`，同类注解 `list[Message]` 报：

```
TypeError: unsupported operand type(s) for |: 'function' and 'NoneType'
```

PyCharm 静态红线："无效的类型实参"。

**原因**：类体内的方法名 `list` 遮蔽了内建 `list`；注解在类定义时求值，`list[Message]` 变成 `function[Message]`。`from __future__ import annotations` 只把注解变字符串、能绕过运行时错误，但**消不掉 PyCharm 的静态红线**。

**后果**：运行时报错 + IDE 一直标红，误导排查。

**解法**：保留方法名 `list`（统一风格，靠类名/对象名区分），注解用 `builtins.list[...]` 消歧义：

```python
import builtins
def list(self, ...) -> tuple[builtins.list[SessionRow], int]: ...
```

注意 `from __future__ import annotations` 不足以解决静态检查问题，别指望它。

---

## 17. `Event` 联合类型未标注 → "泛型类型的形参必须为类型"

**现状**：`common/event.py` 里

```python
Event = ChunkEvent | DoneEvent | ErrorEvent | ...
```

是无标注的普通赋值，PyCharm 把它推断成"值"（UnionType 对象）而非类型别名，于是 `AsyncIterator[Event]` 报：

```
泛型类型的形参必须为类型
```

**原因**：静态类型检查器需要显式声明这是"类型别名"，否则把它当运行时值处理。运行时其实一直正常（注解被 `from __future__ import annotations` 变成字符串，不校验）。

**后果**：IDE 红线；照着红线乱改（如误以为 `def list` 遮蔽）会把时间浪费在错误方向上。

**解法**：按 PEP 613 显式标注：

```python
from typing import TypeAlias
Event: TypeAlias = ChunkEvent | DoneEvent | ErrorEvent | ...
```

配套：`pyproject.toml` 的 ruff 配置 `ignore = ["UP040"]`，避免 ruff 又建议改成 PEP 695 `type` 语法（PyCharm 对新语法支持不稳，会重新引入红线）。

**教训**：运行时 import 成功 ≠ 静态检查通过；两者要用各自的工具验证。

---

## 18. Pydantic V2 不接受位置参数 → `ChunkEvent` 必须写关键字

**现状**：`yield ChunkEvent(delta.content)` 报：

```
TypeError: BaseModel.__init__() takes 1 positional argument but 2 were given
```

**原因**：Pydantic V2 的 `BaseModel` 构造器强制关键字参数，不支持位置传参。

**后果**：流式事件构造失败，SSE 生产端中断。

**解法**：`yield ChunkEvent(content=delta.content)`。只需传 `content`——`type` 有默认值（`Literal["chunk"] = "chunk"`）不用传，`content: str = ""` 的默认值允许空增量。

---

## 19. `add_api_route` 的占位符 `...` → `An endpoint must be a callable`

**现状**：沿用示例里的占位符写：

```python
def _register():
    router.add_api_route("/api/v1/chat", ...)   # ... 是占位符
```

import 时报：

```
AssertionError: An endpoint must be a callable
```

**原因**：`...`（Ellipsis）在 Python 里是真实对象，不是函数；`add_api_route` 第二个参数必须是可调用的处理函数。示例里的 `...` 是"这里填你的 handler"的意思，被原样抄了。

**后果**：router 模块一 import 就崩。

**解法**：`router.add_api_route("/api/v1/chat", chat, methods=["POST"])`。

---

## 20. `add_api_route` 漏写 `methods` → 只注册 GET

**现状**：`add_api_route("/path", handler)` 不写 `methods`，前端 POST 过去 405。

**原因**：与 `@router.post` 装饰器不同，函数调用式 `add_api_route` 不会从函数名推断 HTTP 方法，默认只注册 GET。

**后果**：接口方法不匹配，请求全部 405。

**解法**：显式写 `methods=["POST"]`（GET 则 `methods=["GET"]`）。

---

## 21. `include_router` 后 `app.routes` 看不到路由（虚惊一场）

**现状**：`app.include_router(chat_router)` 后打印 `app.routes`，看不到 `/api/v1/chat` 路径，怀疑注册失败。

**原因**：FastAPI 0.165 把子路由放进 `_IncludedRouter` 惰性包装，`app.routes` 里不直接展开子路由路径——这是实现细节，不是没注册。

**后果（理解层面）**：误判为路由没生效，白排查半天。

**解法**：别靠 `app.routes` 判断，用实际请求验证——`TestClient(app).post("/api/v1/chat", ...)` 返回 200 即说明路由可达。

---

## 22. ruff 报迁移脚本与 `UP040` → 配置层排除

**现状**：`ruff check` 首轮报 19 处错误，集中在 `migrations/` 目录（alembic 生成的脚本格式不满足 ruff）与 `Event: TypeAlias`（UP040 建议改成 `type` 语法）。

**原因**：① 迁移脚本是已应用的"施工记录"，改它会导致记录与实际执行过的 SQL 不一致；② PEP 695 `type` 语法在 PyCharm 里支持不稳（见坑 17）。

**后果**：若不排除，ruff 每次都报一堆无关错误，CI/本地检查无法通过。

**解法**：在 `pyproject.toml` 配置：

```toml
[tool.ruff]
extend-exclude = ["migrations"]

[tool.ruff.lint]
ignore = ["UP040"]
```

之后 `ruff check --fix` 修掉剩余 import 排序即可 `All checks passed`。**原则：迁移文件一旦应用就不改；lint 规则与 IDE 兼容性冲突时，在配置层豁免，不动代码。**

---

## 收尾

这 22 条按阶段分布：环境/配置 01–03、ORM/模型 04–06、迁移 07–10、通用工具 11、类型系统 12–18、API 层 19–21、工程配置 22。遇到新坑继续往下编号追加，保持「现状 / 原因 / 后果 / 解法」四段式。
