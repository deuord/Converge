# Converge 方案变更记录

> 记录复刻 ConvergeAll/Converge 过程中，**项目方案层面做过的技术选型与设计调整**——每条都是"之前怎么定 → 现在改成什么 → 为什么改"。
>
> 这里**不记**通用语法调试（如 `uv add select`、括号多套一层、Pydantic 位置参数等换个项目照样能踩的坑），也不记单纯的文件改名、目录调整等不影响方案的细节。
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

**为什么改**：同一个 runner 以后能换传输方式（WebSocket / CLI）而不用改业务代码——这也是 01 选 SSE 后仍保留的抽象。事件流定义在 `common/event.py`，是 service（生产者）与 API（消费者）的唯一契约。

**影响范围**：`common/event.py`、`service/*`、`router/*` 的分层；前端 `converge-web` 可直接对接。

---

## 二、数据模型

### 03. 审计字段从五件套扩到七件套

**原方案**：5 个字段——`created_at` / `updated_at` / `created_user_nickname` / `updated_user_nickname` / `deleted_at`。

**现方案**：7 个字段——保留原 5 个，新增 `created_user_id` / `updated_user_id`（`String(64)`、nullable、无外键）。`deleted_at` 继续保留。

**为什么改**：用户名可以修改，只靠 nickname 做审计会失真；用户 id 不可变，是更准确的审计锚点，所以补上 id 字段。nickname 字段仍保留——代码注释写明"七件套是公司规范，一张业务表都不能漏"，两者共存而非互相替换。`deleted_at` 优于 `is_deleted`（0/1），因为它能审计"什么时候删的"；无外键是因为项目里没有 users 表、多用户权限明确列为不做。

**影响范围**：`store/model.py` 的 `TimestampMixin`（所有业务表统一继承）、迁移脚本。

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

**现方案**：只保留 UNIQUE 约束，删掉显式 Index 和 `index=True`。

**为什么改**：PostgreSQL 的 UNIQUE 约束会自动建 `(session_id, seq)` 唯一索引，两个额外索引完全冗余——白白占空间、拖慢写入。UNIQUE 同时保证 seq 在会话内唯一（配合 `append_message` 的 `FOR UPDATE` 锁，是数据正确性的第二道防线）。

**影响范围**：`store/model.py` 的 Message 表；迁移脚本。

### 07. `recent_file` 绑定 session + 复合索引

**原方案**：`recent_file` 只有 `id / path / op / accessed_at`，索引只有 `accessed_at`。

**现方案**：加 `session_id` 外键（`ForeignKey("session.session_id", ondelete="CASCADE")`，非空），索引改为复合 `Index("idx_recent_files_session_accessed", "session_id", "accessed_at")`。

**为什么改**：参考项目与前端都没有 workspace 概念，session 就是事实上的 workspace/上下文边界，最近文件应按会话隔离。查询模式是 `WHERE session_id=? ORDER BY accessed_at DESC LIMIT 20`，复合索引左前缀覆盖过滤、第二列覆盖排序。

**影响范围**：`store/model.py` 的 RecentFile；后续阶段 `list_recent_files` 工具签名要加 `session_id` 参数（阶段 5/6）。

---

## 三、命名 / 分层（仅保留影响架构的）

### 08. `api/` → `router/`，路由注册从装饰器 → `add_api_route` 集中注册

**原方案**：照参考项目用 `api/routes_*.py`，每个端点用 `@router.post` 装饰器贴着 handler 写。

**现方案**：目录改 `router/`（单数文件名 `chat.py` / `health.py` / `session.py`）；用 `router.add_api_route("/path", handler, methods=["POST"])` 函数调用式，把注册语句集中在上方的 `_register()` 里、实现写在下方、末尾调 `_register()`。

**为什么改**：贴合用户写 Go（gin）的习惯——路由注册排一块、实现排一块，一眼看全。`@router.post` 装饰器做不到（注册必须贴在函数上方），`add_api_route` 才行。这是组织方式偏好，与前端复用无关（安全优化区）。

**影响范围**：整个 API 层。**注意**：`add_api_route` 不自动推断 HTTP 方法，`methods=[...]` 必须显式写。

### 09. schema / `_sse` 从 router 抽到独立文件

**原方案**：`router/chat.py`、`router/session.py` 里混着入参模型（`ChatRequest`）、出参模型（`SessionOut` / `MessageOut`）、SSE 序列化函数 `_sse`。

**现方案**：新建 `router/schema.py`（放所有 Pydantic 出入参模型）、`router/sse.py`（`sse(data)`：`json.dumps` + `ensure_ascii=False` + `data: ...\n\n`）；router 文件只留路由注册 + handler。`_stream` 留在 `chat.py`（搬到 service 会破坏传输无关性）。

**为什么改**：router 层职责单一——只做注册和 handler，不掺杂 schema 定义和序列化细节。参考项目把这些堆在路由文件里是偷懒，不是必须照抄。

**影响范围**：`router/schema.py`、`router/sse.py`、`router/chat.py`、`router/session.py`。

---

## 四、配置

### 10. `expire_on_commit=False`

**原方案**：`sessionmaker` 默认 `expire_on_commit=True`。

**现方案**：显式设 `expire_on_commit=False`（`autoflush=False`；`autocommit` 是 SQLAlchemy 2.x 的废弃 no-op，可省）。

**为什么改**：commit 后 True 会 expire 所有属性，下次访问触发 SELECT；在 FastAPI 的 `get_db()` 依赖模式里，响应序列化发生在 session 关闭后，访问已 expire 的对象会抛 `DetachedInstanceError`。False 保留提交时的快照，序列化安全；要最新值手动 refresh。

**影响范围**：`store/db.py` 的 `SessionLocal`。

---

## 收尾

按阶段分布：架构/传输 01–02、数据模型 03–07、分层 08–09、配置 10。遇到新的方案调整，从 11 往下编号追加，保持「原方案 / 现方案 / 为什么改 / 影响范围」四段式。
