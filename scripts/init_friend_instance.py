#!/usr/bin/env python3
"""Jarvis OS — 新实例一键空白初始化器（给朋友克隆部署新私人管家时使用，将个人记忆重置为干净模板）."""

from __future__ import annotations

import argparse
import secrets
import shutil
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.paths import ENV_TEMPLATE, ROOT_DIR  # noqa: E402

from scripts.memory_guard import atomic_write_text, run_memory_guard  # noqa: E402


def init_clean_instance(owner_name: str, force: bool = False) -> None:
    if not force:
        raise SystemExit("安全保护：重置个人记忆前请显式传入 --confirm-reset（切勿在已有主实例上误跑！）")

    today = date.today().isoformat()
    atomic_write_text(
        ROOT_DIR / "dashboard" / "TODAY.md",
        f"# TODAY — Jarvis 总控面板\n\n> 最后同步：{today} | 硬上限：120 行\n\n## 置顶死线（未来 30 天）\n- （暂无）\n\n## 近期待办\n1. [ ] 与管家完成首次日常工作流磨合\n\n## 邮箱盯盘词（到期自动停盯）\n- [ ] [mail:账单,续费,扣款 | ttl:perm] 核心订阅与账单变动\n",
    )
    atomic_write_text(
        ROOT_DIR / "memory" / "profile.md",
        f"# Profile — 核心身份档案（L2a，硬上限 60 行）\n\n- **主人称呼**：{owner_name}（默认亦可用 Sir / Boss）\n- **主力系统**：Windows 11\n- **核心主线**：（首次对话时告知管家自动录入）\n",
    )
    atomic_write_text(
        ROOT_DIR / "memory" / "persona_model.md",
        f"# Persona Model — 渐进式默契与习惯画像（硬上限 35 行）\n\n## 沟通与表达默契\n- [×1 | {today}] 偏好简洁利落、结论先行，日常以自然口语直接沟通。\n",
    )
    atomic_write_text(ROOT_DIR / "memory" / "inbox.md", "# Inbox — 随手闪念与 Dream 待审池\n")

    for vname, title in (
        ("thesis", "学术与专项研究胶囊"),
        ("work", "工作与工程提效胶囊"),
        ("finance", "订阅账单与资产胶囊"),
        ("people", "重要人脉与协作偏好胶囊"),
        ("life", "生活行程与习惯胶囊"),
    ):
        atomic_write_text(
            ROOT_DIR / "memory" / "vault" / f"{vname}.md",
            f"# {vname.title()} Vault — {title}\n\n> 单胶囊硬上限：60 行\n\n- [{today} | ttl:perm] 初始就绪，随日常对话自动沉淀。\n",
        )

    env_dst = ROOT_DIR / ".env"
    env_tpl = ROOT_DIR / ENV_TEMPLATE
    if not env_dst.exists() and env_tpl.exists():
        txt = env_tpl.read_text(encoding="utf-8")
        tok = secrets.token_urlsafe(24)
        w_tok = secrets.token_urlsafe(32)
        txt = txt.replace("JARVIS_MOBILE_TOKEN=", f"JARVIS_MOBILE_TOKEN={tok}")
        txt = txt.replace("WORKER_CONTROL_TOKEN=", f"WORKER_CONTROL_TOKEN={w_tok}")
        env_dst.write_text(txt, encoding="utf-8")

    for cache_p in (
        ROOT_DIR / "memory" / ".memory_fts.db",
        ROOT_DIR / "memory" / ".dream_state.json",
        ROOT_DIR / "scripts" / ".mail_state.json",
        ROOT_DIR / "scripts" / ".feishu_token_cache.json",
    ):
        cache_p.unlink(missing_ok=True)
    bb_dir = ROOT_DIR / "logs" / "blackbox"
    if bb_dir.exists():
        shutil.rmtree(bb_dir, ignore_errors=True)
    bb_dir.mkdir(parents=True, exist_ok=True)

    run_memory_guard(sweep_done_today=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="为新用户快速初始化一套空白干净的 Jarvis 私人管家实例")
    parser.add_argument("--owner", default="Sir", help="新主人称呼")
    parser.add_argument("--confirm-reset", action="store_true", help="确认重置当前目录下的个人记忆数据")
    args = parser.parse_args()
    init_clean_instance(args.owner, force=args.confirm_reset)
    print(f"JARVIS_INSTANCE_INITIALIZED owner={args.owner}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
