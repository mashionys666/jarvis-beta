#!/usr/bin/env python3
"""Jarvis 会话状态受控切换接口（供内层大脑在理解复杂口语意图后合规触发模型/话题切换）."""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.paths import get_data_dir, get_memory_dir  # noqa: E402

DEFAULT_PENDING_CTL_PATH = ROOT_DIR / "memory" / ".session_ctl_pending.json"
_INIT_PENDING_CTL_PATH = DEFAULT_PENDING_CTL_PATH

ALLOWED_MODES: frozenset[str] = frozenset(
    {
        "auto",
        "sonnet",
        "claude",
        "gpt",
        "gemini",
        "domestic",
        "orchestra",
    }
)
ALLOWED_EFFORTS: frozenset[str] = frozenset({"low", "medium", "high", "xhigh"})

# 支持模型在回复末尾附加受控标签，例如：
# [SESSION_CTL:auto] / [SESSION_CTL:mode=sonnet,effort=high] / [SESSION_CTL:reset_topic]
SESSION_CTL_TAG_RE = re.compile(
    r"\[SESSION_CTL\s*:\s*([^\[\]\n]{2,80})\]",
    re.IGNORECASE,
)

_LOCK = threading.Lock()
_TEST_TMP_DIR: Path | None = None


def _is_test_runtime() -> bool:
    return (
        "unittest" in sys.modules
        or "pytest" in sys.modules
        or os.environ.get("JARVIS_TEST_MODE", "").strip() == "1"
    )


def _resolve_pending_path(state_path: Path | str | None = None) -> Path:
    global _TEST_TMP_DIR
    if state_path is not None:
        return Path(state_path).resolve()
    env_override = os.environ.get("JARVIS_SESSION_CTL_FILE", "").strip()
    if env_override:
        return Path(env_override).resolve()
    if _is_test_runtime():
        with _LOCK:
            if _TEST_TMP_DIR is None:
                _TEST_TMP_DIR = Path(tempfile.mkdtemp(prefix="jarvis_test_sctl_"))
                atexit.register(shutil.rmtree, _TEST_TMP_DIR, True)
            return (_TEST_TMP_DIR / "session_ctl_pending.json").resolve()
    if DEFAULT_PENDING_CTL_PATH != _INIT_PENDING_CTL_PATH:
        return DEFAULT_PENDING_CTL_PATH.resolve()
    return get_memory_dir(get_data_dir(auto_bootstrap=False)) / ".session_ctl_pending.json"


def normalize_ctl_spec(raw_spec: str) -> dict[str, str | None] | None:
    """解析并白名单校验会话控制指令，返回 `{"action": "set_mode"|"reset_topic", "mode": ..., "effort": ...}`。"""
    spec = (raw_spec or "").strip()
    if not spec:
        return None

    low = spec.lower().strip()
    if low in ("reset_topic", "reset", "new_topic", "new"):
        return {"action": "reset_topic", "mode": None, "effort": None}

    mode_val: str | None = None
    effort_val: str | None = None

    if "=" in spec:
        for part in re.split(r"[,;|\s]+", spec):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            key = k.strip().lower()
            val = v.strip().lower()
            if key == "action" and val in ("reset_topic", "reset", "new_topic"):
                return {"action": "reset_topic", "mode": None, "effort": None}
            if key == "mode":
                mode_val = val
            elif key == "effort":
                effort_val = val
    else:
        parts = [p.strip().lower() for p in re.split(r"[:,\s]+", low) if p.strip()]
        if parts:
            if parts[0] in ("reset_topic", "reset", "new_topic"):
                return {"action": "reset_topic", "mode": None, "effort": None}
            mode_val = parts[0]
            if len(parts) >= 2:
                effort_val = parts[1]

    alias_map = {
        "default": "auto",
        "daily": "auto",
        "opus": "claude",
        "codex": "gpt",
        "openai": "gpt",
        "agy": "gemini",
        "deepseek": "domestic",
        "ds": "domestic",
    }
    if mode_val in alias_map:
        mode_val = alias_map[mode_val]

    if mode_val is None:
        return None
    if mode_val not in ALLOWED_MODES and not mode_val.startswith("custom:"):
        return None
    if effort_val is not None and effort_val not in ALLOWED_EFFORTS:
        effort_val = None
    if mode_val == "auto":
        effort_val = None

    return {"action": "set_mode", "mode": mode_val, "effort": effort_val}


def extract_and_strip_session_ctl(text: str) -> tuple[str, dict[str, str | None] | None]:
    """从大模型回复中提取最后一个合法的 `[SESSION_CTL:...]` 控制块并彻底剥离标签。"""
    if not text or "SESSION_CTL" not in text.upper():
        return text, None

    parsed_action: dict[str, str | None] | None = None
    for match in SESSION_CTL_TAG_RE.finditer(text):
        cand = normalize_ctl_spec(match.group(1))
        if cand is not None:
            parsed_action = cand

    cleaned = SESSION_CTL_TAG_RE.sub("", text).strip()
    return cleaned, parsed_action


def write_pending_session_ctl(
    action: str,
    *,
    mode: str | None = None,
    effort: str | None = None,
    channel: str = "desktop",
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """由 CLI 原子工具写入受控会话状态变更请求，供外层调度器本轮收尾时消费。"""
    if action == "reset_topic":
        spec = {"action": "reset_topic", "mode": None, "effort": None}
    else:
        raw = f"mode={mode or ''}" + (f",effort={effort}" if effort else "")
        spec = normalize_ctl_spec(raw)
        if spec is None:
            raise ValueError(f"不支持的会话模式参数：{mode!r}")

    target = _resolve_pending_path(state_path)
    payload = {
        **spec,
        "channel": (channel or "desktop").strip().lower(),
        "ts": round(time.time(), 3),
    }
    with _LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    return {"ok": True, **payload}


def consume_pending_session_ctl(
    *,
    channel: str | None = None,
    max_age_sec: float = 120.0,
    state_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """读取并原子清除待消费的 CLI 会话控制请求。"""
    target = _resolve_pending_path(state_path)
    if not target.is_file():
        return None
    with _LOCK:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            target.unlink(missing_ok=True)
            return None

        if not isinstance(data, dict):
            target.unlink(missing_ok=True)
            return None

        ts = float(data.get("ts") or 0.0)
        if (time.time() - ts) > max_age_sec:
            target.unlink(missing_ok=True)
            return None

        req_ch = str(data.get("channel") or "").strip().lower()
        if channel and req_ch and req_ch not in ("any", channel.strip().lower()):
            return None

        target.unlink(missing_ok=True)
        return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.session_ctl",
        description="Jarvis 会话模型与话题受控切换工具",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mode = sub.add_parser("set-mode", help="切换后续对话模型或恢复自动调度")
    p_mode.add_argument(
        "mode",
        help="目标模式：auto | sonnet | claude | gpt | gemini | domestic | orchestra | custom:<id>",
    )
    p_mode.add_argument("--effort", default="", help="可选档位：low | medium | high | xhigh")
    p_mode.add_argument("--channel", default="any", help="目标通道：desktop | mobile | any")

    p_rst = sub.add_parser("reset-topic", help="重置当前通道上下文开启新话题")
    p_rst.add_argument("--channel", default="any", help="目标通道：desktop | mobile | any")

    args = parser.parse_args(argv)
    if args.cmd == "reset-topic":
        res = write_pending_session_ctl("reset_topic", channel=args.channel)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    res = write_pending_session_ctl(
        "set_mode",
        mode=args.mode,
        effort=args.effort or None,
        channel=args.channel,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
