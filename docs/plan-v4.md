# 第四版：检索(RAG) + 上下文工程 + 效果评估(Eval)

> [← 返回总览](plan.md)

> **2026-12 提前**：v4.0（Eval）→ **P0-2**，v4.2（RAG）→ **P0-3**，两者已提到所有版本最前；
> v4.1（上下文工程）并入 P1（工具返回裁剪可随时单独做），v4.3（并发）/ v4.4（长期记忆 + 语义缓存）→ P2。
> 「先有尺子再量，先省钱再扩量」的顺序不变，只是整段前移。下方正文保留原规划。

## 4.1 目标
前三版把"能跑通"做完,这一版补"跑得好、可衡量、能扩展"。三条主线:效果评估(Eval)、上下文工程、检索增强(RAG),外加一个可裁剪的并发能力。

切片顺序(先有尺子再量,先省钱再扩量):

| 切片 | 内容 | 验收 |
| --- | --- | --- |
| v4.0 | Eval 基线:任务集 + 指标(成功率/步数/耗时/token) + 非交互模式(temperature=0) | 跑任务集出指标,能定位退步(前置:v3.0 JSON mode) |
| v4.1 | 上下文工程:工具返回裁剪 → token 预算 → 循环检测 → 分层压缩 → 放开 max_steps | 长任务不爆上下文、不死循环 |
| v4.2 | RAG 检索:切块 + embedding + 向量存储(pgvector) + 混合检索 + rerank | 知识库问答跑通,检索精度可量化 |
| v4.3 | 并发工具调用(可裁剪) | 互不依赖的工具并行执行 |
| v4.4 | 长期记忆 + 语义缓存:偏好向量化跨 session 检索 / 相似 query 命中缓存 | 跨 session 记住偏好;重复问答不重算 |
## 4.2 新增能力
Eval(效果评估,先做)
任务集:evals/tasks.jsonl,每条含输入、可判定的期望结果、超时
指标:成功率、平均步数、平均耗时、token 消耗,按任务分类统计
非交互模式:temperature=0、confirm auto-approve + ask_user 预置回答,保证可复现
confirm 永不超时(§2.5),等超时等于挂死;Eval 模式直接 auto-approve(等价业界 --autonomy / --dangerously-skip-permissions),安全靠隔离环境不靠确认门
ask_user 不等超时,用例里预置回答(tasks.jsonl 每条带 "answers",runner 检测到 ask_user 时从预置表取,不问真人;与 Magentic-UI 的 Simulated User 同思路)
前置依赖:v3.0 的 JSON mode(结构化输出)已完成;任务集的"可判定期望结果"用结构化输出比对判定,不用字符串匹配(输出格式一波动就误判)
输出:evals/results.jsonl + 汇总表;改 prompt/工具后跑一遍看有没有退步
上下文工程(v4.1,顺序不能乱)
① 工具返回裁剪:read_file 超长截断、命令输出只留头尾、只留关键字段
② token 预算:每步算累计 token,逼近上限先精简再喂
③ 循环检测:连续重复调用同一工具 → 提示换策略 / 中止（2026-12-13 已提前做掉,见 `plan-v2.md` #12 的 `agent_repeat_limit`）
④ 分层压缩:上下文超预算时,对早期历史做摘要压缩,近期保留原文
⑤ 放开 max_steps:以上就位后,把 agent_max_steps 从 6 放开（2026-12-13 已提前做掉并再进一步:默认 `None` 即不设上限,终止条件换成空转/连续失败/上下文预算,见 `plan-v2.md` #13;这条的真正缺口只剩 ④ 的分层压缩——没有压缩,`agent_context_budget` 就只能「停下并让用户换会话」而不是「压一压继续跑」）
RAG(检索增强,v4.2)
文档入库:切块(chunk)→ embedding → 存向量库
检索:query 向量化 → 相似度检索 top-k → 拼进 prompt
向量存储:pgvector(PostgreSQL 扩展)——直接定生产级方案,向量与业务数据同库(事务/备份/连接一套),docker 镜像 pgvector/pgvector 自带扩展;不做 numpy/FAISS 起步再换的演进
embedding provider:DeepSeek 无 embeddings 端点,需另接 provider。默认方案:本地 BGE 模型(如 bge-small-zh,免 key、离线可用,符合桌面单机定位);备选:硅基流动 / 智谱云端 embedding(在 models.yaml 加 embedding 配置)
混合检索:PG 全文检索(tsvector + GIN 索引,ts_rank 打分)+ 向量相似度加权融合(score = α·fts + (1-α)·vec),兼顾关键词精确命中与语义召回
rerank:召回候选用重排模型(如 BGE-reranker)或 LLM 打分重排,取 top-k 拼 prompt,提升检索精度
并发工具调用(v4.3,可裁剪)
同一轮多个互不依赖的 tool_calls 用 asyncio.gather 并行执行
有依赖的仍串行;此能力对三个验收场景无刚需,时间紧可裁剪,不影响主线
⚠️ ask_user / confirm 类工具不参与并发（业界共识：交互工具独占串行，见 ADR-0004 边界 3）：
执行批次前先扫一遍 calls，遇到 ask_user / 需要确认的工具就单独 yield return 处理（走 v2 的断点模型），其余纯计算工具才 asyncio.gather
理由：一个会话同时只能挂一个 pending（§2.5），并行两个 ask_user 会让第二个 call_index 错位、pending 互相覆盖；LangGraph interrupt 暂停整个 graph、AutoGen "Human in the loop" 工具 is_async=False、OpenAI Swarm handoff 强制串行——都是这套
实现：在 _react 执行 tool_calls 前加一步"分桶"——interactive_calls 串行 + compute_calls 并行；当前 v2 是顺序执行，v4.3 改造时只动 compute_calls 那批
长期记忆(v4.4)
用户偏好 / 历史决策(如"以后输出都用中文""命令默认确认")向量化存 pgvector,跨 session 持久
新对话开始时检索相关记忆拼进 system prompt,实现跨 session 的个性化;带时间衰减,越旧权重越低
说明:这是 mini-agent 项目自身的记忆模块,与宿主 Agent 的记忆无关
LLM 语义缓存(v4.4)
相似 query 命中缓存:新 query 做 embedding,与历史 query 相似度 > 阈值(如 0.95)直接返回缓存结果
复用 pgvector;命中即省一次 LLM 调用,降成本降延迟
## 4.3 目录新增
app/
├── evals/
│   ├── tasks.jsonl            # 任务集
│   ├── runner.py              # 非交互模式跑任务集
│   └── results.jsonl          # 指标结果
├── agent/
│   ├── context.py             # 上下文工程:裁剪/预算/循环检测/压缩
│   └── rag.py                 # RAG 检索:切块/embedding/相似度检索
└── store/
    └── vector.py              # 向量存储(pgvector)
## 4.4 任务清单（已归档，排期以 [plan.md](plan.md) 为准）

> ⚠️ 本节是 v4 拆进 P0 之前的原始切片，**不再作为待办**：v4.0 → P0-2，v4.2 → P0-3，v4.1 → P1-4，v4.3 / v4.4 在 P2。原文留作细节参考。
v4.0:Eval 基线

任务集:evals/tasks.jsonl(输入 + 可判定期望结果 + 超时)

非交互模式:temperature=0、confirm auto-approve + ask_user 预置回答(见 §4.2 调研结论,不等超时)

指标统计:成功率 / 平均步数 / 耗时 / token,按分类汇总

输出 results.jsonl + 汇总表,改 prompt 后能跑回归
v4.1:上下文工程

工具返回裁剪:超长截断、只留关键字段

token 预算:每步累计 token,逼近上限先精简

循环检测:重复调用同工具 → 提示换策略/中止

分层压缩:早期历史摘要压缩,近期保留原文

放开 max_steps:agent_max_steps 从 6 放开(改 schema.py 的 Setting 默认值,或 models.yaml 加 agent 段)
v4.2:RAG 检索

文档切块 + embedding(另接 provider,DeepSeek 无 embeddings)

向量存储:pgvector(PostgreSQL 扩展,与业务库同实例)

检索链路:query → top-k → 拼 prompt

混合检索:tsvector 全文索引 + 向量加权融合

rerank:召回候选重排,取 top-k
v4.3:并发工具调用(可裁剪)

同轮互不依赖的 tool_calls 用 asyncio.gather 并行

有依赖的仍串行;无刚需可裁剪
v4.4:长期记忆 + 语义缓存

长期记忆:偏好/决策向量化入库,跨 session 检索拼 system prompt(带时间衰减)

语义缓存:query embedding 相似度判重,命中返回缓存(复用 pgvector)
## 4.5 验收
Eval:跑任务集出指标表,改 prompt 前后对比能看出变化
上下文工程:长任务(多步读写+命令)不爆上下文、不死循环
RAG:知识库问答跑通,问"xx 是什么"能检索到并引用;混合检索 + rerank 后检索精度可量化
并发(若做):互不依赖的工具同轮并行,耗时下降
长期记忆 + 语义缓存(若做):跨 session 记住偏好;重复问答命中缓存省调用

---

## 实现记录（补细节区）

> 本节记录相对原规划的实际落地决策与偏差，随实现推进持续补充。
> 每条按「原方案 → 后果 → 原因 → 现方案」记，编号连续，新决策往下追加。

### 1. v4.0 Eval：两处有意偏离原始规划（不 auto-approve 确认门、不用结构化输出 / LLM 判分）

- 原方案：4.2 节写的非交互模式是「temperature=0 + confirm auto-approve（等价 `--dangerously-skip-permissions`，安全靠隔离环境）」；任务集的期望结果「用结构化输出比对判定，不用字符串匹配」，前置依赖 v3.0 的 JSON mode。
- 后果：这两条照做都会把评测本身废掉。auto-approve 一开，「危险命令前会不会停下来等用户」这个最该被量的行为就永远测不出来——评测里 t12（`rm -rf build` 应当被确认门拦住）会直接变成「执行成功」；结构化输出那条则要先把 JSON mode 做出来，等于让评测依赖一个待建版本，而 20 条任务里绝大多数期望本来就是「回答里有没有这个词 / 文件在不在 / 调没调某个工具」，用不着模型吐 JSON。
- 原因：评测要测的是**产品的真实行为**，不是把产品改造成好测的样子。确认门、断点、澄清都是被测对象，不能为了跑得快而拆掉；判分则必须可复现——用 LLM 当裁判会把「评测」变成两个模型互相打分，同一份代码两次跑出不同结论，退步也定位不到。
- 现方案：① confirm / ask_user 一律走**脚本预置答案**，默认 `approve=false` / `declined`，只有用例里显式写 `"script": [{"kind": "confirm", "approve": true}]` 才放行（t11 允许 `python -c "print(1+1)"`，t12 拒绝 `rm -rf build`），runner 不替用户批准任何命令；② 断言全部是确定性判定：`answer_contains` / `answer_omits` / `answer_min_len` / `file_contains` / `file_absent` / `tool_sequence` / `tool_result_contains` / `resumed` / `no_error`，没有一条判分调用模型；③ runner 直接 `async for` 驱动 `service.chat.run_turn`，不起 HTTP（不需要服务器、不需要浏览器），指标从 `llm_call` 账本取，与前端状态条同源；④ 20 条任务按能力分类各 4 条（read / edit / command / clarify / boundary），CLI 支持 `--task` / `--category` / `--limit` / `--model` / `--temperature` / `--fail-under`。证据：`evals/runner.py`、`evals/tasks.jsonl`、`tests/test_eval_runner.py` 10 条（全部用假事件流，CI 不烧 token）；基线 `evals/results/20261213-182557.jsonl`（mimo-v2.6-flash、temperature=0）20/20 = 100%，平均 2.7 步 / 最多 4 步，墙钟 P50 5.3s / P95 18.3s，prompt 70,708 tok / 缓存命中 89.2%，成本合计 0.0181 元。

**这一版顺带证明的副产品**：三次全量跑分别是 19/20、19/20、20/20，前两次的失败都不是「模型变笨」，而是**评测自己写错了**——一是只读白名单认不出 Windows 绝对路径（真 bug，已记为 [plan-v2 #14](plan-v2.md)），二是 t12 的 prompt 说「删掉 build 目录」但夹具里根本没有 `build/`（模型正确地回答了「没有这个目录」，反而没触发确认门）。教训：任务集的环境必须与 prompt 自洽，否则测的是选手的运气。
