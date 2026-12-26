#!/usr/bin/env python3
"""Jarvis 会话状态受控切换接口（供内层大脑在理解复杂口语意图后合规触发模型/话题切换）."""

from __future__ import annotations

import argparse
import json
import re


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
    r"\[SESSION_CTL\s*:\s*([^\[\]\n]{2,120})\]",
    re.IGNORECASE,
)


def control_marker(action, args):
    """Return a turn-local proposal. The caller cannot target a different channel."""
    if action == "reset-topic":
        return "[SESSION_CTL:reset_topic]"
    if args.get("pick"):
        value = str(args["pick"]).strip()
        if not re.fullmatch(r"[\w .()/\-]{1,64}", value):
            return ""
        return f"[SESSION_CTL:pick={value}]"
    mode, effort = args["mode"], args.get("effort")
    if args.get("request"):
        quote = args["request"].strip()
        if (mode != "auto" or effort not in ALLOWED_EFFORTS or not quote
                or len(quote) > 96 or re.search(r"[\[\]\r\n]", quote)):
            return ""
        return f"[SESSION_CTL:effort={effort}|{quote}]"
    if (mode not in ALLOWED_MODES and not re.fullmatch(r"custom:[\w.-]{1,50}", mode)
            or effort and effort not in ALLOWED_EFFORTS):
        return ""
    return f"[SESSION_CTL:mode={mode}" + (f",effort={effort}" if effort else "") + "]"


def normalize_ctl_spec(raw_spec: str) -> dict[str, str | None] | None:
    """解析并白名单校验会话控制指令，返回 `{"action": "set_mode"|"reset_topic", "mode": ..., "effort": ...}`。"""
    spec = (raw_spec or "").strip()
    if not spec:
        return None

    low = spec.lower().strip()
    if low.startswith("effort="):
        value, sep, quote = spec[7:].partition("|")
        if value.lower() in ALLOWED_EFFORTS and (not sep or quote.strip()):
            return {"action": "effort", "effort": value.lower(), "request": quote.strip()}
        return None
    if low.startswith("pick="):
        return {"action": "pick", "pick": spec[5:].strip()}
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
    if mode_val == "auto" and effort_val:
        return {"action": "effort", "effort": effort_val}

    return {"action": "set_mode", "mode": mode_val, "effort": effort_val}


def extract_and_strip_session_ctl(text: str) -> tuple[str, dict[str, str | None] | None]:
    """从大模型回复中提取唯一结尾的 `[SESSION_CTL:...]` 控制块并彻底剥离标签。"""
    if not text or "SESSION_CTL" not in text.upper():
        return text, None

    matches = list(SESSION_CTL_TAG_RE.finditer(text))
    if not matches:
        return text, None
    # Only a single, trailing frame may propose an action. Code samples,
    # multiple proposals and unknown operations must not mutate the session.
    if text[matches[-1].end():].strip():
        return SESSION_CTL_TAG_RE.sub("", text).strip(), None
    candidate = normalize_ctl_spec(matches[0][1]) if len(matches) == 1 else None
    return SESSION_CTL_TAG_RE.sub("", text).strip(), candidate or {"action": "invalid"}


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
    p_mode.add_argument("--pick", help="用户点名的具体型号")
    p_rst = sub.add_parser("reset-topic", help="提议重置当前对话")
    for cmd in (p_mode, p_rst):
        # Old clients supplied --channel. There is no cross-turn or cross-channel mailbox.
        cmd.add_argument("--channel", default="any", help=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    marker = control_marker(args.cmd, vars(args))
    if not marker:
        parser.error("无效的会话请求")
    print(json.dumps({"status": "proposed", "applied": False, "proposal": marker}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
