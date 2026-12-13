# Converge 开发方案

> **2026-12 重排说明**：本文件原先按「工程完整性」排序 —— v3 文档工具 → v4 RAG → v5 桌面壳。
> 现按「产品能力缺口 × 前置依赖 × 投入产出比」重排：**部署先行（先让别人点得开，再补 RAG）、Eval 与检索评测当门禁、文档工具缩编、MCP 与桌面壳暂缓**。
> 各 `plan-v*.md` 的历史规划原样保留，只调整执行顺序与范围，不删历史（链接见文末索引）。
> **台账基准**：以下「已实现」全部对照 `bb36d36`（2026-12-13）读了源码；未亲自复跑的部分单独标注。
> **范围**：本文件只谈项目本身（范围 / 优先级 / 里程碑）。个人职业规划不进仓库。

## 一、项目定位

桌面本地任务助手：打字下指令 → LLM 理解 → 自主规划步骤 → 调用工具执行（操作文件、跑命令、处理文档）。

开源项目，按生产级标准建设。**工程台账只写已做到的**：

| 项 | 状态 |
| --- | --- |
| 测试 | ✅ pytest 23 个文件 / 186 个用例（SSE 帧序、断点续跑、命令白名单、工具沙箱、**文件工具真实读写**、**SDK 层流式 usage 归一**、**工具执行与消息配对**、观测联动、token 账本、缓存/峰谷计价（含 exclude 式高峰窗口）、会话用量聚合、**四档权限矩阵**、**会话工作区隔离**、**终止条件（无步数上限 / 空转 / 连续失败 / 上下文预算）**、**评测 runner（假事件流，不烧 token）**、API 契约）；2026-12-13 复跑 186 passed（5.11s），**行覆盖率 94%**（`make cov`，pytest-cov 已进 dev 依赖）；剩余未覆盖主要是 SSE 心跳/断连收尾、resume 的少数分支和若干防御性 except；⚠️ 仍未覆盖「流式响应下 `Depends(get_db)` 的生命周期」——TestClient 会缓冲整个 body，测不出中途断开 |
| 代码质量 | ✅ ruff（lint + format）+ pre-commit；⚠️ 未接 mypy（`plan-common` 里写的 ruff+mypy 只兑现了一半） |
| CI | ❌ 无 `.github/workflows`（随 P0-3a 一起做） |
| 容器化 | ⚠️ 只有 postgres 的 compose；无应用 Dockerfile、无公网地址 |
| 文档 | ✅ 分版本 plan + ADR + README；⚠️ 文档量已接近代码量，仍是负债（见「七、文档纪律」） |
| 安全 | ✅ 每会话独立工作区（`workspaces/<session_id>/`，`_safe_path` 解析后校验 `is_relative_to`，防 `../` 与软链逃逸）+ 四档权限（只读 / 工作区内可写 / 自主审查 / 完全权限）+ 敏感文件黑名单（`.env` / `.git/` / `models.yaml` / `.ssh/`，完全权限下仍拦）+ `read_file` 2MB 上限 + 写入大小校验 + `run_command` 只读白名单；⚠️ `run_command` 仍是 `shell=True`，白名单与「自主审查」的定位是**减少打扰**不是安全边界，真正隔离要靠容器 |

## 二、当前状态（诚实台账）

| 能力 | 状态 | 位置 |
| --- | --- | --- |
| 对话基座：多轮 / 流式 / session 持久化 | ✅ 已实现 | `service/` · `router/sse.py` |
| ReAct 循环：多步决策 + 工具结果回灌 + **不设步数上限** | ✅ 已实现；`agent_max_steps` 默认 `None`（对齐 DSH 的 agent loop，它的 Config 里只有 `maxParallelToolCalls`）。终止条件是**进展/资源**而不是次数：① 模型不再请求工具 ② 用户取消（前端停止键 → abort SSE）③ LLM 连续失败 ④ 同名同参连续 3 次（空转）⑤ 连续 3 步工具全失败 ⑥ 上下文占满 90% 窗口（没有压缩时的硬边界）。次数当安全阀会把需要试错的正常任务砍掉——6 步时代读错几次路径就撞顶 | `service/chat.py` 的 `_react` / `run_turn` |
| 工具：5 个文件工具 + `run_command` + `ask_user` | ✅ 7 个 | `tool/file.py` · `tool/command.py` · `tool/ask_user.py` |
| 流式 tool_calls 分片归并 | ✅ 按 index 归并、流末解析 | `tool/calls.py` |
| 前端：流式渲染 + 断点回答 UI + resume + 断线恢复 | ✅ 已实现 | 独立仓库 `converge-web` |
| 回合断点 / confirm / ask_user / resume | ✅ 已实现：pending(JSONB) 落库、断点精确到 call_index、恢复绝不重跑已执行工具、finally 补占位保半截正文 | `service/chat.py` · `router/chat.py` |
| 命令执行安全：只读白名单自动放行，其余转确认 | ✅ 已实现（`shell=True` + 30s 超时 + 输出 4000 字截断） | `tool/command.py` |
| 权限模式：四档（只读 / 工作区内可写 / 自主审查 / 完全权限） | ✅ 会话级设置，随会话落库（`session.permission_mode`），前端输入框左侧下拉可切、后端 `PATCH /api/v1/sessions/{id}/permission`；`decide(mode, tool, args)` 一处裁决：只读拒写、工作区档非白名单命令转确认、自主审查在工作区内非高危命令直接放行、完全权限放行区外路径；**「自主审查」是静态高危清单，不是模型审查**，定位是减少打扰 | `common/permission.py` · `service/chat.py` · `converge-web` 的 `PermissionSelect` |
| 会话工作区：每个会话一个目录 | ✅ `workspaces/<session_id>/`，懒创建；文件工具与 `run_command` 的 cwd 默认落在其中，彻底解决「web 端没有工作区概念、agent 直接在源码树里写文件」 | `common/workspace.py` |
| token 统计 | ✅ 按次落库：`llm_call` 表一行一次调用（model / step / prompt / **cached** / completion / total / latency）；`GET /api/metrics/usage?days=7` 聚合 today / by_model / by_day / **by_tier**，带缓存命中率；成本按「缓存命中/未命中 × 峰时/闲时」两维计价（价格在 `models.yaml`，账本不存价；闲时支持 include/exclude 两种窗口语义 + 按星期生效，能表达 DeepSeek 那种「工作日白天高峰、其余全闲时」）；未配价格的模型进 `unpriced_models`，不当 0 元 | `store/model.py` · `llm/usage.py` · `common/pricing.py` · `router/metrics.py` |
| 会话用量状态条 | ✅ 前端输入框下方常驻：轮次 / 步数 / tok/s / 总·入·出 token / 缓存命中率 / 上下文占比环；数据来自 `GET /api/v1/sessions/{id}/usage`（流结束、中断、切会话时拉取，失败静默——旁路展示不打断对话） | `router/session.py` · `service/usage.py` · `converge-web` 的 `UsageBar` |
| 可观测 | ✅ structlog JSON 日志 + `GET /api/metrics` 进程内聚合（重启归零）+ `GET /api/metrics/usage` 持久账本（重启不丢）；⚠️ 无 trace | `common/obs.py` · `router/metrics.py` |
| Eval / 指标 | ✅ 20 条任务集 + 非交互 runner + 四指标：`evals/tasks.jsonl`（read 4 / edit 4 / command 4 / clarify 4 / boundary 4，断言全是确定性判定：answer_contains、file_contains、tool_sequence、tool_result_contains、resumed、no_error，不拿 LLM 当裁判）；`evals/runner.py` 直接驱动 `run_turn`（不走 HTTP），confirm / ask_user 用脚本预置答案，默认**拒绝**（不替用户批准命令），实测指标从 `llm_call` 账本取；`make eval` 一条命令重跑（会真调模型，约 0.02 元/轮，不挂 CI）；基线（`20261213-182557`，mimo-v2.6-flash，temperature=0）：**20/20 = 100%**，平均 2.7 步 / 最多 4 步，墙钟 P50 5.3s / P95 18.3s，prompt 70,708 tok / 缓存命中 89.2%，成本合计 0.0181 元 | `evals/` · `tests/test_eval_runner.py` |
| RAG / 向量库 | ❌ 无（依赖里也没有 pgvector / embedding） | — |
| 长期 Memory | ❌ 无 | — |
| MCP | ❌ 无 | — |
| 部署 / 公网 | ❌ 无 Dockerfile、无 CI、无 demo 地址（= P0-3，拆 3a 容器与 CI / 3b 登录与归属） | — |

## 三、执行优先级

排序依据不是「工程整洁度」，是三件事：**① 补的是产品能力缺口 ② 每件事都能产出可验证的数字 ③ 它是不是下一件事的前置**。

主线顺序（2026-12-13 定）：**P0-3 部署 → P1-4 预算 → P1-7 审计 → P0-4 RAG → P2-6 轨迹 → P2-7 编队 → P0-5 README**。括号里写 P2 不代表可跳过——轨迹与编队是明确要做的，只是排在 RAG 之后。

### P0 必做（做完 = 这个项目可以对外交付）

| # | 事项 | 耗时 | 完成标志（可验证） | 为什么现在做 |
| --- | --- | --- | --- | --- |
| P0-1 | token **按次落库** + `GET /api/metrics/usage` 成本视图（缓存命中 / 峰谷两套价） | ✅ 2026-12-13（约 2h，含测试） | 真实调用后 `llm_call` 有行，且 mimo 真实回报 `cached_tokens`（2206 prompt 里 1088 命中，命中率 0.49）；端点按模型/按天/按价档聚合；重启后内存计数归零、账本数字不变 | 成本是 Eval、限流、网关三件下游事的公共数据源 |
| P0-2 | Eval 基线：**20 条**任务集 + runner + 四指标 | ✅ 2026-12-13（约 1 天，含两轮调任务） | 基线 `20261213-182557` 20/20、2.7 步、P95 18.3s、0.0181 元；三次全量跑分别 19/20、19/20、20/20，前两次各抓出一个真问题（只读白名单认不出 Windows 路径 → 见 plan-v2 #14；t12 夹具与 prompt 自相矛盾 → 夹具补 `build/`）。改 prompt / 换模型跑一次即可对比四个指标 | 没有基线，任何「我优化了」都只是感觉 |
| P0-3 | **部署上线**：Dockerfile + CI + 公网 HTTPS + 登录（3a 容器与 CI / 3b 账号与会话归属） | 3a 半天 / 3b 1 天 | 3a：公网 URL 能打开，push 触发 CI 跑 pytest 且带 `REQUIRE_DB=1`（连不上库必须红，不许 skip 成假绿）；3b：不带 token 访问 `/api/*` 返回 401，A 的账号读 B 的会话返回 404 | 最大的短板是「别人点不开」；而登录与会话归属必须**在给别人用之前**做完——越晚迁移 `session.user_id`，脏数据越多 |
| P0-4 | **RAG 全链路**（4a 最小链路 / 4b 检索评测集 / 4c rerank·hybrid） | 4a 3–4 天 / 4b 1 天 / 4c 2–3 天 | 4a：问答能引用到「文档 X 第 N 段」，检索做成一个 `search_docs` 工具走现有 registry；4b：检索评测集 30–50 条，`recall@5` 有基线（首版目标 ≥ 0.8）并接进 `make eval`；4c：改动后 `recall@5` / MRR 超过 4b 基线才保留 | 能力缺口是「答不了我文档里怎么写的」；但先把**检索指标**做成门禁，再谈 hybrid 与 rerank——没有基线时换检索方案只是换感觉 |
| P0-5 | README 当产品页：一句话定位 + 架构图 + demo GIF + 30 秒命令 | 2 h | 陌生人照 README 能在 3 分钟内跑起来 | 90% 的开源项目死在 README |

> **P0-4 的两条前置**（不满足就别开 4a）：
> ① **上下文预算控制**（= P1-4，半天）：现在 `service/chat.py` 把工具结果原文塞进 messages，只有 2MB 与 4000 字上限；10 段召回或一个大文件会直接顶穿 `agent_context_budget`，症状看起来像「检索不准」。
> ② **换 Database 镜像**（半天）：官方 `postgres:18.6-trixie` 不含 `vector` 扩展，要先切到带 pgvector 的镜像并重建数据卷。中文检索第一版走「向量召回 + rerank」，**不碰 `zhparser`**（要自建镜像，中文全文索引留到 4c 再评估）。

### P1 该做（P0 完成后，或与 P0 并行时插空；P1-4 例外——它是 P0-4a 的前置）

| # | 事项 | 耗时 | 说明 |
| --- | --- | --- | --- |
| P1-1 | bad case 表：50 条分类（工具选错 / 参数错 / 循环 / 幻觉 / 上下文丢失）+ 修复前后数字 | 1 天 | 失败模式比成功案例更能说明理解深度 |
| P1-2 | Prompt 版本化 + 一次 A/B | 半天 | 依赖 P0-2 的 eval 才能做，顺序不能反 |
| P1-3 | 限流 / 重试 / 超时 / 错误码统一 | 半天 | 后端基本功；Go 网关会复用同一套 |
| P1-4 | 工具结果进上下文的**预算控制**：`read_file` 分页 + 首尾截断 + 单回合预算（**P0-4a 的前置，先做**） | 半天 | 2MB 上限只防内存炸，不防上下文炸——长工具输出是 ReAct 最常见的失败源 |
| P1-5 | `move_file` / `make_dir`（v3 缩编后的全部内容） | 半天 | 「整理文件夹」是唯一真有 agent 味的 demo，README GIF 用它 |
| P1-6 | 对外技术复盘 4 篇（标题已定，见「七、文档纪律」第 3 条） | 1-2 天 | 素材现成，写完首发掘金 |
| P1-7 | 工具调用审计表 `tool_call`：session / turn_id / step / tool / 来源（mcp_server 或 null）/ args 摘要 / result 摘要 / 耗时 / 是否确认 / 是否重试（**排在 P0-4 之前**，检索调用也进账） | 半天 | 埋点位置只有 `tool/registry.py` 的 `execute`（唯一执行入口）。它同时是**轨迹的底座**：`session → turn → step → tool_call` 四层就是可读的时间线，前端时间线排在 P2-6（P0-4 之后） |
| P1-8 | TTFT 采集 + 状态条 tok/s 拆「端到端 / 纯解码」两个口径 | 半天 | 现在是 completion ÷ 累计 latency（含首字等待），只能横向比，不能当解码速度引用 |

### P2 可选（主线完成后再说）

| # | 事项 | 耗时 | 说明 |
| --- | --- | --- | --- |
| P2-1 | Go LLM 网关（最小可用清单）：多供应商路由 + 1s 内失败切换 / 令牌桶限流 / **流式透传不缓冲**（客户端断开要 cancel 上游）/ 成本归属（复用 `llm_call` 口径）/ `/metrics`；不自己造推理引擎 | 2 周 | **AI Infra 方向的敲门砖**；独立仓库，与 Converge 拼成「Python 应用层 + Go 网关层」；验收 = 接两家真供应商、流式首字不被缓冲、一份成本报表 |
| P2-2 | 长期记忆 + 语义缓存（v4.4） | 1 周 | 加分项，非门槛 |
| P2-3 | 并发工具调用（v4.3） | 2 天 | 可裁剪，对三个验收场景无刚需 |
| P2-4 | 工具路由 / 按需加载（dynamic tool loading） | 2 天 | **到条件才做**：工具 > 20 个，或工具描述占 > 2k token；这是「工具可以变多、但每轮上下文不变大」的唯一解法 |
| P2-5 | MCP：先做 client——外部 MCP 工具动态注册进 registry，走同一套四档权限与 `tool_call` 审计；server 单独仓库 `erp-mcp`，≤ 8 个只读工具、mock 数据源 | client 1–2 天 / server 1–2 天 | 现在不做：工具来源收口只是 registry 里一条改动，等主线（部署 + RAG + 审计）稳定后一次做完，避免边写 RAG 边改工具层 |
| P2-6 | **轨迹时间线**：`turn` 表（id / session_id / user_text / status / started_at / ended_at / error）+ `turn_id` 外键 + `seq` 单调序号（同毫秒事件可稳定排序）+ `GET /api/v1/sessions/{id}/turns/{turn_id}/trace` + 前端时间线（steps 折叠、长结果截断、状态色、耗时条） | 后端 3h / 前端 1 天 | **P0-4 之后第一件**（用户 2026-12-13 定）：它是「多 Agent 归因」的前置——没有 trace，两个 agent 一起失败只会看到成本翻倍 |
| P2-7 | **多 Agent / 编队**（最小版）：`_react` 加派发分支 + 子 session（`session.parent_session_id`）+ 并发上限 + 父子共享预算切分 + 取消级联（停止要杀掉所有子 agent）+ 子结果摘要回注 | 3–5 天 | **P2-6 之后做**：前置是 trace（归因）+ P1-4（预算），否则一个子 agent 能烧光全部额度且查不出为什么 |

### 暂缓（现在不做；触发条件满足再做——写清触发条件，「暂缓」才不会变成「遗忘」）

| 事项 | 触发条件 | 为什么现在不做 |
| --- | --- | --- |
| **多账户 / 多租户**（注册、按人归属、额度） | 要给本人以外的人长期使用，或对外 demo 必须带账号 | 一旦有人能输入 prompt 驱动工具，就要同时接手越权、额度、滥用、提示注入与内容责任；先把单用户主线（部署 + RAG + 审计）做完，再开这一层 |
| **v3 文档工具集**：Word / Excel / md_to_html | 有真实用户要求导出 Office，或 README demo 需要 | 实现成本低但收益也低；先做 RAG 与检索评测，单位时间产出更高 |
| **MCP**（client / server = P2-5） | 有真实外部系统要接，或主线（部署 + RAG + 审计）稳定后 | 工具来源收口只是 registry 里一条改动，现在做会打断 RAG 的连续性 |


### 明确不做（再想也不做，写下来是为了不再反复纠结）

| 事项 | 为什么砍 |
| --- | --- |
| Milvus 换库 / 向量库迁移 | RAG 从 0 开始，第一步是把 pgvector 用起来；**没有召回数据时「换库」没有意义**（原计划里的「换一次向量库比延迟」要等有基线才成立） |
| v5 Tauri 桌面壳 | 要学 Rust，且对产品形态没有实质改变；真想要桌面感，一天能糊个壳，不进主线 |
| K8s 深水区 / 灰度发布 | 单实例项目讲不清灰度，硬凹反而露怯；只需「能部署能排障」 |
| GraphRAG | 索引用 LLM 抽实体关系，成本比普通索引高一个量级；没有 `recall@5` 基线时，无法证明它比「向量 + rerank」好 |
| 全量 API → MCP 映射 | 工具数 > 8 即停——工具的消费者是模型不是人，工具越多选择越差、上下文越大 |

## 四、里程碑（M1-M5）

| 里程碑 | 事项 | 验收 |
| --- | --- | --- |
| M1 | P0-1 token 落库 + 成本视图 | ✅ `llm_call` + `/api/metrics/usage` 能算出每回合 token 与成本 |
| M2 | P0-2 Eval 20 条 | ✅ 指标表第一版：100% / 2.7 步 / P50 5.3s / 0.0181 元（run `20261213-182557`） |
| M3 | P0-3 部署：容器 + CI + 公网 + 登录与会话归属 | 公网 URL 可访问；未登录 401；越权 404；CI 连不上库时必须红 |
| M4 | P0-4 RAG：`search_docs` 工具 + 检索评测集 + rerank | `recall@5` ≥ 0.8 且进 `make eval`；问答能引用到具体段落 |
| M5 | P0-5 README + demo GIF | 陌生人在 3 分钟内跑起来 |

## 五、版本路线（调整后）

| 版本 | 原范围 | 调整后 | 说明 |
| --- | --- | --- | --- |
| v1 | 对话基座 | ✅ 已完成 | 见 [plan-v1.md](plan-v1.md) |
| v2 | ReAct + 文件 + 命令 | ✅ 已完成：ReAct 循环 + 7 个工具 + 断点续跑（confirm/ask_user/resume）+ 只读白名单 + 沙箱 | 见 [plan-v2.md](plan-v2.md) |
| v3 | 文档工具 + 规划 + 前端 | **缩编 70%**：只留 `move_file`/`make_dir`（P1-5）；前端已提前实现 | 见 [plan-v3.md](plan-v3.md) |
| v4 | RAG + 上下文工程 + Eval | **整体提前**：v4.0 Eval → P0-2（✅ 已落地），v4.2 RAG → P0-4，v4.1 上下文工程并入 P1-4（P0-4 前置） | 见 [plan-v4.md](plan-v4.md) |
| v5 | Tauri 桌面壳 | **暂缓**，不进主线 | 见 [plan-v5.md](plan-v5.md) |
| P2-1 | Go LLM 网关 | 独立小项目，不与本项目同仓 | 见「三、P2」 |

## 六、对外产出

项目本身的对外交付物（除代码外）：

1. 公网 demo 地址（登录制、不开放注册）+ 30 秒 GIF（M3 / M5 之后挂 README 顶部）
2. 指标表：任务成功率、平均 token 成本、P95 延迟、RAG 的 `recall@5` / MRR（M2 / M4 产出，README 直接引用）
3. 4 篇技术复盘（标题见「七、文档纪律」第 3 条；公网地址与监控截图在 P0-3 后补齐）
4. **节奏：每到里程碑写一篇，不攒到最后。** M2 已有素材（三次评测跑出两个真 bug）、M3 有部署与鉴权、M4 有 `recall@5` 数字；攒到项目结束再写，通常就写不出来了。

## 七、文档纪律（本文件生效后）

1. **不再新增「总览/规划」类文档。** 本文件是唯一总览；新内容要么成为某版 `plan-v*.md` 的实现记录，要么成为对外文章。只有真正开新版本时才建 `plan-v6.md`（见「八」第 4 条）。
2. **先做后写。** 实现记录只在功能落地后写（原方案 → 后果 → 原因 → 现方案），不提前写规划。
3. **文档量 ≈ 代码量 = 负债。** 现有的踩坑与方案变更记录，改写成 3 篇对外技术复盘（比再写一份 plan 收益高 10 倍）：
   - 《FastAPI 流式响应里，`asyncio.wait_for` 会杀掉你的上游生成器》——`router/chat.py` 心跳注释
   - 《把 Agent 的断点存进数据库：一次「绝不重跑已执行工具」的设计》——`service/chat.py` 的 pending + `call_index`
   - 《OpenAI 流式 `tool_calls` 分片拼接：完整规则和一个真实断帧复现》——`tool/calls.py`
   - 《从内存计数到 Prometheus：给 Agent 后端搭一块能看的仪表盘》——`common/obs.py` + `/metrics`（P0-3 之后）
4. **新文档必须替代旧文档，而不是叠加。** 拆文件之前先问：这份内容会不会在三个月后还在被读？
5. **记录与待办分开。** 踩坑、方案变更写进 `plan-vN.md` 的实现记录；任务与排期只写本文件「三、执行优先级」。两份清单同时存在时，以本文件为准。

## 八、文档分工与决策日志索引

三类文档各说一件事，不许互相覆盖：

- **`plan.md`（本文件）只回答**：现在做什么、做到哪了、下一步是什么。
- **`plan-vN.md` 只回答**：这个版本当时怎么定的、踩了什么坑、怎么修的。
- **`plan-common.md` 只回答**：横切约定（API 信封、安全边界、ADR 选型规则）。

**任务清单只有一个真相源：本文件「三、执行优先级」。** v-file 里的任务清单只作历史细节参考，一律标注「已归档」，不再当待办用。

| 文档 | 只回答什么 | 实现记录 | 状态 |
| --- | --- | --- | --- |
| [plan-v1.md](plan-v1.md) | 对话基座怎么搭起来的 | **13 条**（#01–#13）：审计字段七件套、`Identity(always=True)`、SSE 首帧带 session_id、传输无关 runner、client 按 event loop 复用（含 WS→SSE 选型复盘）、空闲心跳 | ✅ 已实现，只增不改 |
| [plan-v2.md](plan-v2.md) | ReAct 与工具怎么落地的 | **14 条**（#1–#14）：工具失败回灌、`max_steps` 显式终态帧、异常 rollback 兜底、中间 assistant 正文不落库、`finish_reason` 截断被当正常完成、同步 IO 卡事件循环、断点存库分段续跑、`ask_user` 去超时、观测埋点 + `/metrics`、修正 #9 的 usage 漏账、**四档权限 + 会话工作区**、**步数上限放宽 + 空转检测**、**干脆去掉步数上限：终止条件换成进展/资源**、**只读白名单的 Windows 归一（评测查出）** | ✅ 已实现，只增不改 |
| [plan-v3.md](plan-v3.md) | 文档工具为什么缩编 | 0（未开始） | ⏸ 缩编 −70%，只剩 `move_file`/`make_dir`（P1-5） |
| [plan-v4.md](plan-v4.md) | Eval 与 RAG 怎么拆进 P0 | **1 条**（#1）：v4.0 Eval 基线的实现记录，含两处与原始规划的有意偏离 | ⬆ v4.0 已落地（= P0-2），v4.2 → P0-4（拆 4a/4b/4c），v4.1 → P1-4 |
| [plan-v5.md](plan-v5.md) | 桌面壳为什么暂缓 | 0（未开始） | ⏸ 暂缓，不进主线 |
| [plan-common.md](plan-common.md) | 可观测性 / 工程质量 / API 信封 / 边界决策 | — | 全程遵循 |

### 写记录的硬规则

1. **新踩坑只写进已实现的版本文件**（v1/v2）。发生在 v3 之后新代码上的问题，等新版本文件建好再写；**不许在 v3/v4/v5 里预写「实现记录」**——空着的占位区会诱导人先想好要踩什么坑。
2. **每条四段，口径只认 [AGENTS.md](../AGENTS.md)「三、怎么写」**：原方案 → 后果 → 原因 → 现方案；其中「现方案」必须带证据（commit hash 或 `tests/test_xxx.py::test_yyy`）。现有 22 条普遍缺证据，已排一次回填。
3. **已完成版本只增不改**：追加编号，不改写历史结论；要推翻就新增一条「修正 #NN」。
4. **只在真正开新版本时建 `plan-v6.md`**，且第一版只写目标 + 验收，不写任务清单。

> 本文档拆分自原 1077 行单一 plan.md，章节编号保持原样（如「[见 2.5](plan-v2.md)」指向第二版的 2.5 节），跨文件引用已改为链接。
