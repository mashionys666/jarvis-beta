# Jarvis OS

> English | [简体中文](#简体中文)

## English

**Jarvis OS** is a personal butler operating system with a calm, British-cinematic persona.

### Highlights
- **Four-tier lazy-loaded memory** + MemoryTree drawers: tiny cold-start context, deep recall on demand.
- **Multi-brain Orchestra routing**: tasks are routed to the best model and reasoning depth, with automatic fallback.
- **Desktop 3D HUD & Holographic Cockpit**: a floating assistant plus a live system overview.
- **Ring-0 DPAPI isolation**: secrets stay protected on the local machine.
- **Optional Cloud Sentinel & Sandbox Worker**: remote wake-up and isolated task execution, off by default.
- The standalone [Jarvis-Worker](worker/) avatar has its own job queue, sandbox runners and budget. Copy [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) to add your own automation or side-business workflow.

### Zero-config first boot
```
py -3 jarvis_ctl.py hud
```
or double-click `打开全息总览.vbs`. The first launch auto-bootstraps `instance/` from `templates/`.

### Configuration
1. `cp .env.example .env` and fill in only what you need.
2. Edit `instance/config.toml` (paths, cloud, worker, tools, network).
3. Switch language instantly: `JARVIS_LANG=en` (or `zh-CN`), or call `core.i18n.set_lang("en")`.

### License
Copyright 2026 mashionys. Licensed under [Apache-2.0](LICENSE).

---

## 简体中文

**Jarvis OS** 是一套个人管家操作系统，气质冷静克制，如电影版 J.A.R.V.I.S.。

### 核心特性
- **四层懒加载记忆** + MemoryTree 抽屉：冷启动上下文极小，按需深度召回。
- **多脑 Orchestra 路由**：按任务复杂度选择最合适的模型与思考深度，限流自动降级。
- **桌面 3D 悬浮窗与全息总览舱**：悬浮助手 + 实时系统总览。
- **Ring-0 DPAPI 隔离**：密钥仅在本机受保护。
- **可选云端哨兵与沙箱 Worker**：远程唤醒与隔离执行，默认关闭。
- 独立工作分身 [Jarvis-Worker](worker/) 配有自己的工单队列、沙箱执行器与预算。复制 [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) 即可接入自己的自动化或副业流程。

### 零配置首次启动
```
py -3 jarvis_ctl.py hud
```
或双击 `打开全息总览.vbs`。首次启动会自动从 `templates/` 生成 `instance/`。

### 配置指南
1. `cp .env.example .env`，只填写需要的项。
2. 编辑 `instance/config.toml`（路径、云端、Worker、工具、网络）。
3. 即时切换语言：`JARVIS_LANG=zh-CN`（或 `en`），或调用 `core.i18n.set_lang("zh-CN")`。

### 许可证
版权所有 © 2026 mashionys。项目采用 [Apache-2.0](LICENSE) 许可证。
