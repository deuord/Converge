# 第二版：ReAct + 文件 + 命令执行

> [← 返回总览](plan.md)

> **已完成版本的记录，只增不改**：新踩坑在「实现记录」末尾追加编号；要推翻已有结论就新增一条「修正 #NN」，不覆盖原文。

## 2.1 目标
让 agent 能在对话里读写文件、跑命令(带确认),并且跑在 ReAct 循环上:LLM 决策 → 调 tool → 观察结果 → 再决策 → 直到完成,能自主多步干完一件事(读文件 → 改文件 → 跑验证)。

单步版和循环版代码量几乎一样(只差一个 while + max_steps),直接上循环,不留半成品。

切片路线:

| 切片 | 内容 | 验收 |
| --- | --- | --- |
| v2.0 | 读文件最小闭环:工具注册 + read_file + function calling + ReAct 循环 + 观测埋点 | 对话"读一下 ./docs/doc/plan.md" → 循环跑通 |
| v2.1 | 补文件工具 + 命令确认:write/edit + run_command + confirm | 文件改写、命令确认可用 |
| v2.2 | 澄清提问:ask_user 工具 + 协议 + prompt | 提问澄清可用(三态+超时) |
| v2.3 | 多步串联联调 | 2.9 多步串联场景跑通（三场景需要 v3 工具,留到 v3.3） |
| v2.4 | 收尾:PostgreSQL 落库 recent_files + /api/metrics 聚合端点 | 重启后最近访问可查;/api/metrics 有数据 |
## 2.2 新增能力
ReAct 主循环
service/chat_service.py 改造:LLM 决策 → 调 tool → 观察结果 → 再决策 → 直到完成
终止条件:LLM 不再返回 tool_calls(给最终回复)或达到 MAX_STEPS(硬上限,防死循环;从配置读,默认 6,agent_max_steps)
中间步骤(tool_call)实时推前端,可见执行过程
文件工具
read_file(path) -> content
write_file(path, content)
edit_file(path, old_str, new_str) — 精确字符串替换
list_dir(path=".") — 列目录(只读、结构化、免确认);查看目录结构首选它。命令粒度的只读分级走"结构化工具 ＋ 严格白名单"两层(裸 startswith 前缀匹配会被 ls;rm 注入绕过,白名单用 shlex 分词+拒元字符),见 ADR-0004 决策7
list_recent_files(limit=20) — 查最近访问(做法见"最近访问记录")
命令执行
run_command(cmd, cwd) — 危险/写/复合命令执行前必须过确认:runner 存断点并结束本段,用户在界面上点 y/n 后由 resume_turn 续跑([见 2.5](plan-v2.md)),确认通过才执行
只读命令白名单自动放行(免确认,command.py: is_auto_approved):只认"单条简单只读命令"——拒一切 shell 元字符(;|&<>\$()/换行)、shlex 分词后程序名精确匹配只读集合(ls/cat/grep/find/head 等)、git 限只读子命令(status/log/diff/show/blame/ls-files)、find 禁-exec/-delete` 等;拿不准一律要确认(漏判不可接受、误伤可接受)。定位是减扰不是安全边界,沙箱以后做。31 条注入绕过用例已验证,见 ADR-0004 决策7
执行超时 30s（工具自己的超时,与"确认等待永不超时"是两件事）
工作目录无限制,非白名单命令每次确认兜底
澄清提问（ask_user）
ask_user(question, options=None) — Agent 在以下场景主动向用户提问：
需求歧义：登录功能用账号密码 / 手机号 / OAuth？
多方案决策：找到 3 个匹配文件，用哪个？
缺少关键信息：你要处理哪个文件？（用户没说清路径）
错误恢复：工具连续失败后求助用户（agent 决定要不要问，不是 runner 兜底）
三态+超时响应：answered（用户给出回答）/ declined（用户拒答，Agent 应用默认值继续）/ cancelled（用户取消整个任务）/ timeout（超时未响应，Agent 自行决策）
超时控制：可配置（默认 5 分钟），惰性判定（断点里存 expires_at，resume_turn 时比对当前时间，不用定时器；[见 2.6](plan-v2.md)）；超时后返回 timeout 状态，Agent 自行判断用默认值继续或中止
防止滥用：系统 prompt 限制最多问 2-3 个问题，要求先充分检索上下文再提问，避免挤牙膏式追问；同时引导"连续 2 次同工具失败后再考虑 ask_user 问用户怎么处理"（不是 runner 自动兜底——是否问由 LLM 决策）
多 ask_user 串行约定：一段只问一个，答完 agent 再决定下一个问不问（多回合 ReAct）。不要一次返回多个 ask_user calls 让前端批量弹——LLM 看到 P1 答案后可能改变 P2 的问法甚至取消 P2。当前 runner 实现天然就是这套（一个 ask_user 就 yield return 结束本段，[见 2.6](plan-v2.md)）
执行路径特殊：与普通工具不同，ask_user 不直接执行，由 runner 层拦截后存断点并结束本段，等外部输入后由 resume_turn 续跑
最近访问记录
工具契约:list_recent_files(limit=20) — 查最近被 read/write/edit 过的文件,按时间倒序
直接落库(不做内存 deque 过渡):
底层读写 recent_files 表(SQLAlchemy 模型 + Alembic 迁移建表,[见 2.4](plan-v2.md)),read/write/edit 执行成功时 insert 一条(path / op / accessed_at)
list_recent_files 按 accessed_at 倒序取前 limit 条;不做去重(同一文件访问多次就是多条)
跨重启保留;工具签名与模型看到的 description 不变
模型切换（与 Cursor/Trae/WorkBuddy 一致）
前端模型选择器 → 选中模型名作为请求参数 → Session.model 字段记住
chat_stream(messages, model=None) 的 model 参数已就位;run_turn 加 model 透传即可
后端透传放 v2.4,前端选择器放 v3.2
流式取消（stop）
用户中途点"停止":中断当前 LLM 流,终止 ReAct 循环;已生成内容照常落历史（persist partial,[见 2.5](plan-v2.md) / ADR-0003）
不需要 runner 暴露 cancel() API(v2.1 修正):取消就是客户端把请求断掉——CLI 是 Ctrl+C、SSE 前端是 abort fetch。CancelledError 直接打进正在跑的那段生成器,由 _react 的 finally 保半截正文 + 补 tool 占位([见 2.7](plan-v2.md))。原来那套"runner 握一个取消句柄"是 WebSocket 时代的残留:WS 要服务器握着连接去取消后台 run,SSE 里请求本身就是那个 run
落地:v2.4 只做两条取消路径(CLI Ctrl+C / SSE abort)的端到端验证(见 v2.4 任务4),能力已随 SSE 天然具备;前端"停止"按钮放 v3.2
## 2.3 目录新增
app/
├── service/
│   └── chat_service.py        # 改造:单次调 LLM 改为 ReAct 循环
├── tools/
│   ├── __init__.py
│   ├── registry.py            # 工具注册中心(v3 文档工具也用这个)
│   ├── file.py                # read/write/edit/list_recent
│   ├── command.py             # run_command(带确认流)
│   └── ask_user.py            # 澄清提问工具(runner 层拦截，不直接执行)
├── store/
│   ├── db.py                  # PostgreSQL 连接层:engine + SessionLocal + get_db
│   └── model.py               # SQLAlchemy ORM 模型(Alembic autogenerate 的来源)
## 2.4 数据库 Schema(PostgreSQL + Alembic)

存储选型:业务数据(会话历史 / 断点 / 最近访问,后续加向量)全部落 PostgreSQL,不再用 SQLite 单文件。表结构由 SQLAlchemy ORM 模型(store/model.py)定义,Alembic 迁移管理,不手写 DDL:

uv run alembic revision --autogenerate -m "..."   # 按模型差异生成迁移脚本
uv run alembic upgrade head                       # 应用到库

落地载体(已就位):docker-compose.yaml 起 PostgreSQL 18(宿主机端口 5434;5433 被参考项目的容器占用)+ store/db.py(engine + SessionLocal + get_db)+ migrations/ + alembic.ini。连接串单一来源:alembic 的 sqlalchemy.url 与 store/db.py 的 DATABASE_URL 保持一致(env.py 可直接复用 store.db.engine),避免两处漂移。

表参考(实际以迁移脚本为准):

统一规范:所有业务表七件套必备(TimestampMixin 继承):
  - created_at / updated_at TIMESTAMPTZ NOT NULL(自动填)
  - created_user_nickname / updated_user_nickname VARCHAR(64) NULL + created_user_id / updated_user_id VARCHAR(64) NULL(审计用,单用户暂不填)。七件套=公司规范五件套(nickname 两个保留)+新增的 user_id 两个;用户名可修改,故补上不可变的 id 作审计锚点,两者并存而非替换;本项目无 users 表(多用户权限明确不做),故不建外键、留 NULL
  - deleted_at TIMESTAMPTZ NULL(软删:NULL=存活,非 NULL=已删除时刻 UTC;查询统一 WHERE deleted_at IS NULL)
  为什么 deleted_at 比 deleted(0/1)好:能审计"什么时候删的";查询稍麻烦但换了审计能力,公司规范选前者。
  主键统一 id BIGINT GENERATED ALWAYS AS IDENTITY:用 SQLAlchemy 的 Identity(always=True) 写进 ORM 模型,alembic autogenerate 原生生成,无需事后手改迁移脚本([见 2.4](plan-v2.md) 存储基建)。

CREATE TABLE recent_file (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id VARCHAR(24) NOT NULL REFERENCES session(session_id) ON DELETE CASCADE,  -- 最近访问记录绑定到会话(会话 = 实际上的工作区/上下文边界)
    path TEXT NOT NULL,
    op VARCHAR(16) NOT NULL,                              -- read / write / edit
    accessed_at TIMESTAMPTZ NOT NULL DEFAULT now(),        -- 业务时间:访问发生时刻
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_user_nickname VARCHAR(64),                    -- 审计:公司规范保留(用户名可改)
    updated_user_nickname VARCHAR(64),                    -- 审计:公司规范保留(用户名可改)
    created_user_id VARCHAR(64),                          -- 审计:创建用户 id(不可变,补 nickname 之不足作锚点)
    updated_user_id VARCHAR(64),                          -- 审计:最后更新用户 id
    deleted_at TIMESTAMPTZ                                 -- 软删除:NULL=存活,非 NULL=已删除
);
CREATE INDEX idx_recent_files_session_accessed ON recent_file (session_id, accessed_at);  -- 配 list_recent_files 的 WHERE session_id=? ORDER BY accessed_at DESC LIMIT 20;左前缀过滤+第二列排序

CREATE TABLE session (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,  -- 技术主键,公司规范所有业务表必有
    session_id VARCHAR(24) NOT NULL UNIQUE,              -- 业务键,应用侧生成(uuid4().hex[:12]),暴露给前端/日志/API
    pending JSONB,                                       -- 回合断点([见 2.5](plan-v2.md) / [见 2.6](plan-v2.md)),NULL = 无断点;整存整取,一个会话同时只有一份,留这里
    title VARCHAR(64),                                   -- 会话标题:首轮用户消息截断生成,仅展示用
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_user_id VARCHAR(64),                         -- 审计:创建用户 id(不可变)
    updated_user_id VARCHAR(64),                         -- 审计:最后更新用户 id
    deleted_at TIMESTAMPTZ                               -- 软删除:NULL = 存活;非 NULL = 已删除时刻 UTC
);
-- 注:原方案的 model VARCHAR(64) 列已删除(迁移 8bbc8f1ef7f6)——模型实际按每次请求切换(ChatRequest.model),会话级绑定是伪需求;模型归属下沉到 message 表。前端 SessionSummary.model 声明不再使用,前端无需改动。

CREATE TABLE message (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id VARCHAR(24) NOT NULL REFERENCES session(session_id) ON DELETE CASCADE,
    role VARCHAR(16) NOT NULL,                              -- system / user / assistant / tool
    content TEXT,                                           -- 消息正文(tool_call / tool 结果都放这里;assistant 有 tool_calls 时 content 可能为空)
    seq INTEGER NOT NULL,                                   -- 会话内序号,排序用它不用 id(删除/补录时 id 不连续)
    model VARCHAR(64),                                      -- 产生该条消息时用的模型(从 session 下沉而来,见 session 表注)
    tool_calls JSONB,                                       -- assistant 的工具调用列表,v2 起有值
    tool_call_id VARCHAR(64),                               -- role=tool 时指向对应的 tool_call.id
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_user_id VARCHAR(64),                            -- 审计:创建用户 id
    updated_user_id VARCHAR(64),                            -- 审计:最后更新用户 id
    deleted_at TIMESTAMPTZ,                                 -- 软删除:NULL=存活,非 NULL=已删除
    UNIQUE(session_id, seq)                                 -- 防止同一会话内序号重复;PG 会自动建唯一索引,拼 prompt 的 ORDER BY seq 走它即可,不再另建 idx_messages_session_seq(冗余)
);
-- 注:不再单建 idx_messages_session_seq —— UNIQUE(session_id,seq) 自带的唯一索引已覆盖该查询,重复索引浪费写入/存储。

message.seq 生成策略(并发安全,应用层事务内完成):
  1. BEGIN;2. SELECT MAX(seq) + 1 FROM message WHERE session_id = ? FOR UPDATE;3. INSERT INTO message (session_id, seq, ...) VALUES (?, ?, ...);4. COMMIT;
  FOR UPDATE 锁行保证同一 session 并发下只有一个事务能读到 MAX(seq),另一个在锁上排队。代价:每个 session 同时只有一个事务能追加消息——但 asyncio.Lock 已经在协程层串行了(§2.5),FOR UPDATE 只是给 DB 层一个兜底,双保险。
  为什么不用 DB 序列?一个 session 一个序列太散、清理麻烦(会话删了序列没人收)。

sessions 软删除(为什么不用硬删):
  - 桌面助手,用户误删对话历史无法恢复(LLM 对话记录很珍贵)
  - 真清理用定时任务扫 deleted_at > 30 天前的 → 硬删
  - 所有业务表七件套 created_at/updated_at/created_user_nickname/updated_user_nickname/created_user_id/updated_user_id/deleted_at 必备(TimestampMixin 继承),一张都不能漏
  - messages 表也有 deleted_at 列但 session 软删时 messages 自然不可见,级联硬删留着给定时任务用

为什么 messages 独立表而不是 JSONB 整存:
  - 上生产的对话产品(元宝 / DeepSeek App / ChatGPT)全是独立消息表,支持分页加载 / 单条编辑 / 跨会话搜索 / 消息级埋点
  - JSONB 整存适合 agent 框架内部 checkpoint(LangGraph / OpenAI Threads),但要上生产必须拆
  - pending 留在 sessions:一个会话同时只有一份断点,整存整取,跟消息不是一个粒度

SQLite 时代"epoch REAL 代替 TIMESTAMP(UTC 字符串转本地差 8 小时)"的规避手段不再需要:PG 的 TIMESTAMPTZ 内部统一存 UTC、按会话时区渲染。
## 2.5 命令确认协议(HTTP + SSE)
核心原则:确认不挂起连接。 runner 遇到需要确认的命令时,把断点写进 session.pending 并结束本段;用户回答后由新的一次请求(POST /api/chat/resume)续跑。全程普通 HTTP,没有长连接。

断点数据结构(挂在 Session 上)
session.pending = {
    "kind": "confirm",              # confirm | ask_user
    "step": 2,                      # 第几轮(1-based,用于 MAX_STEPS 计数与恢复)
    "call_index": 1,                # 待处理的 call 在本步 calls 里的下标
    "calls": [...],                 # 本步全部 tool_calls(恢复时直接复用,不从历史反解析)
    "tool_call_id": "call_abc",     # 待处理的这个(兼作确认回执的关联键)
    "name": "run_command",
    "args": {"cmd": "ls ~/Documents", "cwd": "."},
    "created_at": 1234567890.0,
    "expires_at": None,             # 仅 ask_user 有值;confirm 永不超时
}
一个会话同时只有一个活跃回合,所以挂在 Session 上够用,不需要独立 Turn/Run 对象
断点本身就是"历史合法"的:此时 messages 里已有 assistant(带 tool_calls) 和前面已执行 call 的 tool 结果,只差当前这个 call 的结果
命令确认(confirm)
runner 侧:

if c["name"] == "run_command":
    session.pending = {...}                    # 存断点
    yield ConfirmRequestEvent(step=..., tool_call_id=c["id"], cmd=..., cwd=...)
    return                                     # 结束本段,不执行
后端 → 前端(SSE):

{"type": "confirm_request", "session_id": "xxx", "tool_call_id": "call_abc", "step": 2, "cmd": "ls ~/Documents", "cwd": "."}
前端 → 后端(POST /api/chat/resume):

{"session_id": "xxx", "tool_call_id": "call_abc", "kind": "confirm", "approve": true}
关联键就是 tool_call_id,不再另造 confirm_id:它本来就是这个 call 的唯一标识,迟到 / 重发 / 串题天然由它挡住
确认永不超时（安全确认不能因为用户没及时点就自动放行）；用户不回答时断点一直挂着,前端重新打开也能看到
命令执行结果与其它工具统一走 tool_call 事件（结果在 result 字段，不再单独定义 command_output）:
{"type": "tool_call", "session_id": "xxx", "step": 1, "name": "read_file", "args": {...}, "result": "..."}
resume 的语义
| 回答 | runner 行为 | Agent 收到的 tool_result |
| --- | --- | --- |
| approve: true | 执行命令 | 命令输出 |
| approve: false | 不执行 | "用户拒绝执行该命令" |
| 没有 pending | 直接返回 error 事件 | — |
| 发新消息时已有 pending | 返回 error（"还有待处理的确认,请先回答"），不追加新消息 | — |
断线与一致性(为什么必须处理)
断在断点处（等确认 / 等提问）→ 断点已在 session.pending,可续:重连后 GET /api/sessions/{id} 看到 pending → 重新弹框 → resume
断在流式输出中 → 不回滚:user 消息保留,那半截已经生成、已经显示给用户的正文落盘成一条 assistant（尾部加"（回复已中断）"标记）。用户屏幕上看到的内容必须和历史一致——回滚等于"说过的话凭空消失",读起来就是 bug（业界一致做法,见 ADR-0003）
断在工具执行中 → 同样不回滚:已执行完的 tool 结果保留,还没拿到结果的那条 call 补占位结果（见下条）
一致性兜底:generator 被外部关闭时（GeneratorExit,比如前端断流）不走 except Exception,所以 finally 里要补一次检查——本轮最后一条 assistant(带 tool_calls) 若还有未配对的 call,补一条 tool 占位结果（"（中断，未执行）"）,否则下次请求直接 400（[见 2.7](plan-v2.md) 第二坑）
同一会话串行（v2.1 修正）:Session.lock(asyncio.Lock)保证一个会话同时只跑一个回合——并发的第二个请求在锁上排队(不报错,等前一段流结束),run_turn / resume_turn 共用同一把锁。没有它,两个回合会交错写 messages,后写的断点还会覆盖前一个
锁只管串行,不做去重:排队进来的重复提交(用户双击 / 前端重发)会真的再跑一遍,再花一次 token。真去重要靠前端带 request_id 服务端判重,排到 v3（前端一起做）；当前阶段接受这个边界
端到端形态(对照三家)
| 会话 | 回合状态 | 断点后续跑 | 流式 |  |
| --- | --- | --- | --- | --- |
| OpenAI Assistants | Thread | Run.status = requires_action | submit_tool_outputs（新请求） | SSE |
| LangGraph | Thread + checkpointer | checkpoint | 同 thread_id 重新 invoke | SSE |
| mini-agent | Session | session.pending | POST /api/chat/resume | SSE |
前端 UI(文件面板 / 确认弹窗 / tool_call 展示)并入 v3,v2 验收用 curl -N 看 SSE 完成。

## 2.6 澄清提问协议（ask_user，HTTP + SSE）
Agent 在 ReAct 循环中遇到需求歧义、多方案选择、缺少关键信息时，调用 ask_user 工具主动提问。与普通工具不同，ask_user 由 runner 层特殊拦截，存断点后结束本段，等用户回答再续跑（机制与 2.5 完全一致，只是断点 kind 不同）。

后端 → 前端（SSE）：

{
  "type": "ask_user",
  "session_id": "xxx",
  "tool_call_id": "call_abc",
  "step": 3,
  "question": "登录功能用哪种方式实现？",
  "options": ["账号密码", "手机号+验证码", "微信OAuth"],
  "timeout_seconds": 300
}
前端 → 后端（POST /api/chat/resume）：

{
  "session_id": "xxx",
  "tool_call_id": "call_abc",
  "kind": "ask_user",
  "status": "answered",
  "answer": "手机号+验证码"
}
关联键就是 tool_call_id（原设计里的 question_id 取消）：它就是这次工具调用的唯一标识，防串题天然成立
options：可选，建议答案列表。前端展示为按钮，用户可点选或输入自由文本
timeout_seconds：超时时间（默认 300s / 5 分钟）
三态+超时 status：

| status | 含义 | runner 行为 | Agent 收到的 tool_result |
| --- | --- | --- | --- |
| answered | 用户给出了回答 | 继续循环 | answer 字段内容 |
| declined | 用户拒绝回答这个问题 | 继续循环 | "用户拒绝回答此问题，请基于合理假设继续" |
| cancelled | 用户取消整个任务 | 写一条 tool 结果后结束本段 | "用户取消了整个任务"（随后 yield DoneEvent） |
| timeout | 超时未响应（惰性判定） | 继续循环 | "用户超时未响应（已等待 5 分钟），请基于合理假设继续，或中止任务等待用户回来" |
超时是惰性的,不用定时器（无状态化后的关键简化）：

存断点时算好 expires_at = now + timeout_seconds
resume_turn 进来先比对 now > expires_at → 直接按 timeout 处理（用户晚点才回答 = 超时）
GET /api/sessions/{id} 也回报 pending 是否已过期,前端据此不再弹框
不需要后台扫描任务、不需要 asyncio.wait_for、不占用内存——这是"断点落库"白拿的好处
超时后续跑路径（选 A：自动续跑，业界更主流；落地放 v3.2 前端）：

A. 自动续跑（OpenAI Assistants Run.expired / LangGraph checkpointer 超时 commit 都走这套）：前端在 GET /api/sessions/{id} 检测到 pending 已过期时，**自动发一次 POST /api/chat/resume（status=timeout）**让 agent 续跑——agent 收到 timeout 后自行决定用默认值继续或中止。用户回来看到的是结果而不是卡住的弹框
B. 等用户发新消息（Claude Code / Cursor / Codex CLI 走这套）：超时后 pending 标记过期但不动 agent；用户回来必须发新消息，agent 才会把 timeout 结果落历史再起新回合
选 A 的理由：B 要求用户明白"我得发条消息激活"，认知负担重；A 让用户回来看到的是已结束的结果，体验更顺
落地时序：超时判定 + resume API 已就位（v2.2），自动续跑的触发方在前端（v3.2 前端拉到过期 pending 时自动 POST）。v2 阶段（无前端）接受"超时后僵住"的边界，靠 curl 手动 resume 验证
⚠️ cancelled 也必须写 tool 结果：直接结束会留下 assistant(带 tool_calls) 没有配对 tool 消息的历史，下次请求直接 400（[见 2.7](plan-v2.md) 第二坑）。所以取消也要先 append 一条 "用户取消了整个任务"。

Runner 拦截机制：

ask_user 在注册形式上与普通工具一致（有 schema、能被 LLM 调用），但执行路径不同：

普通工具：  LLM 调 tool → registry.execute() → 立即返回结果 → 继续
ask_user：  LLM 调 tool → runner 检测到 ask_user → 存断点 + yield AskUserEvent → 结束本段
            用户回答 → POST /api/chat/resume → resume_turn 从断点续跑
实现方式：ReAct 循环里加一个 if c["name"] == "ask_user" 的分支，不走 registry.execute()。就一个 if，不引入额外抽象（当前只有 ask_user 一个"需要等用户"的工具，过度抽象是浪费）。

v2.1 修正：原设计的"统一输入通道（CLI 单常驻读线程 + 单 queue + 按状态分发）"整节删除。那套东西是为了解决"CLI 在等确认时还得同时接收新消息"的冲突；改成断点模型后 CLI 是一问一答（打印问题 → 读一行 → 发下一条请求），冲突自然消失，一个 input() 就够。

## 2.7 ReAct 循环伪代码(流式版 + 断点版)
必须统一流式(stream=True):非流式会丢掉 v1 的打字机效果(体验倒退)。边收边判断。

一次用户输入 = 一段或多段调用:遇"需要用户输入"就存断点并结束本段,用户回答后由 resume_turn 开新的一段。

async def run_turn(session, user_text, cfg=None):
    """第一段:追加用户消息后起跑"""
    async with session.lock:                 # 同一会话串行:并发的第二个请求在锁上排队,锁持到本段流结束([见 2.5](plan-v2.md))
        if session.pending:                  # 上个断点没答完,不许插新消息
            yield ErrorEvent(message="还有待处理的确认/提问,请先回答")
            return
        session.append("user", user_text)
        # aclosing 必须显式关:async for 在 break / 异常 / 外部取消时都不会自动关子生成器,
        # 那样 _react 的 finally(保半截正文 + 补 tool 占位)压根不会执行,只剩 GC 兜底=不确定
        async with aclosing(_react(session, cfg, step_start=1)) as gen:
            async for ev in gen:
                yield ev

async def resume_turn(session, answer, cfg=None):
    """后续段:从 session.pending 续跑"""
    async with session.lock:                 # 与 run_turn 同一把锁:续跑期间不许别的请求插队([见 2.5](plan-v2.md))
        p = session.pending
        if not p:
            yield ErrorEvent(message="没有待回答的断点")
            return
        if answer["tool_call_id"] != p["tool_call_id"] or answer["kind"] != p["kind"]:
            yield ErrorEvent(message="断点不匹配（可能已回答或已过期）")  # 迟到/重发/串题都在这挡住
            return
        session.pending = None
        # 先补上断点那个 call 的结果(结果可能是"命令输出"/"用户拒绝"/"timeout")
        result = await _resolve_answer(p, answer)  # 惰性超时也在这里判:now > expires_at → timeout
        session.messages.append(tool_msg(p["tool_call_id"], result))
        yield ToolCallEvent(step=p["step"], name=p["name"], args=p["args"], result=str(result))
        if _is_cancelled(p, answer):             # 用户取消整个任务
            yield DoneEvent(); return            # tool 结果已补,历史合法,直接收尾
        async with aclosing(_react(session, cfg, step_start=p["step"],
                                   calls=p["calls"], call_start=p["call_index"] + 1)) as gen:
            async for ev in gen:
                yield ev

async def _react(session, cfg, step_start, calls=None, call_start=0):
    max_steps = load_models().agent_max_steps    # 默认 6
    unpaired = [c["id"] for c in calls[call_start:]] if calls else []  # 本步还没落结果的 call
    half = ""                                    # 本轮已生成、还没进历史的正文
    try:
        for step in range(step_start, max_steps + 1):
            if calls is None:                    # 正常轮:先让 LLM 决策
                content, buf = "", {}
                async for delta in chat_stream(session.messages, cfg=cfg,
                                               tools=registry.definitions):
                    if delta.content:
                        content += delta.content
                        half = content             # 边生成边记:这会儿被掐断,已显示出去的字不能丢
                        yield ChunkEvent(content=delta.content)  # 有文本 → 逐字推给用户
                    if delta.tool_calls:
                        buffer(buf, delta.tool_calls)            # 按 index 累积,不给用户看
                half = ""                      # 流式阶段收尾:下面要么落成 assistant 文本、要么随 tool_calls 一起落盘
                if not buf:                    # 无 tool_calls → 本段结束
                    session.append("assistant", content)
                    yield DoneEvent(); return
                calls = parse(buf)             # 分片拼完整后才 json.loads
                session.messages.append(assistant_msg(content, calls))  # content+tool_calls 同条消息
                unpaired = [c["id"] for c in calls]
                call_start = 0                 # 新的一步,从第 0 个 call 开始
            for i in range(call_start, len(calls)):  # 执行本步的 tool_calls
                c = calls[i]
                if c["name"] == "ask_user":
                    session.pending = {"kind": "ask_user", "step": step, "call_index": i,
                                       "calls": calls, "tool_call_id": c["id"],
                                       "name": c["name"], "args": c["arguments"],
                                       "created_at": now(), "expires_at": now() + timeout}
                    unpaired = []              # 断点接管了,不当成"中断丢结果"补占位
                    yield AskUserEvent(...); return       # 结束本段,等回答
                if c["name"] == "run_command":
                    session.pending = {"kind": "confirm", "step": step, "call_index": i,
                                       "calls": calls, "tool_call_id": c["id"],
                                       "name": c["name"], "args": c["arguments"],
                                       "created_at": now(), "expires_at": None}
                    unpaired = []
                    yield ConfirmRequestEvent(...); return  # 结束本段,等确认
                # 普通工具直接执行;必须丢线程池——工具都是同步阻塞的(run_command 能跑几十秒),
                # 直接在协程里调会把事件循环卡住,期间所有请求(含 /api/health)全部停摆
                result = await to_thread(registry.execute, c)
                session.messages.append(tool_msg(c["id"], result))
                unpaired.remove(c["id"])
                yield ToolCallEvent(...)
            calls = None; call_start = 0; unpaired = []  # 本步跑完 → 下一轮重新决策
        else:
            yield ErrorEvent(message="执行步数超限")
    finally:
        # 本段被中途掐断(断流/取消)时的两条兜底,少了任一条,下一次请求都会出问题
        if half:                               # ① 保住已生成的正文:用户屏幕上看到的内容必须和历史一致(ADR-0003)
            session.append("assistant", half + "\n\n（回复已中断）")
        for cid in unpaired:                   # ② 给没配对的 call 补占位结果,否则下次请求直接 400
            session.messages.append(tool_msg(cid, "（中断，未执行）"))
为什么断点里要存 calls 而不是"从历史反解析"：历史里确实有 assistant(带 tool_calls)，但反解析要依赖"最后一条 assistant 消息就是当前这条"这种隐式约定，多个 tool_calls 时定位还容易错。存下来更直白、更不容易出错，代价只有几十字节。

为什么不需要幂等（对比 LangGraph）：LangGraph 恢复时整个节点重跑，所以要求 interrupt 之前的副作用幂等。我们的断点精确到第几个 call，call_index 之前的 call 结果已经落历史，恢复时从 call_index + 1 继续，绝不会重跑已执行的 run_command。

⚠️ 流式 function calling 头号坑:tool_calls.arguments(JSON 参数字符串)是分片到达的,必须按 index 累积拼接完整后再 json.loads,不能解析第一个分片。id / name 只在首片,arguments 每片追加。

⚠️ 第二坑:观察结果喂回时,伪代码里 tool_msg(...) 是简写——实际必须构造 {"role": "tool", "tool_call_id": call.id, "content": ...} 的完整消息,漏了 tool_call_id 会直接 API 400。同理,任何"本段提前结束"的路径（取消、断流、异常）都必须保证 assistant(tool_calls) 有配对的 tool 消息,否则下次请求 400。

## 2.8 任务清单(先最小闭环,再铺开)
v2.0:读文件最小闭环

工具注册中心:统一 schema(name, description, parameters),转 OpenAI function 定义(tools/registry.py,definitions + execute)

read_file 一个工具够用(tools/file.py,自带 register)

LLM function calling 接入:流式处理 tool_calls(按 index 累积拼接 → json.loads)(tools/calls.py,buffer 只累积 / parse 流结束后解析,职责分离;openai_compat 加 tools 参数)

runner 改造 ReAct 循环:流式 + 多轮决策 + MAX_STEPS 终止 + tool_call 事件(MAX_STEPS 从配置读默认 6(agent_max_steps);assistant(content+tool_calls) 与 role=tool 结果成对落历史;tool 执行异常喂回模型自纠)

观测埋点:app/obs.py(log_event → logs/metrics.jsonl + 内存计数) + chat_stream 记 LLM 延迟/token(顺带修 tools 参数 / delta yield / usage 拿取残局,[见 1.6](plan-v1.md)) + 回合耗时埋点(usage 在末尾空 choices 的 chunk 上,需先接住再 continue)

⭐ 验收闭环:对话"读一下 a.md" → 循环跑通(先证明循环没问题,再铺工具)(实测 metrics:steps=2 / tools=1 / tools_ok=1)
v2.1:文件工具 + 命令确认 + 传输改造

write_file / edit_file

命令工具:run_command + 执行超时 30s（确认等待永不超时,只等用户明确点 y/n;[见 2.5](plan-v2.md)）

回合断点模型:Session.pending 字段 + runner 去回调改"存断点并结束本段" + 新增 resume_turn + ConfirmRequestEvent / ToolCallEvent 事件（[见 2.5](plan-v2.md) / [见 2.7](plan-v2.md)）

传输改造:WebSocket → HTTP + SSE:routes_chat.py 重写为 POST /api/chat + POST /api/chat/resume（StreamingResponse + text/event-stream）,原 WS 端点删除

CLI 改造:去掉同步 confirm 回调,改一问一答（打印问题 → 读一行 → resume_turn）;2.6 的"统一输入通道"整节作废

历史一致性兜底:_react 的 finally 里给未配对的 call 补 tool 占位结果（防断流后下次 400;[见 2.5](plan-v2.md) / [见 2.7](plan-v2.md)）

GET /api/sessions/{id} 历史响应加 pending 字段（断线重连后恢复现场）

list_recent_files(limit=20):底层 recent_files 表(做法[见 2.2](plan-v2.md) "最近访问记录"),read/write/edit 成功时记一条;随存储改造直接落库,无内存过渡

confirm 交互埋点:等待时长 + approved/rejected 结果记入 metrics([见 1.6](plan-v1.md))

只读操作免确认(两层):实测 ls/git status 每次确认过繁后增补——① list_dir(path=".") 结构化只读工具(pathlib,无 shell 注入);② command.py: is_auto_approved() 严格白名单(shlex 分词+拒元字符+精确程序名+git 只读子命令+find 危险参数,非 startswith;31 条绕过用例验证)。runner 拦截条件改为 run_command and not 白名单。定位是减扰不是安全边界,见 ADR-0004 决策7
v2.2:澄清提问(ask_user)

ask_user 工具定义 + runner 拦截分支（存断点,不调 registry.execute）

SSE 扩展:ask_user 事件 + POST /api/chat/resume 支持 kind: "ask_user" 三态 + 惰性超时（expires_at,不用定时器）

CLI 侧:ask_user 终端交互（CLI 不实现超时，等同 confirm 永不超时——业界共识，CLI 是阻塞 input() 一问一答，强加超时要开后台线程 + 信号打断，复杂度不值；超时只在 Web/SSE 路径有效，惰性判定 expires_at）

系统 prompt:引导 Agent 合理使用 ask_user（先查再问、最多 2-3 个、避免挤牙膏）

ask_user 交互埋点:等待时长 + answered/declined/cancelled/timeout 分布记入 metrics([见 1.6](plan-v1.md))
v2.3:多步串联

联调:2.9 多步串联验收（curl -N 看 SSE;三场景需要 v3 工具,留到 v3.3）
实测(session d9a639a5e01b):读 testbed/a.md → 改 foo→bar → 跑 python testbed/test.py 验证 → 第一段 read_file→edit_file→list_dir(白名单免确认)→到 python testbed/test.py 停下 confirm;POST /api/chat/resume 批准 → run_command exit=0「验证通过」→ done。SSE 事件序列 session/chunk/tool_call×3/confirm_request → tool_call/done 完整;metrics 有 4 条 llm + 2 条 turn(step 3/4,各段各记)+1 条 confirm(approved,wait 4.2s)
v2.4:收尾
1a. 存储基建(已就位):docker-compose 起 PostgreSQL 18(宿主机端口 5434)+ store/db.py(engine + SessionLocal + get_db,连接池复用;同步 ORM 调用照旧丢 to_thread,不卡事件循环)+ Alembic 初始化(migrations/ + alembic.ini)。表结构未定义,暂未接调用方
1b. recent_files 落库:store/model.py 定义 ORM 模型 + env.py 挂 target_metadata → alembic autogenerate / upgrade head 建表 → file.py 的 read/write/edit 写表、list_recent_files 查表(工具契约/description 不变)
1c. SessionStore 落 PostgreSQL(重启不丢,断点可续):messages 独立 messages 表(seq 排序,支持分页/编辑/搜索),pending JSONB 存 sessions,append_message 写 messages 表

GET /api/metrics:聚合内存计数(会话数、回合数、tool_call 数、错误数、LLM 累计 token、平均延迟) + jsonl 落地检查

模型切换后端透传:Session 加 model 字段 + run_turn 透传 model 给 chat_stream(与 Cursor/Trae 一致,方案[见 2.2](plan-v2.md))

流式取消端到端验证:CLI Ctrl+C + SSE abort fetch 两条路径跑通(保半截正文、补 tool 占位都生效,[见 2.2](plan-v2.md) / [见 2.7](plan-v2.md));能力已随 SSE 天然具备,不额外加 API

会话清理:DELETE /api/sessions/{id}(软删除,SessionStore.delete() 写 deleted_at=now();定时任务扫 deleted_at > 30 天硬删);前端删除入口放 v3
顺序原则(自己的原则):先跑通核心循环(v2.0)再扩展工具(v2.1)——否则一堆工具写完才发现循环有问题,返工。存储不走内存过渡,基建提前就位。 v2.1 内部顺序:3 → 4 → 5(先把 runner 的断点模型立起来,传输和 CLI 才有契约可依),1 和 2 可并行。

## 2.9 验收
对话"读一下 ./docs/doc/plan.md"(或 Windows C:\...\plan.md) → agent 调 read_file → 内容流式显示
对话"把 plan.md 里 foo 改成 bar" → agent 调 edit_file → 文件已改
对话"跑一下 ls ~/Documents" → 确认(测试页) → 执行 → 输出显示
ask_user 正常路径：对话"帮我做个登录功能" → Agent 发现歧义 → 调 ask_user 弹选项 → 用户选"手机号+验证码" → Agent 继续执行
ask_user declined（拒答）：Agent 提问后用户点"跳过" → status=declined → Agent 基于默认值继续，不停滞
ask_user cancelled（取消任务）：Agent 提问后用户点"取消任务" → 循环直接终止，回到等待状态
ask_user 超时：Agent 提问后不操作 → 5 分钟超时 → Agent 收到 timeout 提示 → 自行判断继续或中止
多步串联(ReAct 核心验收):对话"读一下 a.md,把 foo 改成 bar,然后跑 python test.py 验证" → agent 连续决策:read_file → edit_file → 确认 → run_command → 报告结果
观测验收:每轮对话后 logs/metrics.jsonl 有 llm / turn 记录(延迟、token、步数);工具调用与 confirm/ask_user 有对应埋点;curl /api/metrics 返回聚合数据

---

## 实现记录（补细节区）

> 本节记录相对原规划的实际落地决策与偏差，随实现推进持续补充。
> 每条按「原方案 → 后果 → 原因 → 现方案」记，编号连续，新决策往下追加。

### 1. 工具执行失败回灌 tool 结果，不再冒泡终止回合（P0-1）

- 原方案：`for c in calls_list:` 里 `registry.execute()` 裸调用、无 try/except。read_file 读不存在的文件 → FileNotFoundError 一路冒到外层 `except Exception` → 整个回合终止。
- 后果：user + assistant(tool_calls) 已落库、tool 消息缺失，模型下一轮看到"自己调了工具但结果凭空消失"，会话历史残缺；后续正常工具也不会执行。
- 原因：把"工具失败"当异常流程处理。业界口径一致（Anthropic Tool use / MCP Python SDK / Vellum）：每个 tool_use 必须有对应 tool_result，失败返回 **is_error 标记 + 错误文本**让模型自纠重试，工具失败是正常业务结果、不是协议层错误。
- 现方案：每个 call 单独 try/except，失败时把 `str(err)` 包装成 tool 消息（content 前缀"工具执行失败:"）照常写入 session.messages + store + yield ToolCallEvent，不跳出循环、不影响其他工具；每个 tool_call_id 保证有配对 tool 消息。

### 2. max_steps 用尽时发显式终态帧（P0-2）

- 原方案：收尾仅 `if completed: yield DoneEvent()`，completed 只在 LLM 无 tool_calls 时置 True。
- 后果：6 步（默认 agent_max_steps）全用于调工具时 completed 恒为 False → 不发 done 也不发 error，生成器静默走到头；前端状态机停在"生成中"直到 TCP 关闭被动结束。
- 原因：循环收尾只考虑了"任务完成"一条分支，漏了"步数用尽任务未完成"。
- 现方案：`completed: bool` 改为 `turn_status` 三态（done / max_steps / error）：循环正常耗尽默认 max_steps，收尾 yield ErrorEvent("已达到最大对话步数...")；异常路径在 except 已发 error、末尾不重复。任何路径都有显式终态帧。

### 3. 异常路径事务 rollback + finally 兜底（P0-3）

- 原方案：except 里不调 rollback；finally 里无条件 `store.append_message(...)` + `db.commit()`。
- 后果：前面任一次写库失败 → SQLAlchemy 事务进入 aborted（`current transaction is aborted`），finally 里的补写 + commit 必然二次抛错且无人捕获（except 已结束），冒到 router 兜底层 → 前端收 502 + 500 两个错误帧，半截回复也没落库。
- 原因：默认 sessionmaker autobegin 下无法显式 begin，误以为 finally 里补写必然成功；忽略 aborted 事务拒绝一切 SQL。
- 现方案：except 里先 `db.rollback()` 恢复 Session；finally 里的 append_message + commit 包 try/except，失败时 logger.error + 嵌套 rollback 吞掉，不让异常从 finally 裸奔。

### 4. 中间 assistant(tool_calls) 正文不落库，content 跨 step 粘接（P1-4）

- 原方案：`content = ""` 定义在 for step 外面（:85），每个 step 的文本都往同一个变量累积；带 tool_calls 的 assistant 落库时只传 `tool_calls`，`content` 默认 None。
- 后果：模型调工具前说的话（"我先看一下文件"）既没随本条 assistant(tool_calls) 落库，又被攒进全局 content 与后续 step 的文本粘成一条，finally 里整体落一条 assistant——前端边流式看到的多段文本，和数据库里的粘连历史不一致，归属错位。
- 原因：思路是"只在结尾统一落一条最终 assistant"，漏了带 tool_calls 的每一步本身就是独立 assistant 消息，其正文应随本条一起落库。
- 现方案：中间落库处补 `content=content or None`（store 与 session.messages 两处），落完立即 `content = ""`；最后一轮（无 tool_calls → done）的正文仍留在 content 走 finally 落库，finally 的 `if content:` 兜底逻辑不变。

### 5. finish_reason 被丢弃，max_tokens 截断被当成正常完成（P1-5）

- 原方案：chat_stream 只 `yield chunk.choices[0].delta`，流末的 `finish_reason`（stop/tool_calls/length）随手丢掉（注释自己写着"runner 将来靠它判断"但没实现）。
- 后果：模型输出被 max_tokens 截断（finish_reason="length"）时无法感知，当正常完成发送 done——RAG/长文档场景的常见坑。
- 原因：流式 yield 时只挑了 delta 字段，没意识到 finish_reason 在同一个 chunk 的 choices[0] 上。
- 现方案：chat_stream 改为 `yield choice.delta, choice.finish_reason`（元组）；runner 解构并识别 `finish_reason == "length"` → `turn_status="truncated"`，收尾四态：done / truncated / max_steps / error，截断与步数用尽分开报，各有显式终态帧。

### 6. 工具全是同步阻塞 IO，卡死事件循环（P1-6）

- 原方案：`registry.execute` 是同步 `def`，file.py 的 read/write/edit/list_dir 直接用 `Path.read_text()` 等同步 IO，在 async `run_turn` 的循环里同步调用。
- 后果：asyncio 单线程——一次大文件读取会卡住整个进程内所有并发会话，包括别的用户正在流式输出的 token（run_command 这种几十秒的命令影响更大）。
- 原因：工具写成了同步风格，调用点没丢线程池（plan §2.7 伪代码写了 `await to_thread(registry.execute, c)`，实现没跟上）。
- 现方案：`registry.execute` 改 `async def`——同步 handler 走 `await asyncio.to_thread(handler, **call_args)`（默认线程池），协程 handler（未来 async 工具）直接 await；chat.py 调用处加 `await`。异常语义不变（to_thread 内异常照常被 try/except 捕获，P0-1 回灌逻辑不受影响）；db Session 借 asyncio.Lock 保证同一会话串行、每请求独立 Session，跨线程安全。

对比反思：这 6 个 bug 全部集中在同一条链路（run_turn/_react 循环 + registry.execute）且没有覆盖测试——v2.0 收尾补上 ReAct 循环 + 工具执行 + SSE 事件序列的测试（P1-8），防止同类问题回归。注意一个协同教训：实现记录 1-3 落盘后，run_turn 的 finally 块里一度是带 `...` 占位符的演示伪代码（对话框示例直接粘进去了），P1-5 修复时一并替换为真实实现——写文档时可以贴伪代码，落代码必须可运行。

### 7. v2.1 命令确认真正落地：断点存库 + 分段续跑，而非挂起连接

- 原方案：文档 §任务清单把 v2.1（run_command + 确认 + 断点 + resume）写成"已完成"，但代码里只有孤立的 `tool/command.py`（还带 `from registry import` 的导入 bug），runner 没注册它、没有 pending 拦截、没有 resume_turn、没有 /api/chat/resume 端点——`session.pending` 字段从建表起就从没被写入过。
- 后果：模型调 run_command 时要么不被拦截（危险命令直接执行）、要么根本看不到这个工具（没注册）；文档与代码脱节，后续 v2.2 ask_user / v2.3 多步串联依赖的断点底座事实上不存在。
- 原因：把从原项目照搬的实现记录当作本仓库的落地证明，只抄了结论、没接代码；确认若挂起 SSE 长连接还会被代理/断连掐断，必须走"存断点、结束本段、新请求续跑"的分段模型。
- 现方案：`service/chat.py` 拆出 `_react`（ReAct 循环）+ `run_turn`（首段）+ `resume_turn`（续段），两者共用 session.lock；runner 注册 command 工具，遇非白名单 run_command → 构造 pending（kind/step/call_index/calls/tool_call_id/args）写入 session.pending(JSONB) + commit → yield ConfirmRequestEvent → return 结束本段（不挂连接）；resume_turn 以 tool_call_id + kind 校验回执（挡迟到/重发/串题），同意则执行、拒绝则回灌"用户拒绝执行该命令"，补上配对 tool 消息后从 call_index+1 继续 _react，绝不重跑已执行的 call；router 抽公共 `_sse_stream` 供 chat/resume 两条路共用心跳+断连关闭；有 pending 时发新消息报 400 不追加。白名单 `is_auto_approved` 用 shlex 分词 + 拒 shell 元字符 + 程序名精确匹配 + git 只读子命令 + find 危险参数，定位是减扰不是安全边界。新增 test_command.py（注入绕过）+ test_breakpoint.py（确认/同意/拒绝/串题/无断点/占用拦截）覆盖。
### 8. ask_user 去掉超时：用户不回答就一直等，系统不替用户做决定

- 原方案：§2.2 / §2.6 定 ask_user 有 300s 惰性超时（断点存 expires_at，resume 时比对 now，超时回灌"用户超时未响应，请基于合理假设继续"让 Agent 自行决策）；AskUserEvent/前端 Schema 都带 timeout_seconds。
- 后果：用户没及时回答时，系统按超时自动替用户选一个"合理假设"继续跑——用户从未授权这个假设，任务可能沿错误方向走完，结果不可信；可靠性从"等人确认"退化成"系统猜"。
- 原因：超时续跑本质是把"缺信息时的决策权"从用户转移到系统，而 ask_user 的触发场景恰恰是 Agent 自己判断不了（歧义/多方案/缺关键信息）——让同一个判断不了的系统在超时后自己拍板，是可靠性倒退。用户明确裁决：这是可靠性原则问题，宁可一直等也不替用户做决定。
- 现方案：AskUserEvent 删 timeout_seconds 字段（`common/event.py`），ask_user 断点 `expires_at` 恒 None，resume 三态只保留 answered / declined / cancelled（无 timeout 态），取消也写 tool 结果保证历史合法；前端 `Converge-web/src/api/types.ts` 同步删字段、ResumeRequest 加 status/answer。测试断言"无 timeout 态、不编造默认回答"。CLI 侧交互同样无超时（input 一直等）。原 timeout 相关规划段落为历史记录，以本条为准。

### 9. v2.4 收尾：观测埋点 + /api/metrics + 系统提示 + CLI 落地

- 原方案：plan-common §1.6 的 obs.log_event、LLM/回合/人机交互埋点、GET /api/metrics、系统 prompt 引导 ask_user 防滥用、CLI 一问一答都写在任务清单里，代码里一个都没有（只有 chat_stream 里一行 logger.info("llm_usage")）。
- 后果：ReAct 多步出问题无法从日志量化每步耗时/成败与 token 成本；ask_user 无系统级防滥用约束（模型可能挤牙膏式追问）；v2 阶段无终端交互方式，只能靠 curl + 手工拼 SSE。
- 原因：v2.0～v2.3 优先跑通 ReAct/断点主链，收尾项一直挂在清单上没落地。
- 现方案：新增 `common/obs.py`（structlog JSON 日志 + 线程安全内存计数，遵循"不手写 metrics.jsonl"约定，plan-v1 §1.3），在 llm/chat_stream（延迟/token）、service/chat 的 _react（回合状态/步数/tool 成败/耗时）、断点创建与 resume（等待时长/回答分布）三处埋点；新增 `router/metrics.py` 的 GET /api/metrics 聚合端点（事件计数 + 累计量 + derived 均值）；llm/chat_stream 幂等注入系统提示（调用方已放 system 则不覆盖，引导先查再问、最多 2-3 问、连续失败 2 次再求助）；新增 `cli.py` 一问一答终端交互（run_turn/resume_turn 直接驱动，confirm/ask_user 就地 input，无超时）。新增 test_obs / test_llm_prompt 覆盖真计数与幂等注入。

### 10. 修正 #9：usage 只在"空 choices 帧"里收，DeepSeek 的账整条丢掉

- 原方案（#9）：`include_usage=True`，在末尾空 choices 的 chunk 里读 `chunk.usage`。
- 后果：2026-12-13 前端输入框底部的用量状态条冻在第一轮（「5 轮 · 1 步 · 1.1K tok」），`llm_call` 表只留下首轮 mimo 的一行；之后用 DeepSeek 的轮次零账，步数/token/缓存命中率/上下文占比全部停在旧值。轮次来自 message 表所以照涨，看上去像"前端不刷新"，实际是采集层漏账。漏掉的轮次无法事后补回（usage 当时没写入任何地方）。
- 原因：usage 挂在哪一帧是供应商实现细节。OpenAI 挂在末尾空 choices 帧；DeepSeek 挂在最后一帧（choices 非空、finish_reason=stop 的同时带 usage，2026-12 实测第 43 帧：`prompt_tokens 35 / completion_tokens 42 / total_tokens 77 / prompt_cache_hit_tokens 0`）。只认前一种形状就把后一种静默丢弃，而 usage=None 时 `on_usage` 不回调——"不写假账"的设计让漏账也变得无声。

### 11. 没有工作区，也没有权限档位：agent 直接写进源码树，一条命令都要人点头

- 原方案：`config/setting.py` 的 `workspace_root` 默认是 `PROJECT_ROOT`（仓库根本身），文件工具与 `run_command` 的相对路径都落在这里；命令是否需要人确认只由 `is_auto_approved`（只读白名单）判定，白名单外一律弹确认框。权限没有「档位」概念，只有「这条命令白不白名单」。
- 后果：用户在网页端让它写个演示脚本，`w.py` / `weather.json` / `wout.txt` 直接落在仓库根，混进 git status 与 ruff 的扫描范围（当时 ruff 报的 10 个错全来自 agent 自己写的 `w.py`）——web 端并没有「用户打开的项目目录」这个概念，拿仓库根当工作区是错的默认值。另一半问题在交互上：任何一次 `python x.py` 都要点确认，用户原话是「我靠怎么对不对就让我确定命令啊」，日常操作被弹窗淹没之后，人就会条件反射地点同意，确认框反而失去意义。
- 原因：早期是 CLI/单机思路——用户在自己的项目目录里跑，写进去正合适；转到网页端之后，「当前目录」这个隐含前提消失了，但默认值没跟着改。权限也一样：只有「白名单 / 其它」两态，缺了「信任但可控」的中间档，于是温和操作和危险操作共用一个确认框。
- 现方案：① 每会话一个工作区 `workspaces/<session_id>/`（`common/workspace.py`，懒创建，`session_id` 做 `is_relative_to` 校验挡 `../`），文件工具的相对路径与 `run_command` 的 cwd 都以它为根；`run_command` 的 `cwd` 越界直接返回业务结果而不是抛异常。② 四档权限 `PermissionMode`（readonly / workspace / auto / full）作为**会话级**设置落库（`session.permission_mode`，迁移 `e7c3b90a51d2`），裁决集中在 `common/permission.py` 的 `decide(mode, tool, args, *, cwd_inside)`：只读拒写、工作区档非白名单命令转确认、自主审查在工作区内且非高危命令直接放行、完全权限才放行工作区外路径（敏感文件仍拦）。③ `auto` 是**静态高危清单**（sudo/rm/dd/curl/pip/git push…）不是模型审查，代码注释里写明它的定位是「减少打扰不是安全边界」，真正隔离要靠容器。证据：`tests/test_permission.py`（四档矩阵 16 条）、`tests/test_workspace.py`（两会话隔离 + `../` 逃逸）、`tests/test_api_session.py::test_patch_permission_updates_session`、`tests/test_tool_loop.py::test_readonly_mode_denies_write_and_still_pairs`（只读下工具被拒不执行，tool 消息仍与 assistant 配对）；真机 `permission_mode=auto` 让它写 `hello.txt`，文件落在 `workspaces/25762a7ceb3a/hello.txt`、仓库根无残留，`permission_mode=readonly` 再写同一会话 → 回灌「工具调用被拒绝：当前是只读模式」且盘上没有该文件。
### 12. 步数上限 6 把正常任务判死：真正的死循环指标不是步数

- 原方案：`agent_max_steps` 默认 6，循环 `for step in range(step_start, max_steps + 1)`；触顶时发 `ErrorEvent`「已达到最大对话步数（6步），任务未完成，请换个说法再试」；除步数外没有任何循环检测。
- 后果：步数只衡量任务规模，不衡量是否空转——模型读错一次路径、多确认两次文件位置就撞顶。2026-12-13 的一次真实回合里，光「找出 DSH 的循环实现」就 `read_file` 调了 14 次（前 8 次全是红色 `cannot read`，因为猜的包名不存在），换成 6 步上限这次任务在第一次猜错时就被判死。提示语也是错的：让用户「换个说法」等于让重跑一遍，而语义应该是「继续」——每回合都从库里重建上下文，发「继续」本来就是接着做。
- 原因：把「步数」当成死循环的代理指标。业界 agent loop（DSH 的 `dsh-agent-loop`：`Config` 里只有 `maxParallelToolCalls`，没有任何步数上限；Claude Code 同理）的终止条件是「模型不再请求工具 / 用户取消 / 连续失败」，靠的是**进展**判定而不是**次数**判定；次数上限只用来兜「模型永远不收敛」的病态情况。用一个小次数上限当安全阀，代价是把所有需要试错的任务一起砍掉。
- 现方案：① `agent_max_steps` 默认 6 → **25**（仍可由 `AGENT_MAX_STEPS` 覆写），定位改成「病态兜底」；② 新增 `agent_repeat_limit=3`：同一工具 + 同一参数（`_call_signature` 对 `arguments` 做 `json.dumps(sort_keys=True)` 规范化，键序不同也算同一次）连续重复 3 次 → 判空转，`turn_status="loop_detected"`、记 `tool_loop_detected` 日志、提前收尾，本批剩余 call 由 `finally` 补占位配对，历史不缺消息；读文件试错不在其中（参数不同），只有反复读同一段/反复跑同一条命令才会命中。③ 触顶提示改为「本回合已跑满 25 步还没收尾。回复「继续」我就接着做，已完成的步骤不会重跑」，空转提示为「检测到连续 3 次重复调用同一个工具（同样的参数），已停下避免空转」。证据：`tests/test_step_budget.py` 4 条（默认值 ≥20、同名同参第 3 次即停且消息配对完整、参数不同不误判、触顶提示含「继续」而不含「换个说法」），全量 170 passed。

### 13. 修正 #12：干脆去掉步数上限，终止条件换成「进展 / 资源」

- 原方案（#12 的现方案）：`agent_max_steps` 从 6 提到 25，定位是「病态兜底」，死循环防护靠 `agent_repeat_limit=3` 的同名同参检测；上下文与成本没有任何预算概念。
- 后果：25 同样是拍脑袋的数——一次「读完整个包 + 逐个文件核对」的正常任务就能吃掉十几步，撞顶只是变得少见；而用户真正在意的「为什么它能跑这么多步、我们 6 步就不行」并没有被回答：上限这个机制本身就是错的。反过来，直接删掉上限也不成立：模型可能连跑 30 步、每步都失败，token 账单与上下文一起涨，最后撞上游 `context length` 400，用户只看到一句「大模型调用失败」。
- 原因：步数是任务规模的代理指标，不是「有没有进展」的代理指标。业界 agent loop 的终止条件是进展判定——`dsh-agent-loop` 的 `Config` 里只有 `maxParallelToolCalls`，没有步数上限，靠「模型不再请求工具 / 用户取消 / LLM 连续失败」收尾；Claude Code 同理。次数上限只该兜「永远不收敛」的病态情况，用它当主安全阀，代价是所有需要试错的任务被一起砍掉。去掉次数之后真正缺的是三种边界：① 空转（同名同参重复）② 连续失败（拿不到新信息还在硬试）③ 上下文预算（这里没有压缩，窗口就是硬上限）。
- 现方案：① `agent_max_steps` 默认 `None`（不设上限），配了数字才生效；② 新增 `agent_max_failed_steps=3`：一步之内工具全失败（含被权限拒绝）即累计 `failed_streak`，连续 3 步没有任何一次成功 → `turn_status="tool_failures"`，终态「连续 3 步工具调用全部失败（可能是被权限拒绝、路径不对或命令不可用），我先停下了」；③ 新增 `agent_context_budget=0.9`：每步决策前用「最近一次 LLM 调用的 prompt_tokens ÷ `context_window`」判断，超预算 → `turn_status="context_full"`，终态指向「新开一个会话接着做」（上下文满了回「继续」救不回来，再继续只会撞上游 400）；④ 循环从 `for step in range(...)` 改成 `while True` + `step += 1`，出口只剩 break（模型不再请求工具 + 四种 guard）与异常；⑤ 「用户取消」在前端补齐：生成中发送键变停止键（`Composer` 的 `streaming`/`onStop`），点它 abort SSE，后端生成器被 aclose 后走 `finally` 给未执行的 tool_call 补占位，历史不会半配；abort 后 `useChatStream` 把气泡从 `streaming` 收尾成 `done`（原来会一直转圈）。证据：`tests/test_step_budget.py` 新增 `test_no_step_cap_by_default`（默认 None）、`test_loop_keeps_going_past_any_small_budget`（12 步跑完仍是 done、无 ErrorEvent）、`test_context_budget_stops_before_another_round`（第二步没开跑就被预算拦下，消息含 `950/1000` 与「新开一个会话」）、`test_consecutive_tool_failures_stop_the_loop`（3 步全失败即停且消息配对完整），全量 173 passed；前端 `tests/composer_stop.test.tsx` 2 条（生成中只取消不发消息 / 空闲恢复发送）。真机：让 DeepSeek-V4.1-Flash-1017 做「建 sum.txt 写 0，然后读→加 7→写回，重复 6 轮」的串行任务，`llm_call` 记到 **15 步 / 29,992 tokens**，SSE 以 `done` 收尾，`workspaces/1b97900e3d46/sum.txt` 内容为 `42`——同一条任务在 6 步上限下会死在第一轮。
### 14. 只读白名单认不出 Windows 形态：`C:/Program Files/Git/usr/bin/ls.exe` 每次都要人点确认

- 原方案：`common/permission.py` 的 `is_auto_approved` 用 `shlex.split(cmd)` 取 `tokens[0]`，直接拿它去查只读白名单（`ls` / `cat` / `pwd`…），Windows 等价物（`type` / `dir` / `findstr` / `where` / `ver`）一个都没登记。
- 后果：评测 t09 / t10 暴露——模型说「我执行 `ls`」，Git Bash 下真实 argv 是 `"C:/Program Files/Git/usr/bin/ls.exe"`，于是每次读目录都要走 `confirm` 断点；t10 一次任务里连吃三次拒绝（`type notes.md` 不识别、`where bash & where cat` 复合命令不识别、`powershell -NoProfile -Command "cat notes.md"` 不识别），最后转 `ask_user` 问用户偏好，白白多花 4 步才答出「张三」。用户体感是「它怎么动不动就让我确认」。
- 原因：白名单比的是「程序名」，代码比的是「命令首 token 原文」。在 POSIX 上两者恰好相等，在 Windows 上带盘符绝对路径、带 `.exe` 后缀、带反斜杠，三个差异各自都能让匹配落空；用 posix 模式 `shlex` 还把反斜杠当转义符，`C:\Windows\x.exe` 会被吃成 `C:Windowsx.exe`。
- 现方案：① 新增 `_program_name(token)`，只对**绝对路径**取 basename 并去 `.exe`（`"C:/Program Files/Git/usr/bin/ls.exe"` → `ls`）；② **相对路径不归一**——`./ls`、`ls.exe` 可能指向工作区里刚被 agent 写出来的可执行文件，归一等于给它自己发通行证；③ 分词改成 `shlex.split(cmd.replace("\\", "/"))`，先统一分隔符再走 posix 规则；④ 白名单补 Windows 只读等价物 `type` / `dir` / `findstr` / `where` / `ver`。证据：`tests/test_command.py` 的 `test_absolute_program_paths_are_normalized`（Git Bash 的 `ls.exe` 全路径自动放行）、`test_relative_executables_stay_outside_whitelist`（`./ls`、`ls.exe` 仍要确认）、`test_windows_readonly_aliases_approved`（`type` 等五个命令直接放行）；修复后同一批任务 t09 从「要确认」变成 3 步 5.6s 通过，t10 从 4 步含三次拒绝变成 4 步 5.6s 一次通过。
