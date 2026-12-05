# Converge 方案变更记录

> 记录复刻 ConvergeAll/Converge 过程中，**项目方案层面做过的技术选型与设计调整**——每条都是"之前怎么定 → 现在改成什么 → 为什么改"。
>
> 这里**不记**通用语法调试（如 `uv add select`、括号多套一层、Pydantic 位置参数等换个项目照样能踩的坑）——那些对这个项目本身没有价值。
>
> 每条按「**原方案 / 现方案 / 为什么改 / 影响范围**」四段记录。遇到新的方案调整，往下编号追加。

---

## 一、架构 / 传输

### 01. WebSocket → HTTP + SSE

**原方案**：v1.1 用 WebSocket 做实时通道，理由是"确认流程要服务器主动推、客户端回，SSE 单向凑不了"。

**现方案**：全程普通 HTTP + SSE（`POST /api/chat` + `StreamingResponse` + `text/event-stream`），确认/提问走"回合状态落服务端 + 断点后新请求续跑"，原 WS 端点删除。

**为什么改**：原理由不成立——确认不需要长连接。长连接要粘性会话 / 心跳 / 重连 / 多实例广播，SSE 走标准 HTTP，CDN / 网关 / 鉴权 / 限流 / 重试全部白拿；连接可断可换，断点存服务端，重连拉一次会话状态就能接着答。

**影响范围**：传输层与前端通道（`routes_chat.py` 重写）。**来源**：这是参考项目 plan 的历史决策（v1.1 → v2.1），不是我们亲手改的，但它是整个项目最重要的架构背景，故收进来。详见 [plan-v1.md](plan-v1.md)、[plan-v2.md](plan-v2.md)、ADR 0002（[plan-common.md](plan-common.md) 6.6 提及）。

### 02. 抽出传输无关的 runner

**原方案**：业务逻辑与 HTTP 传输耦合在路由里。

**现方案**：service 层产出统一事件流（`chunk` / `done` / `error` / `tool_call` / `confirm_request` / `ask_user`），HTTP 层只负责把事件转成 SSE 帧；核心是一个**传输无关的 runner**。

**为什么改**：同一个 runner 以后能换传输方式（WebSocket / CLI）而不用改业务代码——这也是坑 01 选 SSE 后仍保留的抽象。事件流定义在 `common/event.py`，是 service（生产者）与 API（消费者）的唯一契约。

**影响范围**：`common/event.py`、`service/*`、`router/*` 的分层；前端 `converge-web` 可直接对接。

---

## 二、数据模型

### 03. 审计字段用 user_id 替代 nickname

**原方案**：`created_at` / `updated_at` / `created_user_nickname` / `updated_user_nickname` / `deleted_at` 五件套。

**现方案**：保留五件套，但两个审计人字段改为 `created_user_id` / `updated_user_id`（`String(64)`、nullable、无外键），`deleted_at` 保留。

**为什么改**：用户名可以修改，用 nickname 做审计会失真；用户 id 不可变，才是正确的审计锚点。`deleted_at` 比 `is_deleted` 更合适——它同时记录"是否删除"和"何时删除"。无外键是因为没有 users 表、多用户权限明确列为不做（plan 7.2）。

**影响范围**：`store/model.py` 的 `TimestampMixin`，迁移脚本。全库 grep 确认无业务代码读写这两个字段，改名零风险。

### 04. `session.model` → `message.model`

**原方案**：模型绑定在会话上（`session.model`，只在建会话时写入），注释声称"会话级模型切换"。

**现方案**：删掉 `session.model`，把它下沉到 `message.model`；模型作为每次发送请求的参数（`ChatRequest.model`），随消息一起存。

**为什么改**：模型其实是"每次发送时选的"（前端 ModelSelect 每次 send 传 model），绑在会话上是个假概念——旧代码里 `session.model` 写完就再没被读过，真正决定调哪个模型的是请求参数。前端 `SessionSummary.model` 只声明未读取，删掉不影响复用。

**影响范围**：`store/model.py`（Session 删列、Message 加列）、`store/session_store.py`、`service/*`、`router/schema.py`；迁移 `8bbc8f1ef7f6_auto`（ADD message.model / DROP session.model）。**这是"在已有数据库上走增量迁移"的实战案例。**

### 05. id 生成：BIGSERIAL + 手补 SQL → `Identity(always=True)`

**原方案**：`mapped_column(BigInteger, primary_key=True)` → autogenerate 产出 BIGSERIAL，每次迁移后手写 `ALTER TABLE ... DROP DEFAULT` + `ADD GENERATED ALWAYS AS IDENTITY` 补成 IDENTITY。

**现方案**：在 `store/model.py` 里声明 `mapped_column(BigInteger, Identity(always=True), primary_key=True)`，autogenerate 原生产出 `GENERATED ALWAYS AS IDENTITY`，零手改。

**为什么改**：原方案里"我要 IDENTITY"的意图只在开发者脑子里、没写进 model.py，生成器只能产出 BIGSERIAL，于是每次都要手补——违背"model.py 是唯一真相源"，且易漏易错。把意图写进真相源，生成即正确。`always=True` 对齐参考项目（参考全库无手动插 id，所以 ALWAYS 安全）。

**影响范围**：`store/model.py` 三张表的 id 列、迁移脚本（不再需要手补）。

### 06. 删除冗余索引

**原方案**：`message` 表上同时有 `UniqueConstraint("session_id", "seq")`、`Index("idx_messages_session_seq", ...)`，以及 `session_id` 列的 `index=True`。

**现方案**：只保留 UNIQUE 约束，删掉显式 Index 和 `index=True`（`__table_args__` 单元素元组保留尾逗号，移除未用的 `Index` 导入）。

**为什么改**：PostgreSQL 的 UNIQUE 约束会自动建 `(session_id, seq)` 唯一索引，两个额外索引完全冗余——白白占空间、拖慢写入。UNIQUE 同时保证 seq 在会话内唯一（配合 `append_message` 的 `FOR UPDATE` 锁，是数据正确性的第二道防线）。

**影响范围**：`store/model.py` 的 Message 表；迁移脚本。

### 07. `recent_file` 绑定 session + 复合索引

**原方案**：`recent_file` 只有 `id / path / op / accessed_at`，索引只有 `accessed_at`。

**现方案**：加 `session_id` 外键（`ForeignKey("session.session_id", ondelete="CASCADE")`，非空），索引改为复合 `Index("idx_recent_files_session_accessed", "session_id", "accessed_at")`。

**为什么改**：参考项目与前端都没有 workspace 概念，session 就是事实上的 workspace/上下文边界，最近文件应按会话隔离。查询模式是 `WHERE session_id=? ORDER BY accessed_at DESC LIMIT 20`，复合索引左前缀覆盖过滤、第二列覆盖排序。

**影响范围**：`store/model.py` 的 RecentFile；后续阶段 `list_recent_files` 工具签名要加 `session_id` 参数（阶段 5/6）。

### 08. 项目改名 Converge，但数据库名保持 `mini_agent`

**原方案**：跟随项目名，数据库名一度想改成 `converge`。

**现方案**：项目名/仓库名改为 Converge、容器名改为 `converge-pg`，但数据库名 `mini_agent` 保持不动。

**为什么改**：改数据库名会断掉现有数据和所有连接串，收益只是名字好看。容器名可以改（不影响数据），库名不该动。

**影响范围**：`docker-compose.yaml`、`README.md`、GitHub 仓库名 `deuord/Converge`；`.env` 连接串不变。

---

## 三、命名 / 分层

### 09. ORM `Session` → `SessionRow`

**原方案**：ORM 数据行类叫 `Session`，与 SQLAlchemy 的 `Session`（DB 连接）、`service.runtime.Session`（内存状态袋）三处同名。

**现方案**：ORM 行改名 `SessionRow`（`__tablename__` 仍是 `session`，不动数据库）；DB 连接保留别名 `DbSession`。

**为什么改**：三个同名概念导致 `NameError: name 'Session' is not defined. Did you mean: 'DbSession'?`，读代码也迷糊。Row = 表里一行，语义直白。

**影响范围**：`store/model.py`、`store/session_store.py`、`service/session.py`。**教训**：批量改名后要逐处核对，正则误伤过 `from sqlalchemy.orm import Session as DbSession`（见文末备注）。

### 10. `runtime.Session` → `RuntimeSession`

**原方案**：内存状态袋类叫 `Session`，与 ORM / DB 的同名。

**现方案**：改名 `RuntimeSession`（文件名 `service/runtime.py` 与 `get_or_create` 不动）。

**为什么改**：同上，消歧义。当时 `chat_service.py` / `routes_chat.py` 还没写，改名零成本，越早越省事。

**影响范围**：`service/runtime.py` 的类定义、注册表类型、返回类型。

### 11. `llm/openai_compat.py` → `llm/chat_stream.py`

**原方案**：文件叫 `openai_compat.py`，容易被误认为应挪进 `common/`（因为 `common/` 目录里工具多）。

**现方案**：保留 `llm/` 目录，文件改名 `chat_stream.py`。

**为什么改**：`common/` 放无外部依赖的通用工具（pagination / response / event / logging），而这个文件强依赖 openai SDK + `models.yaml` 配置，挪进去会污染通用层。"目录只有一个文件"不等于放错位置——按依赖归属分层，不按文件数量。文件名对齐职责（它就是个流式调用）。

**影响范围**：`llm/chat_stream.py`、`service/chat.py` 的 import。

### 12. `api/` → `router/`，路由注册从装饰器 → `add_api_route` 集中注册

**原方案**：照参考项目用 `api/routes_*.py`，每个端点用 `@router.post` 装饰器贴着 handler 写。

**现方案**：目录改 `router/`（单数文件名 `chat.py` / `health.py` / `session.py`）；用 `router.add_api_route("/path", handler, methods=["POST"])` 函数调用式，把注册语句集中在上方的 `_register()` 里、实现写在下方、末尾调 `_register()`。

**为什么改**：贴合用户写 Go（gin）的习惯——路由注册排一块、实现排一块，一眼看全。`@router.post` 装饰器做不到（注册必须贴在函数上方），`add_api_route` 才行。这是组织方式偏好，与前端复用无关（安全优化区）。

**影响范围**：整个 API 层。**注意**：`add_api_route` 不自动推断 HTTP 方法，`methods=[...]` 必须显式写；占位符 `...` 不能原样留（会报 `An endpoint must be a callable`）。

### 13. schema / `_sse` 从 router 抽到独立文件

**原方案**：`router/chat.py`、`router/session.py` 里混着入参模型（`ChatRequest`）、出参模型（`SessionOut` / `MessageOut`）、SSE 序列化函数 `_sse`。

**现方案**：新建 `router/schema.py`（放所有 Pydantic 出入参模型）、`router/sse.py`（`sse(data)`：`json.dumps` + `ensure_ascii=False` + `data: ...\n\n`）；router 文件只留路由注册 + handler。`_stream` 留在 `chat.py`（搬到 service 会破坏传输无关性）。

**为什么改**：router 层职责单一——只做注册和 handler，不掺杂 schema 定义和序列化细节。参考项目把这些堆在路由文件里是偷懒，不是必须照抄。

**影响范围**：`router/schema.py`、`router/sse.py`、`router/chat.py`、`router/session.py`。

---

## 四、工程 / 配置

### 14. 日志分三层，当前只做 L1

**原方案**：纠结"日志是不是要起几个容器"、"要不要上 Grafana 面板"。

**现方案**：明确三层——L1 structlog JSON → stdout（现在做，零容器）；L2 指标埋点 `obs.py` + `/api/metrics`（中期）；L3 Grafana 可视化（容器，后期）。当前只做 L1。

**为什么改**：基础设施复杂度要匹配部署规模——单进程单用户场景下 stdout + grep 足够。参考项目 docker-compose 只有 postgres 一个容器、没有日志容器；plan 把 Prometheus+Grafana 列为 7.4 后期迭代项、不阻塞主线；`obs.py` 埋点只规划未实现。

**影响范围**：`common/logging.py`（`setup_logging` + `RequestLogMiddleware`，X-Request-ID）。L2/L3 保留在 [plan-common.md](plan-common.md) 7.4。

### 15. logger 不抽公共模块，每文件各写一行

**原方案**：觉得 `logger = structlog.get_logger(__name__)` 到处重复，想抽成公共 logger。

**现方案**：保留每个文件各写一行；只删掉 `router/session.py` 里定义了却没用到的那行。

**为什么改**：实测 `structlog.get_logger()` 不传参会丢失 logger 来源字段；`__name__` 是日志来源标识。抽到 `common/log.py` 后 `__name__` 在那里求值，所有日志都会显示成 `common.log`，除非用 `inspect` 查调用栈（慢且魔法）。参考项目也是逐文件写。清晰、无魔法，胜过省几行。

**影响范围**：`common/logging.py`、`common/response.py`、`service/chat.py`、`router/*.py`。

### 16. `expire_on_commit=False`

**原方案**：`sessionmaker` 默认 `expire_on_commit=True`。

**现方案**：显式设 `expire_on_commit=False`（`autoflush=False`；`autocommit` 是 SQLAlchemy 2.x 的废弃 no-op，可省）。

**为什么改**：commit 后 True 会expire所有属性，下次访问触发 SELECT；在 FastAPI 的 `get_db()` 依赖模式里，响应序列化发生在 session 关闭后，访问已 expire 的对象会抛 `DetachedInstanceError`。False 保留提交时的快照，序列化安全；要最新值手动 refresh。

**影响范围**：`store/db.py` 的 `SessionLocal`。

### 17. 依赖按需加（YAGNI），不一次性抄全

**原方案**：想过把参考项目 pyproject 里全部 13 个依赖一次性复制过来。

**现方案**：按需加——写 import → `ModuleNotFoundError` → `uv add 库名`。阶段 1 只加 fastapi，阶段 2 pydantic-settings/pyyaml/python-dotenv，阶段 3 sqlalchemy/psycopg[binary]/alembic，阶段 5 openai，阶段 8 uvicorn，阶段 9 pytest/httpx/ruff/pre-commit（dev）。

**为什么改**：写代码时不可能预知会用到什么，提前堆一堆没用的依赖只会污染 lock 文件、制造"这个包干嘛用的"困惑。uv 会自动写版本号，加依赖本来就是一行命令的事。

**影响范围**：`pyproject.toml`、`uv.lock`。**配套教训**：`uv add` 只加独立第三方包；标准库模块（`select` / `datetime` / `logging` / `uuid`）和已装库里的函数只写 import，绝不 `uv add`。

### 18. 端口 5433 → 5434，容器名 → `converge-pg`

**原方案**：照参考项目用 5433 端口、容器名 `mini-agent-copy-pg`。

**现方案**：端口 5434、容器名 `converge-pg`（后来项目改名时又改为 `converge-pg` 对应的 clean 名，库名仍是 `mini_agent`）。

**为什么改**：5433 被参考项目正在运行的容器占用，直接撞端口（5433 连接被拒），所以新项目改用 5434；容器名带 `copy` 也不合适。

**影响范围**：`docker-compose.yaml`、`.env` / `config/setting.py` 的默认连接串、`alembic.ini` 的 `sqlalchemy.url`。

---

## 备注：两个"当时误判、后来纠正"的记录

这两条不是方案变更，而是**排查方向被带偏过**，记在这里避免重蹈覆辙：

- **`def list` 遮蔽 vs TypeAlias**：曾把 `AsyncIterator[Event]` 的 PyCharm 红线"泛型类型的形参必须为类型"误判成 `SessionStore.list` 遮蔽内建 `list`，改了 `builtins.list` 却没解决。真正原因是 `Event = ...` 未标注为类型别名，按 PEP 613 改成 `Event: TypeAlias = ...` 才对。**教训：运行时 import 成功 ≠ 静态检查通过，两者要用各自工具验证。**

- **`app.routes` 看不到路由**：曾以为 `include_router` 没注册成功，其实是 FastAPI 0.165 把子路由放进惰性包装，`app.routes` 不直接展开——用 `TestClient` 发真实请求验证即可，别靠打印路由表判断。

---

## 收尾

按阶段分布：架构/传输 01–02、数据模型 03–08、命名/分层 09–13、工程/配置 14–18。遇到新的方案调整，从 19 往下编号追加，保持「原方案 / 现方案 / 为什么改 / 影响范围」四段式。
