# Jarvis OS

> **简体中文** | [English](#english)

## 简体中文

**Jarvis OS** 是运行在你自己电脑上的个人 AI 管家系统——克制、平视、具备持久分层记忆与桌面/多端协同能力。

### ⚠️ 部署前必读（前提说明）
1. **运行环境**：Windows 10 / 11，本机已安装 `Python 3.11+` 与 `Git`。
2. **自备 AI 模型（BYO-AI）**：Jarvis 本身是本地管家底座，**不捆绑算力、不提供内置免费密钥**。您只需自备以下任意一种即可点亮大脑：
   - **本地订阅账号（零额外 API 费，推荐）**：已登录 `Antigravity (agy)` 或 `OpenAI Codex CLI`；
   - **或任意 API Key**：DeepSeek、OpenAI、Gemini 或任意兼容 OpenAI/Anthropic 协议的接口密钥。

### 🚀 最简部署方式（二选一）

**方式一：复制下方最简 Prompt 发给你手头的任意编码 AI（Codex / Cursor / Claude Code / Antigravity）**
```text
请帮我把 https://github.com/mashionys666/jarvis-beta.git 克隆到本地目录，并运行仓库根目录下的 一键安装启动_Setup.bat（或执行 py -3 jarvis_ctl.py install）拉起 Jarvis 总览窗。窗口弹出后请直接结束——不要修改任何配置文件，也不要在对话里代做新手引导，后续绑定与初次认识交给 Jarvis 自己引导我完成。
```

**方式二：手动一键启动**
1. 克隆仓库或下载解压后，直接双击根目录 **`一键安装启动_Setup.bat`**（自动准备 `.venv` 依赖、生成桌面 **Jarvis 助手** 与 **Jarvis 总览** 快捷方式并打开窗口）。
2. 窗口打开后，跟着 Jarvis 自带的聚光灯指引连接你的 AI 账号、点选星核周围的破冰气泡即可开始使用。

### 核心能力与日常维护
- **轻量化分层记忆**：冷启动仅按需挂载核心摘要，历史细节归入本地检索库。
- **多模型自动路由**：按任务难度自动调度快答与深度推理模型，支持额度预警与失败自动切换。
- **桌面 3D 悬浮窗与极简总览**：原生文件拖放、剪贴板粘图、双击收起与任务栏一键切换；微信、邮箱盯盘、飞书与独立工作分身 [Jarvis-Worker](worker/) 默认关闭，可按需在能力面板启用（复制 [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) 可扩展自定义自动化流水线）。
- **一键无损更新**：在总览窗设置底部点击 **「检查更新」** 或运行 `py -3 jarvis_ctl.py update --apply`，仅升级引擎代码，`instance/` 记忆、`.env` 密钥与模型配置原封保留。

### 许可证
版权所有 © 2026 mashionys。项目采用 [Apache-2.0](LICENSE) 许可证。

---

## English

**Jarvis OS** is a local-first personal AI butler operating system built for calm, high-signal daily collaboration.

### ⚠️ Prerequisites (Bring Your Own AI)
1. **System**: Windows 10 / 11 with `Python 3.11+` and `Git` installed.
2. **Bring Your Own AI Brain**: Jarvis OS is the local butler runtime and memory hub — **it does not bundle paid model credits or API keys**. Prepare **at least one** of the following:
   - **Subscription CLI (Zero extra API cost, recommended)**: signed-in `Antigravity (agy)` or `OpenAI Codex CLI`;
   - **Or any API Key**: OpenAI, Gemini, DeepSeek, or any OpenAI/Anthropic-compatible endpoint.

### 🚀 Quickest Setup (Pick One)

**Option 1: Paste this minimal prompt into any coding agent you already use (Codex / Cursor / Claude Code / Antigravity)**
```text
Clone https://github.com/mashionys666/jarvis-beta.git to a local folder and run 一键安装启动_Setup.bat (or py -3 jarvis_ctl.py install) to open the Jarvis Overview window. Stop immediately once the window opens — do not edit config files or walk me through onboarding in chat; let Jarvis's own built-in onboarding guide me directly.
```

**Option 2: Manual One-Click Launch**
1. Clone or unzip the repo and double-click **`一键安装启动_Setup.bat`** (sets up `.venv`, creates Desktop shortcuts, and opens the Jarvis Overview window).
2. Follow Jarvis's built-in spotlight guide and orbiting icebreaker bubbles to connect your AI account and start chatting.

### Key Capabilities & Updates
- **Four-tier lazy memory**: minimal cold-start context with local on-demand recall.
- **Multi-brain routing**: dispatches chat vs. deep tasks across your connected models with quota-aware fallback.
- **Desktop 3D HUD & Minimalist Overview**: native file drag-and-drop, clipboard paste, double-click/taskbar collapse, and optional [Jarvis-Worker](worker/) pipelines (copy [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) to add custom workflows).
- **Non-destructive updates**: click **Update** in Settings or run `py -3 jarvis_ctl.py update --apply` — upgrades engine code while keeping `instance/`, `.env`, and model settings intact.

### License
Copyright 2026 mashionys. Licensed under [Apache-2.0](LICENSE).
