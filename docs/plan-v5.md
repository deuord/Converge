# 第五版：桌面应用（三端收口）

> [← 返回总览](plan.md)

> **2026-12 暂缓**：本版不进主线——对产品形态收益 ≈ 0，且要额外学 Rust。真需要桌面感时，一天即可糊出一个
> Tauri 壳，届时直接参考下方正文。主线资源全部押在 Eval / RAG / 部署上（见 [plan.md](plan.md) 的 P0）。

## 5.1 目标
用 Tauri 把 Web 前端包成桌面应用（Windows / macOS），完成三端收口：CLI、Web、桌面 app 共用同一套 runner 后端。桌面端是"壳"，不新增任何 agent 能力。

生产级工程项（代码签名、自动更新、崩溃上报、安全加固等）不在本版，先跑通三端再迭代。

切片路线:

| 切片 | 内容 | 验收 |
| --- | --- | --- |
| v5.0 | Tauri 壳:内嵌 Web 前端 + 拉起本地 FastAPI 子进程 | 桌面窗口多轮对话跑通 |
| v5.1 | 打包分发:Windows + macOS 安装包 | 安装包可装、可跑 |
## 5.2 新增能力
Tauri 壳:内嵌 Web 前端(前端代码原样复用),主进程拉起本地 FastAPI 后端子进程,窗口连 localhost WS
打包:打包为 Windows / macOS 安装包,后端 Python 一并打进资源目录
三端共用 runner:CLI / Web / 桌面 app 调同一套 service/chat_service + tools + store,后端零改动
## 5.3 目录新增
desktop/                   # Tauri 项目(壳 + 打包配置)
├── src/                   # 前端入口(引用 web/ 构建产物)
├── src-tauri/             # Rust 侧:拉起后端子进程、窗口管理
└── tauri.conf.json
## 5.4 任务清单
v5.0:Tauri 壳

Tauri 脚手架:窗口内嵌前端,连本地 FastAPI(HTTP + SSE,[见 2.5](plan-v2.md))

后端子进程:app 启动拉起 FastAPI,退出时回收

验收:桌面窗口多轮对话 / 命令确认 / 文件面板与 Web 一致
v5.1:打包分发

Windows 打包(.exe / .msi)

macOS 打包(.dmg / .app)

验收:干净环境安装后能启动
## 5.5 验收
桌面端:双击打开 app,流式对话 / 命令确认弹窗 / 文件面板 / 模型切换与 Web 一致
三端一致:同一指令在 CLI / Web / 桌面三端跑出相同结果(共用同一 runner)
打包:Windows / macOS 各出安装包,可安装启动

---

## 实现记录（补细节区）

> 本节记录相对原规划的实际落地决策与偏差，随实现推进持续补充。
> 每条按「原方案 → 后果 → 原因 → 现方案」记，编号连续，新决策往下追加。

（本版本尚未实现，待补充。）
