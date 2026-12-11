#!/usr/bin/env python3
"""One-command clean public repository exporter.

CLI: py -3 scripts/export_public_repo.py --target <dir> [--force] [--init-git] [--strict-scan] [--json]
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import proc as jarvis_proc  # noqa: E402
from core.paths import JARVIS_CTL, LAUNCHER, LAUNCHERS_DIR, REQUIREMENTS, ROOT_DIR  # noqa: E402
from scripts.privacy_scan import is_link, public_files, run_privacy_scan  # noqa: E402

INCLUDE_DIRS = ("core", "app", "scripts", "worker", "locales", "templates", "docs", ".agents", ".github", LAUNCHERS_DIR)
INCLUDE_FILES = (".gitignore", ".gitattributes", "AGENTS.md", REQUIREMENTS, JARVIS_CTL, LAUNCHER)
EXCLUSION_MANIFEST = ".public-export-excludes"
BUSINESS_EXCLUSIONS = frozenset(
    line.strip() for line in (ROOT_DIR / EXCLUSION_MANIFEST).read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.lstrip().startswith("#")
)

EXCLUDE_DIR_NAMES = frozenset({".git", ".tls", "instance", "memory", "logs", "workspace", "build",
                               "dist", ".venv", "venv", "__pycache__", ".attachments", ".outbox", "orders", "toolchain",
                               "cloud_peer", "peer_relay", "tenants", "inbox", "bg", "task_journal", "tool_results"})
EXCLUDE_REL_FILES = frozenset({
    "dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "dashboard/COCKPIT.html", "dashboard/todos.md",
    "dashboard/jarvis_cockpit.html", "app/.brain_config.json", "app/.model_catalog.json",
    "app/.eq_state.json", "app/.cockpit_auth.json", "AGENTS.local.md",
})
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".pyd", ".db", ".sqlite3", ".bin", ".tmp", ".log", ".lock")
PRIVATE_PEER_FILES = frozenset({".agent_identity.json", ".peer_settings.json", ".peer_relay_keys.json", ".peer_owner_tasks.json", "peers.json",
                                "cloud_tenants.json", "diplomat_inbox.json", "offline_turns.json",
                                "special_dates.json", ".special_dates_state.json", ".state_sync_local.json",
                                ".state_sync_server.json", ".cloud_standby_brain.json"})


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    if any(p.casefold() in EXCLUDE_DIR_NAMES for p in parts):
        return True
    if rel in BUSINESS_EXCLUSIONS:
        return True
    if rel in EXCLUDE_REL_FILES or parts[-1].casefold() in {"custom_theme.json", ".custom_theme_reset.json"}:
        return True
    name = parts[-1]
    if (name.casefold() in PRIVATE_PEER_FILES or name.casefold().startswith(("cloud_peer.sqlite3", "relay_box_key.json"))
            or name.casefold() == "tool_audit.jsonl"
            or name in {"AGENTS.local.md", ".privacy_rules.local.json", ".jarvis_lang", ".skills_state.json", ".mail_state.json", ".feishu_token_cache.json"}):
        return True
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    return name.lower().endswith(EXCLUDE_SUFFIXES)


def _clean_target(target: Path) -> None:
    """Remove everything under target except .git so overwrite exports leave no stale residue."""
    for child in list(target.iterdir()):
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=False)
        else:
            child.unlink()


def _copy_tree(src_root: Path, rel_dir: str, dst_root: Path, copied: list[str]) -> None:
    base = src_root / rel_dir
    if not base.exists() or is_link(base) or not base.is_dir():
        return
    for rel, p in public_files(src_root, base, _skip):
        dst = dst_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst)
        copied.append(rel)


def render_readme() -> str:
    return """# Jarvis OS

> **简体中文** | [English](#english)

## 简体中文

**Jarvis OS** 是运行在你自己电脑上的个人 AI 管家系统——克制、平视、具备持久分层记忆与桌面/多端协同能力。

### ⚠️ 部署前必读（前提说明）
1. **运行环境**。Windows 10 / 11，启动器会按需安装 Python。通过 Git 克隆时需要 Git。
2. **自备 AI 模型（BYO-AI）**。在总览窗的「账号与 API 渠道」使用自己的订阅或 API Key。连接 OpenAI / Google 官方订阅需本机具备可正常访问对应官方服务的网络环境（未安装对应官方 CLI 时可一键自动引导安装并登录）；国内直连网络环境可直接填入 DeepSeek 等合规 API Key。
   - **订阅账号（推荐）**。选择 ChatGPT Plus/Pro 或 Google AI，Jarvis 会检测 Codex CLI 或 Antigravity，按需安装或引导下载，然后自动打开账号登录。
   - **API Key**。支持 DeepSeek、OpenAI、Gemini 及兼容 OpenAI/Anthropic 协议的接口。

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
- **管家互联与企业微信**。配置专属名字、六位配对和双人微信接入。见 [管家互联指南](docs/PEER_FEDERATION_GUIDE.md)。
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
- **Identity & Peers**. Set your butler's name, pair by code, and connect a shared WeCom relay. See the [peer federation guide](docs/PEER_FEDERATION_GUIDE.md).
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
"""


def export_public_repo(target_dir: Path, *, source_dir: Path = ROOT_DIR, overwrite: bool = False,
                       init_git: bool = False, strict_scan: bool = False, sign: bool = False,
                       release_version: str | None = None) -> dict[str, Any]:
    if sign:
        from core.release_integrity import normalize_release_version
        try:
            release_version = normalize_release_version(release_version)
        except ValueError as exc:
            return {"ok": False, "error": f"--sign requires --version: {exc}"}
    target = Path(target_dir).expanduser().resolve()
    source = Path(source_dir).resolve()
    if target == source or target in source.parents:
        return {"ok": False, "error": "target must not contain the source"}
    if source in target.parents and not any(folder in target.parents for folder in (source / "build", source / "dist")):
        return {"ok": False, "error": "nested exports require a subdirectory under build or dist"}
    if target.exists() and any(target.iterdir()) and not overwrite:
        return {"ok": False, "error": f"target not empty (use --force): {target}"}
    if overwrite and target.is_dir():
        _clean_target(target)
    target.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []
    for d in INCLUDE_DIRS:
        _copy_tree(source, d, target, copied)
    for f in INCLUDE_FILES:
        src = source / f
        if not _skip(f) and src.exists() and not is_link(src) and src.is_file():
            dst = target / f
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(f)
    (target / "README.md").write_text(render_readme(), encoding="utf-8", newline="\n")
    copied.append("README.md")
    shutil.copyfile(ROOT_DIR / "LICENSE", target / "LICENSE")
    copied.append("LICENSE")
    (target / EXCLUSION_MANIFEST).write_text(
        "# Repository-relative files and directories to omit from the public export, one per line.\n",
        encoding="utf-8", newline="\n",
    )
    copied.append(EXCLUSION_MANIFEST)

    git_ok = None
    if init_git:
        try:
            r = jarvis_proc.run(["git", "init", "-b", "main"], cwd=str(target),
                               capture_output=True, text=True, encoding="utf-8", timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            git_ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            git_ok = False

    if sign:
        from core.release_integrity import RELEASE_FILES, sign_release_manifest
        sign_release_manifest(target, version=release_version)
        copied.extend(RELEASE_FILES)

    scan = run_privacy_scan(target, strict=strict_scan)
    return {"ok": bool(scan["ok"]), "target": str(target), "files_copied": len(copied),
            "git_init": git_ok, "privacy_scan": scan}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export clean public Jarvis OS repo")
    ap.add_argument("--target", required=True)
    ap.add_argument("--sign", action="store_true")
    ap.add_argument("--version", dest="release_version", default=None,
                    help="release version written to .release/RELEASE_MANIFEST.json (required with --sign), e.g. v0.5.2-beta")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--init-git", action="store_true")
    ap.add_argument("--strict-scan", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = export_public_repo(Path(a.target), overwrite=a.force, init_git=a.init_git, strict_scan=a.strict_scan, sign=a.sign,
                             release_version=a.release_version)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        if "error" in rep:
            print("ERROR:", rep["error"])
        else:
            sc = rep["privacy_scan"]
            print(f"exported {rep['files_copied']} files to {rep['target']}; "
                  f"scan blocking={len(sc['blocking_findings'])} deferred={len(sc['deferred_warnings'])}")
            for f in sc["blocking_findings"][:50]:
                print(f"  [BLOCK] {f['file']}:{f['line']} {f['rule']}")
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
