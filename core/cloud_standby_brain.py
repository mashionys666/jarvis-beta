"""On-demand cloud standby inference and signed model preference management."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import replace
from core.api_catalog import FLASH, chat_options, resolve_model
from dataclasses import dataclass, field
from threading import Lock

_STATE_FILE = "memory/.cloud_standby_brain.json"
_RELAY_PATH = "/api/diplomat/primary/cloud-brain"
_CIRCUIT_OPEN_UNTIL: dict[str, float] = {}
_CIRCUIT_LOCK = Lock()
_CIRCUIT_GENERATION = 0
_GLM_MODEL = "glm-5.3"
_DEEPSEEK_MODEL = "deepseek-chat"


@dataclass(frozen=True)
class _Channel:
    api_key: str = field(repr=False)
    base_url: str = field(repr=False)
    model: str
    protocol: str = "openai"


@dataclass(frozen=True)
class CloudBrainReply:
    text: str
    display_name: str
    footer_tag: str
    model_id: str
    channel: str


def _state_path(data_dir):
    from core.identity import get_identity_data_dir

    return get_identity_data_dir(data_dir) / _STATE_FILE


def _read_state(path) -> dict:
    from core.identity import read_private_json

    try:
        state = read_private_json(path, {})
    except (ValueError, RecursionError):
        return {}
    return state if isinstance(state, dict) else {}


def _configuration(state, env):
    env = os.environ if env is None else env

    def model(channel, default):
        saved = state.get(f"{channel}_model")
        if isinstance(saved, str) and saved.strip():
            return saved.strip()
        setting = "CLOUD_GLM_MODEL" if channel == "glm" else "DOMESTIC_MODEL"
        return env.get(setting, default).strip() or default

    channels = {
        "glm": _Channel(
            env.get("CLOUD_GLM_API_KEY", "").strip(),
            env.get("CLOUD_GLM_BASE_URL", "https://zhende.ai/v1").strip().rstrip("/"),
            model("glm", _GLM_MODEL),
            env.get("CLOUD_GLM_PROTOCOL", "auto").strip().lower(),
        ),
        "deepseek": _Channel(
            (env.get("DOMESTIC_API_KEY") or env.get("DEEPSEEK_API_KEY") or "").strip(),
            (env.get("DOMESTIC_BASE_URL") or env.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com/v1").strip().rstrip("/"),
            model("deepseek", _DEEPSEEK_MODEL),
        ),
    }
    for name, channel in channels.items():
        configured = state.get(name + "_model") or env.get("CLOUD_GLM_MODEL" if name == "glm" else "DOMESTIC_MODEL")
        model_id = resolve_model(channel.base_url, channel.model, channel.api_key,
                                 policy="" if configured else "auto")
        channels[name] = replace(channel, model=model_id)
    preferred = state.get("preferred")
    if preferred not in ("glm", "deepseek"):
        preferred = "glm" if channels["glm"].api_key else "deepseek"
    order = ("glm", "deepseek") if preferred == "glm" else ("deepseek", "glm")
    return preferred, channels, [name for name in order if channels[name].api_key]


def discovery_specs():
    _, channels, order = _configuration({}, os.environ)
    for name in order:
        channel = channels[name]
        yield {"api_key": channel.api_key, "base_url": channel.base_url, "protocol": "openai", "use_proxy": "direct"}


def _active_order(order, now):
    if len(order) > 1 and _CIRCUIT_OPEN_UNTIL.get(order[0], 0.0) > now:
        return order[1:]
    return order


def reset_cloud_brain_circuit_for_test():
    with _CIRCUIT_LOCK:
        _clear_circuit()


def _clear_circuit():
    global _CIRCUIT_GENERATION
    _CIRCUIT_OPEN_UNTIL.clear()
    _CIRCUIT_GENERATION += 1


def get_cloud_brain_status(*, data_dir=None, env=None) -> dict:
    state = _read_state(_state_path(data_dir))
    preferred, channels, order = _configuration(state, env)
    enabled = state.get("standby_enabled", True) is True and bool(order)
    with _CIRCUIT_LOCK:
        now = time.monotonic()
        active = _active_order(order, now)
        cooldown = max(0, round(_CIRCUIT_OPEN_UNTIL.get("glm", 0.0) - now))
    return {
        "preferred": preferred,
        "standby_enabled": enabled,
        "active_channel": active[0] if enabled and active else None,
        "glm_configured": bool(channels["glm"].api_key),
        "deepseek_configured": bool(channels["deepseek"].api_key),
        "glm_model": channels["glm"].model,
        "deepseek_model": channels["deepseek"].model,
        "glm_circuit_cooldown_sec": cooldown,
        "fallback_order": order,
    }


def set_standby_enabled(enabled: bool, *, data_dir=None, env=None) -> dict:
    from core.identity import private_json_lock, write_private_json

    path = _state_path(data_dir)
    with private_json_lock(path):
        state = _read_state(path)
        if type(enabled) is not bool or (enabled and not _configuration(state, env)[2]):
            raise ValueError("请先在主管服务器配置云端模型 API。")
        write_private_json(path, {**state, "standby_enabled": enabled})
    return get_cloud_brain_status(data_dir=data_dir, env=env)


def set_cloud_brain_preference(target: str, *, data_dir=None, env=None) -> dict:
    from core.identity import private_json_lock, write_private_json

    target = target.strip().lower()
    if target in ("glm", "zhipu", "智谱", _GLM_MODEL):
        channel, model = "glm", _GLM_MODEL
    elif target in ("glm-5.3-flash", "glm-flash"):
        channel, model = "glm", "glm-5.3-flash"
    elif target in ("deepseek", "ds", _DEEPSEEK_MODEL, FLASH, "深度求索"):
        channel, model = "deepseek", FLASH if target == FLASH else _DEEPSEEK_MODEL
    else:
        raise ValueError("请选择云端模型 GLM、GLM-5.3-Flash 或 DeepSeek。")

    path = _state_path(data_dir)
    with private_json_lock(path):
        previous = _read_state(path)
        _, channels, _ = _configuration(previous, env)
        if not channels[channel].api_key:
            if channel == "glm":
                raise ValueError("云端尚未配置 GLM 密钥（CLOUD_GLM_API_KEY）。")
            raise ValueError("云端尚未配置 DeepSeek 密钥（DOMESTIC_API_KEY）。")
        state = {
            **previous,
            "preferred": channel,
            "glm_model": channels["glm"].model,
            "deepseek_model": channels["deepseek"].model,
            "updated_at": time.time(),
        }
        state[f"{channel}_model"] = model
        with _CIRCUIT_LOCK:
            write_private_json(path, state)
            _clear_circuit()
        status = get_cloud_brain_status(data_dir=data_dir, env=env)
        return {**status, "message": f"云端顶班已切换至 {_model_label(channel, status[channel + '_model'])}。"}


def _model_label(channel, model):
    return f"{'GLM' if channel == 'glm' else 'DeepSeek'} ({model})"


def _footer_tag(channel, model):
    return model if channel == "glm" else "DeepSeek"


def _request_channel(name, cfg, messages, opener):
    from urllib.error import HTTPError
    from urllib.request import Request

    def post(url, headers, payload, parse):
        request = Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST",
        )
        with opener.open(request, timeout=32) as response:
            return parse(response)

    if name == "deepseek":
        return post(
            f"{cfg.base_url}/chat/completions",
            {"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
            {"model": cfg.model, "messages": messages, "temperature": 0.4, **chat_options(cfg.base_url, cfg.model)},
            lambda response: json.loads(response.read().decode("utf-8"))["choices"][0]["message"]["content"] or "",
        ).strip()

    from app.http_providers import _parse_responses_sse_or_json, build_protocol_request, parse_protocol_response

    if not cfg.base_url or cfg.protocol not in ("auto", "openai_responses", "openai"):
        raise ValueError("Invalid GLM provider configuration")
    history = [
        (msg["content"], "") if msg["role"] == "user" else ("", msg["content"])
        for msg in messages[:-1] if msg["role"] in ("user", "assistant")
    ]
    system = "\n\n".join(msg["content"] for msg in messages[:-1] if msg["role"] == "system")
    protocols = ("openai",) if cfg.protocol == "openai" else ("openai_responses", "openai")
    for protocol in protocols:
        url, headers, payload = build_protocol_request(
            protocol, cfg.base_url, cfg.api_key, cfg.model, system_prompt=system,
            history=history, user_text=messages[-1]["content"], temperature=0.4,
        )
        try:
            if protocol == "openai_responses":
                data = post(
                    url, headers, payload,
                    lambda response: _parse_responses_sse_or_json(
                        response, content_type=getattr(response, "headers", {}).get("Content-Type", ""),
                    ),
                )
            else:
                data = post(url, headers, payload, lambda response: json.loads(response.read().decode("utf-8")))
            return parse_protocol_response(protocol, data).strip()
        except HTTPError as exc:
            if protocol != "openai_responses" or exc.code not in (400, 404, 405):
                raise
            exc.close()


def infer_cloud_brain(
    messages: list[dict[str, str]], *, data_dir=None, env=None, opener=None, identify_engine=False,
) -> CloudBrainReply | None:
    """Try standby providers with a conversation ending in the current user message."""
    with _CIRCUIT_LOCK:
        generation = _CIRCUIT_GENERATION
        state = _read_state(_state_path(data_dir))
        if state.get("standby_enabled", True) is not True:
            return None
        _, channels, order = _configuration(state, env)
        candidates = _active_order(order, time.monotonic())
    if not candidates:
        return None

    from urllib.error import HTTPError

    if opener is None:
        from urllib.request import ProxyHandler, build_opener

        opener = build_opener(ProxyHandler({}))

    for name in candidates:
        cfg = channels[name]
        tag = _footer_tag(name, cfg.model)
        display = "DeepSeek" if name == "deepseek" and cfg.model in (_DEEPSEEK_MODEL, FLASH) else _model_label(name, cfg.model)
        outbound = messages
        if identify_engine:
            tail = (
                "\n[本轮真实执行引擎（代码注入，严禁虚报为 Hydrogen/Claude/GPT/Gemini）："
                f"model={cfg.model} | tag={tag} | 通道=云端顶班]"
            )
            outbound = [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + tail}]
        try:
            reply = _request_channel(name, cfg, outbound, opener)
            if reply:
                return CloudBrainReply(reply, display, tag, cfg.model, name)
        except HTTPError as exc:
            exc.close()
        except Exception:
            # Fail over without exposing credentials or upstream response bodies.
            pass
        with _CIRCUIT_LOCK:
            if name == order[0] and generation == _CIRCUIT_GENERATION:
                _CIRCUIT_OPEN_UNTIL[name] = time.monotonic() + 60.0
    return None


_SCOPE = r"(?:云端(?:关机|离线)?(?:顶班)?|关机顶班|离线顶班)"
_SUBJECT = rf"{_SCOPE}\s*(?:的\s*)?(?:(?:主)?(?:模型|大脑))?"
_SWITCH = r"(?:切换(?:到|回|成|为)?|[切换](?:到|回|成|为)|改(?:用|成|为)|设(?:置)?为)"
_TARGET = r"(?:glm(?:-5\.3)?(?:-flash)?|zhipu|智谱|deepseek(?:-chat|-flash)?|ds|深度求索)"
_SWITCH_COMMAND = re.compile(
    rf"(?:(?:请|麻烦|帮我|给我|把|将)\s*)*(?:{_SUBJECT}\s*{_SWITCH}|{_SWITCH}\s*{_SUBJECT}\s*(?:到|为)?)"
    rf"\s*(?P<target>{_TARGET})(?:\s*(?:吧|好吗|可以吗))?", re.IGNORECASE,
)
_STATUS_COMMAND = re.compile(
    rf"(?:(?:请|帮我|麻烦|我想|想)\s*)*(?:"
    rf"(?:查(?:看|一下)?|看(?:看|一下)?|查询|显示|检查)\s*{_SUBJECT}\s*(?:状态|配置)?|"
    rf"{_SUBJECT}\s*(?:现在|目前|当前)?\s*(?:用的是|用的|用|是)?\s*(?:什么|哪个|哪款)(?:模型|大脑)|"
    rf"{_SUBJECT}\s*(?:当前状态|状态|配置))",
)


def parse_cloud_brain_command(text: str) -> tuple[str, str] | None:
    text = text.strip().rstrip("。！!？?").rstrip()
    if not re.search(_SCOPE, text):
        return None
    match = _SWITCH_COMMAND.fullmatch(text)
    if match:
        target = match["target"].lower()
        if target.startswith("glm") or target in ("zhipu", "智谱"):
            return "switch", "glm-5.3-flash" if "flash" in target else "glm"
        return "switch", FLASH if target == FLASH else "deepseek"
    if _STATUS_COMMAND.fullmatch(text):
        return "status", ""
    return None


def format_cloud_brain_status(status: dict, *, sentinel_online: bool | None = None) -> str:
    sentinel = ""
    if sentinel_online is not None:
        sentinel = (
            " | 本机 Wake Sentinel 在线（可启动本机代理客户端与 HUD）"
            if sentinel_online else " | 本机 Wake Sentinel 离线"
        )
    if status.get("standby_enabled") is False:
        return ("桌面管家未连接，云端顶班节点已关闭代答。" if status["fallback_order"]
                else "桌面管家未连接，云端顶班节点尚未配置 DeepSeek 或 GLM 的 API。") + sentinel
    active = status["active_channel"] or status["preferred"]
    model = status[f"{active}_model"]
    order = status["fallback_order"]
    chain = " → ".join(_model_label(name, status[f"{name}_model"]) for name in order) or "未配置密钥"
    return (
        "当前运行端：云端顶班节点（电脑未启动或 HUD 未在线）\n"
        f"实际大脑：{_model_label(active, model)}{sentinel}\n"
        f"顶班顺序：{chain}\n"
        f"——{_footer_tag(active, model)}"
    )


def standby_switch_hint(*, high_mode, owner_title, agent_name, staged_count=0) -> str:
    status = get_cloud_brain_status()
    if status.get("standby_enabled") is False:
        return format_cloud_brain_status(status) + ("云端无 Claude / GPT / Gemini 账号通道。" if high_mode else "")
    channel = status["active_channel"] or status["preferred"]
    model = status[f"{channel}_model"]
    label = "DeepSeek" if channel == "deepseek" and model in (_DEEPSEEK_MODEL, FLASH) else _model_label(channel, model)
    tail = f"\n（当前已暂存的 {staged_count} 个附件仍为您保留。）" if staged_count > 0 else ""
    if high_mode:
        available = "、".join(_model_label(name, status[f"{name}_model"]) for name in status["fallback_order"])
        available = f"轻量 {available}" if status["glm_configured"] else "轻量 DeepSeek"
        return (
            f"{owner_title}，您的电脑当前未启动，云端顶班节点仅挂载了{available}（无 Claude / GPT / Gemini 账号通道）。"
            f"需要调用高阶模型时请先唤醒电脑端 {agent_name}；若直接用云端 {label} 应急，直接发任务即可。{tail}"
        )
    return f"{owner_title}，您的电脑当前未启动，云端节点当前正由轻量 {label} 顶班待命，您直接发任务即可。{tail}"


_ESCALATION = re.compile(r"\[ESCALATE\s*:\s*[a-z_]+\]", re.IGNORECASE)


def answer_cloud_standby(
    messages: list[dict[str, str]], *, opener, owner_title: str, requested_label: str = "",
) -> tuple[str, CloudBrainReply | None]:
    from app.config import format_wechat_body

    result = infer_cloud_brain(messages, opener=opener, identify_engine=True)
    if result is None:
        status = get_cloud_brain_status()
        if not status["fallback_order"]:
            return f"{owner_title}，桌面管家当前离线，云端未配置备用推理密钥。", None
        if not status.get("standby_enabled", True):
            return "桌面管家当前离线，云端代答已关闭。待本机上线后请再发一次。", None
        return f"{owner_title}，云端顶班模型暂时无法应答，请稍后重试。", None
    reply = _ESCALATION.sub("", result.text).strip()
    if not reply:
        retry = infer_cloud_brain(
            [*messages, {"role": "assistant", "content": result.text},
             {"role": "user", "content": "严禁输出 [ESCALATE:...] 内部标记，请立刻用自然中文直接回答上述问题。"}],
            opener=opener, identify_engine=True,
        )
        if retry is not None:
            result = retry
            reply = _ESCALATION.sub("", result.text).strip()
        if not reply:
            reply = f"收到，{owner_title}，请发具体文件或补充要求，我直接为您处理。"
    if requested_label:
        reply = f"（注：电脑未启动，云端无法调用 {requested_label}，以下由云端 {result.display_name} 先行应急处理：）\n{reply}"
    return f"{format_wechat_body(reply, max_lines=4)}\n——{result.footer_tag}", result


def manage_cloud_brain_remote(action: str, *, data_dir=None, target: str = "") -> dict:
    from app.peer_bridge import PeerRelayClient

    payload = {"action": action}
    if action == "switch":
        payload["target"] = target
    return PeerRelayClient(data_dir=data_dir).post(_RELAY_PATH, payload)


def main() -> int:
    import argparse

    from core.identity import get_identity_data_dir
    from core.peer_settings import get_relay_settings
    from core.settings import load_dotenv

    parser = argparse.ArgumentParser(description="查询或切换云端关机顶班模型。")
    commands = parser.add_subparsers(dest="action", required=True)
    status = commands.add_parser("status")
    switch = commands.add_parser("switch")
    switch.add_argument("--target", required=True)
    for command in (parser, status, switch):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        command.add_argument("--local-only", action="store_true", default=argparse.SUPPRESS)
    args = parser.parse_args()
    load_dotenv()
    data_dir = get_identity_data_dir()
    try:
        if not getattr(args, "local_only", False) and get_relay_settings(data_dir)[0]:
            result = manage_cloud_brain_remote(args.action, data_dir=data_dir, target=getattr(args, "target", ""))
        elif args.action == "status":
            result = get_cloud_brain_status(data_dir=data_dir)
        else:
            result = set_cloud_brain_preference(args.target, data_dir=data_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result.get("message") or format_cloud_brain_status(result))
    return 0


if __name__ == "__main__":
    import sys
    from pathlib import Path

    if __package__ in (None, ""):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
