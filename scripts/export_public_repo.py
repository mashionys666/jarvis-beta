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

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.privacy_scan import is_link, public_files, run_privacy_scan  # noqa: E402

INCLUDE_DIRS = ("core", "app", "scripts", "worker", "locales", "templates", ".agents", ".github")
INCLUDE_FILES = (".env.example", ".gitignore", "AGENTS.md", "jarvis_ctl.py", "打开全息总览.vbs")
EXCLUSION_MANIFEST = ".public-export-excludes"
BUSINESS_EXCLUSIONS = frozenset(
    line.strip() for line in (ROOT_DIR / EXCLUSION_MANIFEST).read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.lstrip().startswith("#")
)

EXCLUDE_DIR_NAMES = frozenset({".git", ".tls", "instance", "memory", "logs", "workspace", "build",
                               "dist", ".venv", "venv", "__pycache__", ".attachments", ".outbox", "orders"})
EXCLUDE_REL_FILES = frozenset({
    "dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "dashboard/COCKPIT.html",
    "dashboard/jarvis_cockpit.html", "app/.brain_config.json", "app/.model_catalog.json",
    "app/.eq_state.json", "app/.cockpit_auth.json", "AGENTS.local.md",
})
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".pyd", ".db", ".sqlite3", ".bin", ".tmp", ".log")


def _skip(rel: str) -> bool:
    parts = rel.split("/")
    if any(p in EXCLUDE_DIR_NAMES for p in parts):
        return True
    if rel in BUSINESS_EXCLUSIONS:
        return True
    if rel in EXCLUDE_REL_FILES:
        return True
    name = parts[-1]
    if name in {"AGENTS.local.md", ".privacy_rules.local.json", ".jarvis_lang", ".skills_state.json", ".mail_state.json", ".feishu_token_cache.json"}:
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
"""


def export_public_repo(target_dir: Path, *, source_dir: Path = ROOT_DIR, overwrite: bool = False,
                       init_git: bool = False, strict_scan: bool = False) -> dict[str, Any]:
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
            r = subprocess.run(["git", "init", "-b", "main"], cwd=str(target),
                               capture_output=True, text=True, timeout=60)
            git_ok = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            git_ok = False

    scan = run_privacy_scan(target, strict=strict_scan)
    return {"ok": bool(scan["ok"]), "target": str(target), "files_copied": len(copied),
            "git_init": git_ok, "privacy_scan": scan}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export clean public Jarvis OS repo")
    ap.add_argument("--target", required=True)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--init-git", action="store_true")
    ap.add_argument("--strict-scan", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = export_public_repo(Path(a.target), overwrite=a.force, init_git=a.init_git, strict_scan=a.strict_scan)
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
