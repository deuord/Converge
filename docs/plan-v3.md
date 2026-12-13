# 第三版：文档处理 + 规划 + 前端

> [← 返回总览](plan.md)

> **2026-12 缩编（-70%）**：本版原含「文档处理工具集 + 规划 + 前端」，现只保留 `move_file` / `make_dir`
> （P1-5，加在 `tool/file.py`）。Word / Excel / md_to_html 全部砍掉——写它们只需一天，且任何会 pandas 的人都能写，只在有真实用户要求时再加；
> 前端已由独立仓库 `converge-web` 提前实现，不在本版排期。下方正文保留原规划，作为历史记录。

## 3.1 目标
在 v2 的 ReAct 循环上补齐四块,覆盖三个验收场景:整理文件夹、统计CSV月度总额、md转HTML。

① 文档处理工具集 ← 大头 ② 规划能力(planning prompt + plan 事件) ③ 前端可视化(plan + tool_call 过程展示,v1.3 的前端也在这里做) ④ 端到端验收(三场景)

切片路线:

| 切片 | 内容 | 验收 |
| --- | --- | --- |
| v3.0 | 文档处理工具集:CSV / Excel / Word / md_to_html | 各工具单独可用 |
| v3.1 | 文件工具补充 + 规划能力:move_file / make_dir + plan prompt + plan 事件 | 整理文件夹可规划执行 |
| v3.2 | 前端可视化:对话 UI + plan/tool_call 展示 + 确认弹窗 + 文件面板 | 前端跑通所有协议 |
| v3.3 | 端到端验收:三场景串联 | 三场景端到端跑通 |
## 3.2 新增能力
① 文档处理工具集
read_csv(path) -> rows / summary_csv(path, group_by_col, agg_col, agg_func) — 月度总额走这个
read_excel(path) / write_excel(path, data)
read_docx(path) / write_docx(path, content)
md→HTML:走 markdown 库,直接在 file 工具里加 md_to_html(path) → 写回 xxx.html
①b 文件工具补充（整理文件夹场景用）
move_file(src, dst) — 移动/重命名文件，支持批量（src 可传 glob 模式）
make_dir(path) — 创建目录（含父目录，等价 mkdir -p）
都加在已有的 tools/file.py 里，不新建文件
⚠️ 危险工具扩展机制（v3 同步落地，避免硬编码 if 蔓延）：

v2 的 if c["name"] == "run_command" 硬编码拦截在 v3 加 move_file（批量）时就不能再用了——新增危险工具（move_file / 未来 delete_file / network_request / send_email）都得改 runner 的 if 分支，违反"工具自包含"原则，业界反模式
业界主流：工具 schema 声明 requires_confirmation（或 danger_level: "safe"|"confirm"|"destructive"），runner 看 schema 字段决定是否拦截——Cursor / Claude Computer Use / OpenAI Functions 都走这套
v3 改造：tools/registry.py 工具 schema 加 requires_confirmation: bool（默认 false），注册时声明；runner 把 if c["name"] == "run_command" 改成 if _registry.needs_confirm(c["name"])，run_command / move_file 等危险工具各自在 schema 里声明 requires_confirmation: true
当前 v2 不动：只有 run_command 一个危险工具，硬编码 if 反而清晰（plan §2.6 自己说了"不引入额外抽象"）。本节是 v3 的预告，避免到时候又随手加 if c["name"] == "move_file"
详见 ADR-0004 边界 1
② 规划能力
任务规划 prompt 模板(系统提示引导先列步骤再执行)
plan 事件推给前端,展示执行计划
②b 结构化输出(JSON mode)
response_format={"type": "json_object"}:要求 LLM 返回合法 JSON(如 summary_csv 的统计结果、任务规划步骤),保证下游可程序化解析
pydantic 校验:返回 JSON 用对应 schema 校验,不合法 → 附错误提示重试(默认 1-2 次)→ 仍失败降级为自由文本
定位:v4.0 Eval 的自动化判定依赖"输出可解析",先在此落地
③ 前端可视化(v1.3 的前端在此完成)
仿 trae-work/codex 对话 UI,读 SSE 渲染流式 token
展示 plan(执行计划)+ tool_call(中间步骤)过程
命令确认弹窗:展示 cmd + cwd,确认/拒绝按钮
write/edit 改动 diff 预览(7.1 已定:改动可见而非每步确认,v2 不加确认靠这里兜)
"我的文件"面板:列出最近访问文件,点击在线查看/编辑
## 3.3 目录新增
app/
├── tools/
│   └── docproc/
│       ├── __init__.py
│       ├── csv.py             # read_csv / summary_csv
│       ├── excel.py           # read_excel / write_excel
│       ├── word.py            # read_docx / write_docx
│       └── markdown.py        # md_to_html
├── agent/
│   └── prompts.py             # 规划系统提示模板
└── web/                       # 前端(原 v1.3,并入这里)
## 3.4 HTTP + SSE 新增事件
沿用 2.5 的两个端点(发消息 / 提交回答),只是 SSE 的 data: 里多一种事件:

{"type": "plan", "session_id": "xxx", "steps": ["...", "..."]}
## 3.5 任务清单（已归档，排期以 [plan.md](plan.md) 为准）

> ⚠️ 本节是 2026-12 缩编前的原始切片，**不再作为待办**。v3 现存只有 `move_file` / `make_dir`（`plan.md` P1-5）；前端各项已由 [converge-web](https://github.com/deuord/Converge-web) 实现。原文留作细节参考。
v3.0:文档处理工具集

CSV 工具:read + summary(按月聚合)

Excel 工具:read + write

Word 工具:read + write

md_to_html 工具:markdown 库渲染,写回原目录

结构化输出:response_format=json_object + pydantic 校验重试
v3.1:文件工具补充 + 规划能力

文件工具补充:move_file + make_dir（整理文件夹场景用，加在 tools/file.py）

规划 prompt 模板 + plan 事件:引导 LLM 先列步骤再执行
v3.2:前端可视化

对话 UI:仿 trae-work/codex,读 SSE 渲染流式 token(原 v1.3;用 fetch + ReadableStream,EventSource 只支持 GET)

plan / tool_call 过程展示

命令确认弹窗 + ask_user 问答 UI(回答后 POST /api/chat/resume 续跑)

"我的文件"面板:列出最近访问文件,点击在线查看/编辑

write/edit diff 预览(7.1 决策的兜底,v2 不加确认靠它)

模型选择器 UI:切换后按请求带 model 参数(ChatRequest.model),不再更新 session.model——该列已删除([见 2.4](plan-v2.md) 表参考注),模型归属下沉到 message 表

流式取消:前端"停止"按钮 → abort fetch(断流),无需调后端接口([见 2.2](plan-v2.md))
v3.3:端到端验收

验收场景串联:三场景端到端跑通
## 3.6 验收
整理文件夹:对话"把 ~/Downloads 里的图片归到一个子目录" → agent 列文件 → 规划 → 调 move → 报告结果
统计CSV月度总额:对话"统计 sales.csv 每月总额" → agent 调 summary_csv → 表格展示
md转HTML:对话"把 readme.md 转成 HTML" → agent 调 md_to_html → 生成 readme.html

---

## 实现记录（补细节区）

> 本节记录相对原规划的实际落地决策与偏差，随实现推进持续补充。
> 每条按「原方案 → 后果 → 原因 → 现方案」记，编号连续，新决策往下追加。

（本版本未开始。按 [plan.md](plan.md)「八、文档分工」第 1 条，**不预写**实现记录；开工后再按四段式逐条追加。）
