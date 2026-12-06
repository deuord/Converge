# Converge

一个基于 FastAPI 的对话 Agent 后端。核心是一个**传输无关的 runner**：service 层产出统一的事件流（`chunk` / `done` / `error` / …），HTTP 层只负责把事件转成 SSE 帧推给前端。因此同一个 runner 以后可以换传输方式（WebSocket / CLI）而不用改业务代码，前端 [`converge-web`](https://github.com/deuord/converge-web) 可以直接对接。

- Python ≥ 3.12，用 [uv](https://docs.astral.sh/uv/) 管理依赖
- PostgreSQL 18 + SQLAlchemy 2 + Alembic
- OpenAI 兼容协议流式调用（默认小米 Mimo，可切 DeepSeek）
- structlog JSON 日志 → stdout，无需额外日志容器

详细设计见 [`docs/plan.md`](docs/plan.md)。

## 快速开始

### 1. 安装 uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. 配置

复制示例文件并填入真实 key：

```bash
cp .env.example .env
cp config/models.example.yaml config/models.yaml
```

编辑 `.env`，填入 `MIMO_API_KEY` / `DEEPSEEK_API_KEY`。`config/models.yaml` 里的 `${MIMO_API_KEY}` 会在启动时被 `.env` 的值替换——**漏配 key 会在启动时直接报错**，不会等到调 LLM 才 401。

模型用别名解耦：`ChatRequest.model` 传的是 `models.yaml` 里的 `name`，与上游真实模型名无关；不传则用 `default`。

### 3. 启动数据库

```bash
docker compose up -d
```

容器名 `converge-pg`，端口 `5434`，库 `mini_agent`，用户 `agent` / `agent123`。如需改连接串，在 `.env` 里设 `DATABASE_URL`（会覆盖默认值）。

### 4. 建表 / 迁移

迁移统一走 `migrate.py`（**Windows / macOS / Linux 命令一致，不需要装 make**）：

```bash
uv run python migrate.py upgrade   # 升级到最新（= alembic upgrade head）
uv run python migrate.py current   # 查看当前版本
```

改了 `store/model.py` 后生成增量迁移：

```bash
uv run python migrate.py rev -m "加字段说明"   # 生成迁移脚本（只生成，不改库）
uv run python migrate.py sql                   # 预览将执行的 SQL，不落库
uv run python migrate.py upgrade               # 真正应用
```

回退：

```bash
uv run python migrate.py down                  # 回退一步
uv run python migrate.py down 298c58e5732d     # 回退到指定版本
```

完整命令见 `uv run python migrate.py --help`。迁移脚本是模型 diff 的产物；`alembic` 不会自动生成 PostgreSQL 的 IDENTITY 等特性，这类要在生成后人工核对。

> `Makefile` 仍保留，但只是薄壳——每个 target 转调 `migrate.py`，供习惯 `make upgrade` 的 macOS/Linux 环境使用。**Windows 不需要安装 make**，直接用上面 `uv run python migrate.py` 即可。

### 5. 启动服务

```bash
uv run uvicorn main:app --reload
```

启动时会先检查数据库连通（连不上直接报错），日志以 JSON 输出到 stdout。

## API

所有响应统一用 envelope：`{"code": 200, "data": ...}`；错误为 `{"code": <非200>, "message": ...}`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查，返回当前默认模型与可用模型别名 |
| POST | `/api/v1/sessions` | 新建会话，返回 `session_id` |
| GET | `/api/v1/sessions` | 会话列表（分页，`page` / `page_size` / `sort` / `order`） |
| GET | `/api/v1/sessions/{session_id}/messages` | 会话历史（分页） |
| DELETE | `/api/v1/sessions/{session_id}` | 软删会话 |
| POST | `/api/v1/chat` | 对话，返回 SSE 流 |

### 对话（SSE）

请求体：

```json
{ "content": "你好", "session_id": null, "model": null }
```

`session_id` 为空时服务端新建会话，并通过**首帧**把 id 推回；`model` 为空时用默认模型。响应为 `text/event-stream`，每帧是 `data: <json>`：

```
data: {"type": "session", "session_id": "..."}     ← 首帧，新建会话时告知 id
data: {"type": "chunk", "content": "你"}
data: {"type": "chunk", "content": "好"}
data: {"type": "done"}
```

错误以 `{"type": "error", "code": ..., "message": ...}` 帧返回（流开始后 HTTP 状态码已发出，无法再改，所以用 error 帧表示终态）。

响应头带 `Cache-Control: no-cache` / `X-Accel-Buffering: no`（禁代理缓冲）+ `X-Request-ID`；空闲超过 15 秒服务端会发 `: ping` 注释帧保活，前端 SSE parser 自动忽略，不是业务事件。

## 项目结构

```
config/    配置：setting.py（.env + models.yaml 加载）、models.yaml
common/    无外部依赖的通用件：event（事件契约）、response、pagination、logging
store/     数据层：model.py（ORM）、db.py（引擎/会话）、session_store.py（仓储）
llm/       chat_stream.py：OpenAI 兼容协议流式调用
service/   业务层：chat.py（runner / run_turn）、session.py、runtime.py（会话状态袋 + 锁）
router/    HTTP 层：注册 + handler + SSE 编排，schema.py / sse.py
migrations/ Alembic 迁移脚本
tests/     pytest 用例（38 个）
docs/      plan.md：设计与路线图
main.py    FastAPI 入口：装配日志 / 异常处理 / 请求日志 / 路由
```

分层原则：service 只产出 `common/event` 里定义的事件，不依赖 HTTP；router 只做协议转换，不写业务。审计字段是七件套并存：`created_user_nickname` / `updated_user_nickname`（公司规范快照）+ `created_user_id` / `updated_user_id`（不可变身份锚点），并保留 `deleted_at` 做软删时间；见 `store/model.py` 的 `TimestampMixin` 与 `docs/plan-v1.md` 实现记录 01。

## 开发

```bash
uv sync                                  # 安装依赖（含 dev 组）
uv run pytest                            # 跑测试
uv run ruff check .                     # lint
uv run ruff check . --fix               # 自动修复
uv run pre-commit install               # 装 pre-commit 钩子
```

`migrations/` 被 ruff 排除（已应用的迁移是施工记录，不应改写）。

## 已知限制 / 后期迭代

- 单进程内存态：`runtime.py` 的会话锁是 `asyncio.Lock`，只在单进程内有效；多 worker 部署需换成分布式锁。
- 可观测性：目前只有 structlog 日志；指标埋点（`/api/metrics`）与 Grafana 面板属后期迭代项，不阻塞主线。
- 单用户定位：不做多用户权限与租户隔离（见 `docs/plan.md` 边界决策）。
