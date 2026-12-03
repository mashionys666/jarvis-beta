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

### One-click install & first boot (Windows)
1. Double-click **`一键安装启动_Setup.bat`** (auto-prepares `.venv`, installs `requirements.txt`, creates **Jarvis 助手** & **Jarvis 总览舱** shortcuts on your Desktop, and launches the 3-step Cockpit onboarding guide).
2. Or run manually:
```
pip install -r requirements.txt
py -3 jarvis_ctl.py install
```

### Non-destructive updates
Click **Update (`检查更新`)** in the Cockpit top bar or run `py -3 jarvis_ctl.py update --apply` — updates engine files while keeping `instance/`, `.env`, and model settings intact.

### Configuration
1. Connect any subscription CLI or paste an API key in the Cockpit guided setup.
2. Optional skills (WeChat, Email, Feishu, Cloud Relay, Worker) stay off until unlocked in the Skill Matrix.
3. Switch language instantly in the Cockpit top bar (`中 | EN`) or set `JARVIS_LANG=en` (`zh-CN`).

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

### 一键安装与首次启动（Windows 推荐）
1. 直接双击根目录 **`一键安装启动_Setup.bat`**（自动配齐 `.venv` 依赖、在桌面生成 **Jarvis 助手** 与 **Jarvis 总览舱** 图标，并打开全息总览舱三步新手破冰引导）。
2. 或命令行手动运行：
```
pip install -r requirements.txt
py -3 jarvis_ctl.py install
```

### 一键无损更新
点击全息总览舱右上角 **「检查更新」** 或运行 `py -3 jarvis_ctl.py update --apply`——仅升级核心引擎，您的 `instance/` 记忆档案、`.env` 密钥与模型配置 100% 原封保留。

### 配置指南
1. 在首次启动的总览舱引导中登录订阅账号或填入任意 API Key 即可点亮大脑，随后通过星核环绕气泡完成初次认识。
2. 企业微信、邮箱盯盘、飞书与副业分身均已封装在「能力矩阵」中，按需解锁即可。
3. 顶部一键热切中英文（`中 | EN`），或设置 `JARVIS_LANG=zh-CN`（`en`）。

### 许可证
版权所有 © 2026 mashionys。项目采用 [Apache-2.0](LICENSE) 许可证。
