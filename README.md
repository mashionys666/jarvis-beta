# Jarvis OS

> **简体中文** | [English](#english)

## 简体中文

**Jarvis OS** 是运行在你自己电脑上的个人 AI 管家系统——克制、平视、具备持久分层记忆与桌面/多端协同能力。

**新电脑**　从 [GitHub Releases](https://github.com/mashionys666/jarvis-beta/releases/latest) 下载 Windows x64 安装程序。首次打开后连接自己的模型账号。换机需要单独迁移数据，下载程序不会自动带回旧电脑的记忆和凭据。

**从 1.1.0 升级**　在总览中点「检查更新」并确认安装。账号配置、记忆和定制保留在本机。官方清单验签失败时会中止更新，请勿绕过。详见 [Windows 安装与升级](docs/WINDOWS_APP.md)。

**从 1.0.1 升级**　先退出托盘、总览和后台，备份原目录。默认安装可用原版「检查更新」。手改过程序或主题代码时，请将新版源码 ZIP 解压至其他目录，双击其中的 `launchers\upgrade.vbs` 并选择旧目录。出现冲突请保留原文件，勿强制覆盖。可用同一助手回退。首次升级不要把安装器指向旧源码目录。

### ⚠️ 部署前必读（前提说明）
1. **运行环境**。Windows 10 / 11，启动器会按需安装 Python。通过 Git 克隆时需要 Git。
2. **自备 AI 模型（BYO-AI）**。在总览窗的「账号与 API 渠道」使用自己的订阅或 API Key。连接 OpenAI / Google 官方订阅需本机具备可正常访问对应官方服务的网络环境（未安装对应官方 CLI 时可一键自动引导安装并登录）；国内直连网络环境可直接填入 DeepSeek 等合规 API Key。
   - **订阅账号（推荐）**。选择 ChatGPT Plus/Pro 或 Google AI，Jarvis 会检测 Codex CLI 或 Antigravity，按需安装或引导下载，然后自动打开账号登录。
   - **API Key**。支持 DeepSeek、OpenAI、Gemini 及兼容 OpenAI/Anthropic 协议的接口。

在「我的模型」可以查看各个来源的主用型号、最近一次可读目录和手动实测记录。目录可读不能保证有权限或额度。刷新目录不会调用聊天模型，实测前会单独提示费用。自备中转请单独添加渠道，更换地址或协议时重新填写对应密钥。后台左上角显示本机版本，点击即可检查更新。详见 [1.2.12 升级说明](docs/RELEASE_1_2_12.md)。

### 🚀 最简部署方式（二选一）

**方式一：复制下方最简 Prompt 发给你手头的任意编码 AI（Codex / Cursor / Claude Code / Antigravity）**
```text
请帮我把 https://github.com/mashionys666/jarvis-beta.git 克隆到本地目录，并运行仓库根目录下的 启动 Jarvis.vbs（或执行 py -3 jarvis_ctl.py install）拉起 Jarvis 总览窗。窗口弹出后请直接结束——不要修改任何配置文件，也不要在对话里代做新手引导，后续绑定与初次认识交给 Jarvis 自己引导我完成。
```

**方式二：手动一键启动**
1. 克隆仓库或下载解压后，直接双击根目录 **`启动 Jarvis.vbs`**（自动准备 `.venv` 依赖、生成桌面 **Jarvis 助手** 与 **Jarvis 总览** 快捷方式并打开窗口）。
2. 窗口打开后，跟着 Jarvis 自带的聚光灯指引连接你的 AI 账号、点选星核周围的破冰气泡即可开始使用。

### 核心能力与日常维护

- **桌面语音输入**。点击麦克风或按住 F9 可听写中文、英文或中英混合内容，Esc 取消。首次启用需下载约 230 MB。音频在本机识别，文字插入光标处，由你确认发送。运行 `py -3 jarvis_ctl.py voice uninstall` 可移除语音组件。
- **管家互联与企业微信**。配置专属名字、六位配对和双人微信接入。见 [管家互联指南](docs/PEER_FEDERATION_GUIDE.md)和[自建服务器与个人仓](docs/SELF_HOSTED_VAULTS.md)。
- **轻量化分层记忆**：冷启动仅按需挂载核心摘要，历史细节归入本地检索库。
- **多模型自动路由**：按任务难度自动调度快答与深度推理模型，支持额度预警与失败自动切换。
- **桌面 3D 悬浮窗与极简总览**：原生文件拖放、剪贴板粘图、双击收起与任务栏一键切换；微信、邮箱盯盘、飞书与独立工作分身 [Jarvis-Worker](worker/) 默认关闭，可按需在能力面板启用（复制 [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) 可扩展自定义自动化流水线）。
- **一键无损更新**：在总览窗设置底部点击 **「检查更新」** 或运行 `py -3 jarvis_ctl.py update --apply`，仅升级引擎代码，`instance/` 记忆、`.env` 密钥与模型配置原封保留。

### 从 v0.10.x 升级

关闭旧版 HUD 和总览，用旧安装的虚拟环境运行新版解压目录中的控制器，再双击旧安装目录中的 `启动 Jarvis.vbs`。升级会校验新版 ZIP 的签名，并保留原有实例数据和快捷方式。

```powershell
& "<旧目录>/.venv/Scripts/python.exe" "<新版解压目录>/jarvis_ctl.py" update --apply --installation-dir "<旧目录>" --archive "<新版 ZIP>"
```

### 许可证
版权所有 © 2026 mashionys。项目采用 [Apache-2.0](LICENSE) 许可证。

---

## English

**Jarvis OS** is a local-first personal AI butler operating system built for calm, high-signal daily collaboration.

**New PC**　Download the Windows x64 installer from [Releases](https://github.com/mashionys666/jarvis-beta/releases/latest). Connect your own model account. Personal data and credentials require a separate transfer.

**Upgrading 1.0.1**　Back up your installation first. Use Check for updates for a stock installation. If you edited source files, exit Jarvis, extract the new source archive separately, run `launchers/upgrade.vbs` and select the old folder. Stop on conflicts. Keep the archive for rollback. Do not install the EXE over a source checkout.

### ⚠️ Prerequisites (Bring Your Own AI)
1. **System requirements** are Windows 10 / 11 with Python installed on demand. Git is needed to clone the repository.
2. **Bring your own AI** and open **Accounts & API Channels** in the Overview window. OpenAI / Google subscriptions require network access to their official services (missing official CLIs can be installed with one click here); otherwise paste a direct API key such as DeepSeek.
   - **Subscription account (recommended)**. Choose ChatGPT Plus/Pro or Google AI. Jarvis detects Codex CLI or Antigravity, installs it or opens the official download if needed, then starts sign-in automatically.
   - **API key**. Use DeepSeek, OpenAI, Gemini, or an OpenAI/Anthropic-compatible endpoint.

### 🚀 Quickest Setup (Pick One)

**Option 1: Paste this minimal prompt into any coding agent you already use (Codex / Cursor / Claude Code / Antigravity)**
```text
Clone https://github.com/mashionys666/jarvis-beta.git to a local folder and run "启动 Jarvis.vbs" (or py -3 jarvis_ctl.py install) to open the Jarvis Overview window. Stop immediately once the window opens — do not edit config files or walk me through onboarding in chat; let Jarvis's own built-in onboarding guide me directly.
```

**Option 2: Manual One-Click Launch**
1. Clone or unzip the repo and double-click **`启动 Jarvis.vbs`** (sets up `.venv`, creates Desktop shortcuts, and opens the Jarvis Overview window).
2. Follow Jarvis's built-in spotlight guide and orbiting icebreaker bubbles to connect your AI account and start chatting.

### Key Capabilities & Updates

- **Desktop dictation**. Click the mic or hold F9 to dictate in English, Chinese, or both. Esc cancels. After a one-time download of about 230 MB, recognition runs locally and inserts text at the cursor for you to review and send. Remove the voice components with `py -3 jarvis_ctl.py voice uninstall`.
- **Identity & Peers**. Set your butler's name, pair by code, and connect a shared WeCom relay. See the [peer federation guide](docs/PEER_FEDERATION_GUIDE.md) and [self-hosted vaults](docs/SELF_HOSTED_VAULTS.md).
- **Four-tier lazy memory**: minimal cold-start context with local on-demand recall.
- **Multi-brain routing**: dispatches chat vs. deep tasks across your connected models with quota-aware fallback.
- **Desktop 3D HUD & Minimalist Overview**: native file drag-and-drop, clipboard paste, double-click/taskbar collapse, and optional [Jarvis-Worker](worker/) pipelines (copy [worker/pipelines/custom_template.py](worker/pipelines/custom_template.py) to add custom workflows).
- **Non-destructive updates**: click **Update** in Settings or run `py -3 jarvis_ctl.py update --apply` — upgrades engine code while keeping `instance/`, `.env`, and model settings intact.

### Upgrading from v0.10.x

Close the old HUD and Overview. Run the extracted release controller with your old virtual environment, then double-click `启动 Jarvis.vbs` in the original installation. The updater verifies the ZIP signature and preserves your data and shortcuts.

```powershell
& "<old folder>/.venv/Scripts/python.exe" "<extracted release>/jarvis_ctl.py" update --apply --installation-dir "<old folder>" --archive "<new ZIP>"
```

### License
Copyright 2026 mashionys. Licensed under [Apache-2.0](LICENSE).
