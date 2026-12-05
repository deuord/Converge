# 第一版：对话基座（✅ 已实现）

> [← 返回总览](plan.md)

## 1.1 目标与切片路线
最小可用对话助手:打字下指令 → DeepSeek 流式回复 → 保持上下文。文件/命令/ReAct/文档都暂不做。

核心原则:先练"流式 + 记忆"两个基本功,会话列表和 UI 是壳,壳最后套。

切片顺序:

| 切片 | 内容 | 验收 |
| --- | --- | --- |
| v1.0 | CLI 流式 + 多轮记忆(不碰 Web) | 终端连续对话,追问"刚才我说了什么"能答上 |
| v1.1 | FastAPI + 实时通道(HTTP + SSE),把 CLI 的逻辑搬上 Web | 流式多轮对话,连接可断可换 |
| v1.2 | 会话管理:列表 / 历史 / 新增(CRUD) | 多会话并存、可切换 |
| v1.3 | 前端 UI(仿 trae-work/codex) | 并入 v3,协议长全后再画 |
v1.3 不单独排期:v2 加 confirm + tool_call 协议,v3 加 plan 协议,等协议长全后和 v3 前端一起做,现在画 UI 必然返工。

架构纪律(CLI 先行的目的):runner 与传输层无关。 runner 只产出事件流(AsyncIterator[Event]),CLI 和 HTTP/SSE 都是它的 renderer:

runner:追加用户消息 → 跑 ReAct → yield 事件(chunk / done / error;v2 扩 tool_call / confirm_request / ask_user 事件;v3 扩 plan)
CLI renderer(v1.0):消费事件,打印终端;遇 confirm_request / ask_user → 读一行 → 调 resume_turn 续跑
SSE renderer(v1.1,协议[见 2.5](plan-v2.md)):消费事件,序列化成 SSE 的 data: 推送;前端收到 confirm_request / ask_user 弹框,再发一次 POST 续跑
两侧 renderer 都不看 runner 内部:runner 遇"需要用户输入"就把断点写进 session.pending 并结束本段,绝不挂起等回答([见 2.5](plan-v2.md))
传输选型(v2.1 修正):v1.1 原方案是 WebSocket,理由是"确认流程要服务器主动推 + 客户端回,SSE 单向凑不了"。这个理由不成立——确认不需要长连接。业界标准做法是"回合状态落服务端 + 断点后新请求续跑",全程普通 HTTP + SSE:

OpenAI Assistants:Run.status 转 requires_action → submit_tool_outputs(新请求)
LangGraph:interrupt 后进程退出,checkpoint 落库 → 带同一 thread_id 重新 invoke
Eino:interrupt / resume,同一思路
改的理由:长连接要粘性会话 / 心跳 / 重连 / 多实例广播,SSE 走标准 HTTP,CDN / 网关 / 鉴权 / 限流 / 重试全部白拿;而且连接可断可换,断点存在服务端,重连后拉一次会话状态就能接着答。原 WebSocket 端点(v1.1 产出)在 v2.1 被 SSE 端点替换。

## 1.2 技术栈
语言:Python 3.12+
LLM:OpenAI 兼容协议(当前默认 mimo-v2.6-flash,可选 DeepSeek-V4.1-Flash-1017)
CLI(v1.0):标准库 asyncio;rich 可选(流式 Markdown 渲染,不上也行)
后端(v1.1 引入):FastAPI。流式输出用 HTTP + SSE(StreamingResponse + text/event-stream);确认 / 提问不靠长连接,走"断点 + 新请求续跑"([见 2.5](plan-v2.md))。原 WebSocket 端点已在 v2.1 替换
前端(v1.3,并入 v3 做):Web,仿 trae-work/codex 样式(独立生成,不在本方案展开)
依赖管理:uv
存储:PostgreSQL(docker compose 起服务,宿主机端口 5434)+ SQLAlchemy ORM + Alembic 迁移;不做内存占位过渡,业务数据(会话历史/断点/最近访问)直接落库
配置:pydantic-settings(BaseSettings)统一读 models.yaml + .env + env 覆写,类型安全、漏配时启动报错;不裸 os.getenv
日志:structlog + Python 标准 logging,JSON 格式输出;日志级别 INFO/WARNING/ERROR 自动分级;不手写 jsonl 文件
LLM 重试:llm/chat_stream.py 层对 429(限流)/5xx(服务端错误)/超时 指数退避重试(3 次),400/401/403 不重试(参数错误/鉴权失败重试无用)
## 1.3 目录结构
v1.0 先建(路线调整:原计划 CLI 先行,已砍——CLI 与 FastAPI 做双份渲染层是重复心智,直接做 Web 传输层;runner 传输无关的架构纪律不受影响):

mini-agent/
├── app/
│   ├── __init__.py
│   ├── cli.py                # 已砍:CLI 路线取消(见上方路线调整注)
│   ├── common/
│   │   └── events.py         # 事件类型(chunk/done/error),service 与传输层的契约
│   ├── service/
│   │   ├── chat_service.py   # 核心:收消息 → 调 LLM → yield 事件(禁止 print / 传输层调用)
│   │   └── runtime.py        # 运行时 Session(lock / messages / pending)+ 进程内注册表
│   ├── llm/
│   │   ├── __init__.py
│   │   └── openai_compat.py  # OpenAI 兼容流式调用(DeepSeek 走这个),直读 config;不设 base 抽象/factory(单 provider,避免过度设计)
│   ├── config/
│   │   ├── __init__.py
│   │   ├── settings.py         # pydantic-settings BaseSettings:读 models.yaml + .env + env 覆写;类型安全,漏配启动报错
│   │   └── models.yaml         # 多模型配置(默认 + 可选列表);用户可自加模型(Cursor/Trae/WorkBuddy 风格,对话时选)
│   └── store/
│       ├── __init__.py
│       ├── db.py             # PostgreSQL 连接层:engine + SessionLocal + get_db
│       ├── model.py          # SQLAlchemy ORM 模型(Alembic autogenerate 的来源)
│       └── session_store.py  # SessionStore:PostgreSQL 读写(历史/断点)
├── configs/
│   └── models.yaml
├── migrations/               # Alembic 迁移(env.py + versions/,表结构变更唯一入口)
├── alembic.ini               # Alembic 配置(连接串与 store/db.py 保持一致)
├── docker-compose.yml        # PostgreSQL 服务(postgres:18,宿主机端口 5433)
├── docs/
│   ├── commit/               # 提交记录
│   └── doc/plan.md           # 本文档
└── pyproject.toml
v1.1 新增:

app/
├── main.py                # FastAPI 入口,lifespan,挂载路由
└── api/
    ├── __init__.py
    ├── routes_chat.py     # HTTP + SSE:POST /api/chat、POST /api/chat/resume(v1.2 加建会话 / 列表端点)
    └── routes_health.py   # GET /api/health
v1.3 新增 web/(前端,并入 v3 做)。

v2.0 新增 app/tools/(registry 注册中心 + 各工具模块,每个工具一个文件、自带 register)和 app/obs.py(观测埋点,[见 1.6](plan-v1.md))。测试统一放 tests/ 目录,进仓库、进 CI([见 6.1](plan-common.md))。日志用 structlog 标准输出 + 可配置文件输出,不手写 metrics.jsonl。

实际落地结构(v1 对话基座已实现,与上面早期规划的差异在此说明——以下为准):

converge/
├── config/
│   ├── setting.py          # 注意是单数 setting(规划写 settings);函数名 get_setting(无 s)
│   ├── models.yaml         # 在 config/ 下,不是规划的 configs/
│   └── models.example.yaml
├── common/
│   ├── event.py            # 单数(规划写 events.py);含六种事件 + Event 类型别名
│   ├── logging.py          # setup_logging + RequestLogMiddleware
│   ├── response.py         # ok/fail/envelope + 全局异常处理器
│   └── pagination.py       # PageQuery / parse_sort / paginate(白名单排序+分页底座)
├── llm/
│   └── chat_stream.py      # 原规划 openai_compat.py,改名 chat_stream;保留独立 llm/ 层
├── store/
│   ├── db.py               # engine / SessionLocal / get_db / ping
│   ├── model.py            # ORM 模型(Base / SessionRow / Message / RecentFile)
│   └── session_store.py    # SessionStore:create/get/delete/list/list_messages/save_pending/save_title/append_message
├── service/
│   ├── runtime.py          # RuntimeSession(内存状态袋:lock/messages/pending)+ get_or_create
│   ├── chat.py             # run_turn:传输无关的事件流生产者
│   └── session.py          # SessionService:业务编排(排序白名单/分页/标题)
├── router/                 # 取代规划的 api/;路由注册与实现同文件,注册集中在 _register()
│   ├── chat.py / health.py / session.py
│   ├── schema.py           # 传输契约(ChatRequest/SessionOut/MessageOut 等),从各 router 抽出
│   └── sse.py              # SSE 帧编码(sse(data))
├── main.py                 # FastAPI 入口(lifespan/日志中间件/异常处理器/挂路由)
├── migrations/ + alembic.ini + Makefile   # Alembic 迁移 + 命令集中管理
├── docker-compose.yaml     # PostgreSQL 18,宿主机端口 5434(规划 5433 被占用)
├── tests/                  # pytest:单元 + 集成(LLM 用假流替换),38 个用例
└── docs/plan.md            # 本文档
命名说明:RuntimeSession / SessionRow 的改名是为消除"SQLAlchemy Session / ORM Session / 内存 Session"三处同名冲突。

## 1.4 模块职责
config/:pydantic-settings BaseSettings(setting.py)读 models.yaml + .env + env 覆写,类型安全,漏配启动报错;get_setting() 单例(单数命名,[见 1.3](plan-v1.md) 实际落地结构)
store/session_store.py:SessionStore,PostgreSQL + SQLAlchemy 实现,表结构由 Alembic 迁移管理;会话历史 / 断点全落库,重启不丢、多进程共享(动机:内存态多 worker 进程不共享、重启丢历史)
llm/chat_stream.py:chat_stream(messages, model, tools) -> AsyncIterator,OpenAI 兼容流式调用,直读 config,不设抽象层/factory(单 provider)
common/event.py:事件数据类型(chunk / done / error等六种),service 与传输层之间的唯一契约;v2 扩 tool_call / confirm_request / ask_user 事件(confirm 与 ask_user 也是事件,不走回调,[见 2.5](plan-v2.md)),v3 扩 plan
service/runtime.py:RuntimeSession 运行时数据结构(lock 会话锁 / messages 上下文快照 / pending 断点)+ get_or_create 进程内注册表(以 session_id 为键;锁是协程级 asyncio.Lock,同会话并发请求串行);存储逻辑在 store/session_store.py
service/chat.py:传输无关。run_turn 追加用户消息 → 跑 ReAct → yield 事件;需要用户输入时把断点写进 session.pending 并结束本段;resume_turn 从断点续跑。代码里不允许出现 print / 任何传输层调用。实际落地为单数 chat.py(规划写 chat_service.py)
cli.py(v1.0,已砍):CLI 路线取消,渲染层只做 FastAPI/SSE;其职责由 router/chat.py 承接
router/chat.py(v1.1):HTTP + SSE 端点 POST /api/v1/chat → 调同一个 runner → 事件转 SSE data: 推回;实际落地为 router/ 目录(规划写 api/routes_chat.py),注册集中在 _register(),schema/sse 抽到 router/schema.py、router/sse.py
obs.py(v2.0,规划项,当前未实现):log_event(type, **fields) 写 logs/metrics.jsonl + 内存计数,/api/metrics 聚合([见 1.6](plan-v1.md))
## 1.5 关键数据结构
config/models.yaml
default: mimo-v2.6-flash
models:
  - name: mimo-v2.6-flash
    provider: mimo
    base_url: https://api.xiaomimimo.com/v1
    api_key: ${MIMO_API_KEY}
    model: mimo-v2.6-flash
  - name: DeepSeek-V4.1-Flash-1017
    provider: deepseek
    base_url: https://api.deepseek.com
    api_key: ${DEEPSEEK_API_KEY}
    model: deepseek-flash
  # 预留多模型,用户自加
Message
class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str
v2 扩展:role 增加 "tool",assistant 消息需携带 tool_calls 字段([见 2.7](plan-v2.md) 第二坑)——v2.0 改 function calling 时一起扩 Message,否则 tool 结果没有合法的载体。

事件协议(runner → renderer)
v1 三种事件(v2 扩 tool_call / confirm_request / ask_user;v3 扩 plan):

class ChunkEvent(BaseModel):
    type: Literal["chunk"]
    content: str

class DoneEvent(BaseModel):
    type: Literal["done"]

class ErrorEvent(BaseModel):
    type: Literal["error"]
    message: str
v2.1 新增:

class ToolCallEvent(BaseModel):
    type: Literal["tool_call"]
    step: int
    name: str
    args: dict
    result: str

class ConfirmRequestEvent(BaseModel):
    type: Literal["confirm_request"]
    step: int
    tool_call_id: str      # 关联键就是它,不再另造 confirm_id([见 2.5](plan-v2.md))
    cmd: str
    cwd: str
v2.2 新增:

class AskUserEvent(BaseModel):
    type: Literal["ask_user"]
    step: int
    tool_call_id: str      # 同上,兼作 question_id
    question: str
    options: list[str] | None = None
    timeout_seconds: int
关键:confirm / ask_user 也是事件,不是回调(v2.1 修正)。runner yield 出 confirm_request / ask_user 后立即结束本段,不挂起等;答案由调用方通过 resume_turn(session, answer) 作为新的一次调用送回
CLI renderer 直接打印,遇这两个事件读一行后调 resume_turn
SSE renderer 包上 session_id 放进 data:
HTTP + SSE 消息协议(v2.1)
POST /api/chat(发一条用户消息):

{"session_id": "xxx", "content": "把 docs 里的图片归到一个子目录"}
POST /api/chat/resume(提交对断点的回答):

{"session_id": "xxx", "tool_call_id": "call_abc", "kind": "confirm", "approve": true}
{"session_id": "xxx", "tool_call_id": "call_abc", "kind": "ask_user", "status": "answered", "answer": "账号密码"}
两个端点都返回 SSE 流(text/event-stream),每行 data: {json}\n\n:

| SSE data 事件 | 说明 |
| --- | --- |
| {"type":"session","session_id":"xxx"} | 仅新建会话时先发一条,前端记住它 |
| {"type":"chunk","content":"你"} | 流式文本 |
| {"type":"tool_call",...} | 工具执行完毕 |
| {"type":"confirm_request",...} | 本段到此结束,等前端 POST /resume |
| {"type":"ask_user",...} | 同上 |
| {"type":"done"} | 本段正常答完 |
| {"type":"error","message":"..."} | 出错 |
前端注意:EventSource 只支持 GET,所以要用 fetch + ReadableStream 读 SSE(或 fetch-event-source)
断点存服务端,所以流断了不影响续答:重连后 GET /api/sessions/{id} 拿到 pending,重新弹框即可

> 1.6 可观测性（全程贯穿）属跨版本约定，已移至 [plan-common.md](plan-common.md)。

## 1.7 任务清单
v1.0:CLI 流式 + 多轮(本周,不碰 Web)

脚手架:uv init + 目录结构,python -m app.cli 能启动

配置:pydantic-settings BaseSettings(实际 setting.py)+ models.yaml 多模型配置(默认 + 可选列表,用户可自加)+ .env + env 覆写;注:参考项目曾因 httpx2/httpcore2 流关闭 bug 钉 openai 1.x,本实现实际用 openai>=3.60.0,流式调用已联调验证通过

LLM 客户端:OpenAI 兼容实现(默认 mimo,可选 DeepSeek),流式 AsyncIterator(chat_stream;base 抽象不做了——单 provider,加了是过度设计,[见 1.2](plan-v1.md) / [见 1.3](plan-v1.md))

Session:Session 数据结构 + SessionStore(PG 实现),创建 / 读取 / 追加

events + runner:收消息 → 调 LLM → yield chunk/done/error,完整回复落回 session

SSE 渲染循环(原 CLI 渲染循环,已随路线调整改为 Web):请求进 router → runner → SSE 帧推回(runner 里不写 print)

联调验收:终端多轮对话连续
v1.1:FastAPI + 实时通道

FastAPI 脚手架:hello world + lifespan + 挂载路由

实时通道路由:收消息 → 调同一个 runner → 事件转 JSON 推回(原 WebSocket 实现,v2.1 已替换为 HTTP + SSE,[见 2.5](plan-v2.md))

健康检查:GET /api/health 返回 LLM 配置可用性

验收:连上通道,流式多轮对话
v1.2:会话管理(CRUD)

SessionStore 加 list / get / create

支持指定 / 新建 session_id(必要时加 POST 建会话端点)

验收:多会话并存,历史可拉取、可切换
v1.3:前端 UI(并入 v3)

仿 trae-work/codex 对话 UI,读 SSE 渲染流式 token

与文件面板、命令确认弹窗、plan/tool_call 过程展示一并设计实现([见 3.2](plan-v3.md) ③)
## 1.8 验收
v1.0(核心验收,CLI 即可):终端启动 → 输入"你好" → 流式回复逐字出现 → 追问"刚才我说了什么" → 能答上
v1.1:curl -N 看 SSE 流,同等多轮流式效果(原 wscat 走 WS,端点已在 v2.1 替换)
v1.2:能新建、切换、列出多个会话,历史消息不丢

---

## 实现记录（补细节区）

> 本节记录相对原规划的实际落地决策与偏差，随实现推进持续补充。

### v1 实际决策

1. **审计字段从五件套扩到七件套**：在公司规范五件套 `created_at` / `updated_at` / `created_user_nickname` / `updated_user_nickname` / `deleted_at` 基础上，新增 `created_user_id` / `updated_user_id`（ nickname 两个**仍保留**，两者并存——代码注释写明"七件套是公司规范，一张业务表都不能漏"）。用户名可修改，只靠 nickname 审计会失真，故补上不可变的 user_id 作锚点。库中没有 users 表（多用户权限明确不做），故不加外键，留空。`deleted_at` 保留（审计删除时刻，优于 `is_deleted` 的 0/1）。
2. **主键用 `Identity(always=True)` 写进 model.py**：SQLAlchemy autogenerate 原生生成 `GENERATED ALWAYS AS IDENTITY`，迁移脚本零手改。早期靠 autogenerate 出 BIGSERIAL 再手工补 SQL，已废弃——意图写进唯一真相源（model.py）才是正解。
3. **删掉 `session.model`，模型归属下沉到 `message.model`**：session.model 只在建会话时写入、没人读，真正的模型选择是每次请求带 `ChatRequest.model`。前端 SessionSummary.model 声明也删了，复用不受影响。用增量迁移 `8bbc8f1ef7f6_auto` 加列/删列，没重建表。
4. **router 注册集中 + schema/sse 拆分**：每个路由文件里 `_register()` 在上、handler 在下、末尾调用，像 Go gin 那样"路由排一排"。入参/出参抽到 `router/schema.py`，SSE 编码抽到 `router/sse.py`。`_stream` 留在 chat.py（搬去 service 会破坏传输无关）。
5. **logger 逐文件写 `structlog.get_logger(__name__)`**：`__name__` 是日志来源标识，抽成公共 logger 会让所有日志都显示成公共模块名（或得靠 inspect 查栈，慢且魔法）。唯一清掉的是 router/session.py 里没用到的那行。
6. **SSE 首帧发 `session` 事件带 session_id**：新建会话时前端还不知道 id，首帧告知，后续 chunk / done 靠它对应。
7. **测试 38 个用例**：pytest + httpx + ruff + pre-commit，LLM 用假流替换；`[tool.ruff]` 排除 migrations（已应用的施工记录不改）、忽略 UP040（保留 `Event: TypeAlias` 写法，PyCharm 对 PEP695 语法识别不稳）。
8. **SQLAlchemy `expire_on_commit=False`**：`sessionmaker` 显式设 False + `autoflush=False`（`autocommit` 是 2.x 废弃 no-op，省掉）。默认的 True 会在 commit 后 expire 所有属性，FastAPI `get_db()` 依赖模式下响应序列化发生在 session 关闭后，访问已 expire 的对象抛 `DetachedInstanceError`；False 保留提交时快照，序列化安全，要最新值手动 refresh。
9. **WS → HTTP + SSE、传输无关 runner**：v1.1 原定 WebSocket，v2.1 修正为全程 HTTP + SSE（见 [plan-v1.md](plan-v1.md) 1.1、[plan-v2.md](plan-v2.md) 2.5，ADR-0002 见 [plan-common.md](plan-common.md) 6.6）；业务逻辑抽成传输无关 runner，service 产事件流、HTTP 层只转 SSE（架构背景，来源参考项目 plan）。
