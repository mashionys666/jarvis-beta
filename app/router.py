"""Jarvis 全能总秘五层规范化路由引擎（v2.1）：

1. 日常询问快答默认：Gemini 4 Hydrogen (Low) —— 极速响应，遇难题自主 [ESCALATE] 升档
2. 调研 / 多模态 / 常规学术写作：Gemini 4 Carbon (Medium / High) 与 Gemini 4 Neon (High) 灵活接管（保护 Claude 额度）
3. 业务逻辑编码 / 批量重度耗 Token 苦力：Codex 目录中的日常档或深度档
4. 顶配王牌（严格限用）：Claude Opus 5.5 —— 仅老板显式点名，或极难终审博弈场景才动用
5. 断网 / 关机热备：DeepSeek
"""

from __future__ import annotations

import re
import socket
import ssl
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from app.brain_config import (
    domestic_model_label,
    find_custom_provider,
    get_brain_config,
    get_provider_display_tag,
    inspect_agy_status,
    inspect_codex_auth_status,
    is_direct_provider_id,
    match_custom_provider_in_text,
    resolve_auto_default_slots,
)
from app import model_sync
from app.model_sync import get_model_tiers
from core import agy_quota
from core.addressing import strip_address_prefix
from core.identity import get_owner_title
from core.i18n import get_lang, normalize_lang
from core.settings import get_setting

ROOT_DIR = Path(__file__).resolve().parent.parent
VAULT_DIR = ROOT_DIR / "memory" / "vault"
VAULT_INDEX = VAULT_DIR / "INDEX.md"
_INIT_ROOT_DIR = ROOT_DIR
_INIT_VAULT_INDEX = VAULT_INDEX

_NET_CACHE: dict[str, float | bool | str] = {"ts": 0.0, "ok": True}
_NET_CACHE_TTL = 90.0


def _probe_via_proxy(proxy_url: str, target_host: str, target_port: int = 443, timeout: float = 1.5) -> bool:
    try:
        proxy = urlsplit(proxy_url if "://" in proxy_url else "http://" + proxy_url)
        socks = proxy.scheme.startswith("socks")
        if not proxy.hostname or not (socks or proxy.scheme in {"http", "https"}):
            return False
        port = proxy.port or (1080 if socks else 443 if proxy.scheme == "https" else 80)
        with socket.create_connection((proxy.hostname, port), timeout=timeout) as raw:
            if proxy.scheme == "https":
                with ssl.create_default_context().wrap_socket(raw, server_hostname=proxy.hostname) as tunnel:
                    return _proxy_connect(tunnel, target_host, target_port, socks=False)
            return _proxy_connect(raw, target_host, target_port, socks=socks)
    except (OSError, ValueError, OverflowError):
        return False


def _proxy_connect(connection: socket.socket, host: str, port: int, *, socks: bool) -> bool:
    with connection.makefile("rb") as stream:
        if socks:
            domain = host.encode("idna")
            connection.sendall(b"\x05\x01\x00")
            if stream.read(2) != b"\x05\x00":
                return False
            connection.sendall(b"\x05\x01\x00\x03" + bytes([len(domain)]) + domain + port.to_bytes(2, "big"))
            response = stream.read(4)
            return len(response) == 4 and response[:3] == b"\x05\x00\x00"
        target = f"{host}:{port}"
        connection.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\nProxy-Connection: close\r\n\r\n".encode("ascii"))
        status = stream.readline(1024).split()
        return len(status) >= 2 and status[0] in (b"HTTP/1.0", b"HTTP/1.1") and status[1] == b"200"


def _is_overseas_reachable() -> bool:
    from app.game_guard import (
        detect_local_proxy_url,
        has_recent_google_oauth_reachable,
        record_google_oauth_reachable,
    )

    proxy_url = detect_local_proxy_url() or ""
    now = time.monotonic()
    if _NET_CACHE.get("proxy") == proxy_url and now - float(_NET_CACHE["ts"]) < _NET_CACHE_TTL:
        return bool(_NET_CACHE["ok"])
    if has_recent_google_oauth_reachable(proxy_url, max_age_sec=_NET_CACHE_TTL):
        _NET_CACHE.update(ts=now, ok=True, proxy=proxy_url)
        return True
    hosts = ("generativelanguage.googleapis.com", "api.openai.com")
    ok = bool(proxy_url and any(_probe_via_proxy(proxy_url, host, 443, timeout=1.5) for host in reversed(hosts)))
    if not ok:
        for host in hosts:
            try:
                with socket.create_connection((host, 443), timeout=1.0 if proxy_url else 1.2):
                    ok = True
                    break
            except OSError:
                continue
    _NET_CACHE.update(ts=now, ok=ok, proxy=proxy_url)
    if ok:
        record_google_oauth_reachable(proxy_url, reason="overseas_probe")
    return ok


@dataclass(frozen=True)
class OrchestraBranch:
    """跨家族双脑并发推演单侧视角契约配置。"""

    name: str
    provider: str  # "agy" | "codex"
    family: str  # "gemini" | "openai"
    model: str
    effort: str
    tag: str
    role_lens: str


@dataclass(frozen=True)
class RouteDecision:
    provider: str  # "agy" | "codex" | "domestic" | "orchestra"
    model: str | None
    effort: str  # "low" | "medium" | "high" | "xhigh"
    tag: str
    reason: str
    fallbacks: tuple["RouteDecision", ...] = ()
    branches: tuple[OrchestraBranch, ...] = ()
    quota_slot: str | None = field(default=None, compare=False, repr=False)
    unshifted_route: RouteDecision | None = field(default=None, compare=False, repr=False)
    model_policy: str | None = None
    subscription_origin: RouteDecision | None = field(default=None, compare=False, repr=False)
    # Nonempty only for an owner-selected transport. Never contains credentials.
    access_binding: str = field(default="", repr=False)


class _QuotaShiftSession(Protocol):
    quota_shifted: bool


AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".amr", ".ogg", ".flac", ".aac"}
_WRAPPER_PREFIX_RE = re.compile(
    r"^(?:【来源：[^】]+】|【云端待闭环重要邮件上下文：[^】]+】)\s*",
    re.DOTALL,
)

MODE_LABELS: dict[str, str] = {
    "auto": "AUTO 智能调度",
    "claude": "Claude Opus",
    "sonnet": "Claude Sonnet",
    "gpt": "GPT",
    "gemini": "Gemini",
    "domestic": "DeepSeek",
    "orchestra": "Orchestra 双脑交响",
    "watergate_openai": "OpenAI API 水闸",
    "watergate_gemini": "Gemini API 水闸",
}


MODE_LABELS_EN: dict[str, str] = {
    "auto": "AUTO Smart Routing",
    "claude": "Claude Opus",
    "sonnet": "Claude Sonnet",
    "gpt": "GPT",
    "gemini": "Gemini",
    "domestic": "DeepSeek",
    "orchestra": "Orchestra Dual-Brain",
    "watergate_openai": "OpenAI API Gateway",
    "watergate_gemini": "Gemini API Gateway",
}


def _eff_lang(lang: str | None) -> str:
    return normalize_lang(lang) if lang else get_lang()


def get_mode_label(mode: str | None, lang: str | None = None) -> str:
    """返回内置或自定义渠道的可读显示名（en 返回英文标签，zh-CN 保持中文）。"""
    m = (mode or "auto").strip()
    labels = MODE_LABELS_EN if _eff_lang(lang) == "en" else MODE_LABELS
    if m == "domestic":
        return domestic_model_label(_has_domestic_key()[1])
    if m in labels:
        return labels[m]
    if m.startswith("custom:"):
        cprov = find_custom_provider(m, only_enabled=False)
        if cprov and cprov.get("name"):
            return str(cprov["name"])
        return m.split(":", 1)[-1]
    return m.upper()


def _strip_system_wrapper(prompt: str) -> str:
    """剥离远程网关注入的安全包装头与待办邮件提示头，确保路由只匹配用户真实原话。"""
    s = (prompt or "").strip()
    while True:
        nxt = _WRAPPER_PREFIX_RE.sub("", s, count=1).strip()
        if nxt == s:
            break
        s = nxt
    return s


# 0. 纯切换模式指令（无具体任务正文，锁定当前通道后续对话模型）
_SLASH_SWITCH_MAP: dict[str, str] = {
    "/orchestra": "orchestra",
    "/ds": "domestic",
    "/deepseek": "domestic",
    "/gpt": "gpt",
    "/codex": "gpt",
    "/sonnet": "sonnet",
    "/claude": "claude",
    "/opus": "claude",
    "/gemini": "gemini",
    "/agy": "gemini",
    "/auto": "auto",
}

_EFFORT_TOKEN_BODY = (
    r"极高|超高|最高|高档|高配|满血|高|"
    r"中档|中等|标准|中|"
    r"低档|低配|轻量|极速|低|"
    r"x[-_\s]?high|high|medium|med|low"
)

_SLASH_EFFORT_SWITCH_RE = re.compile(
    r"^(/[a-z0-9_-]+)\s*[·\-(\[（]?\s*("
    + _EFFORT_TOKEN_BODY
    + r")(?:档|档位|配|思考|推理|思维|模式|模型)?\s*[)\]）]?[吧呀呢啦哈噢。！!~～？?]*$",
    re.IGNORECASE,
)

_AUTO_RESTORE_NOUN_BODY = (
    r"auto|"
    r"轻量(?:的)?(?:日常|聊天|对话)?(?:模式|模型|档|档位|通道)?|"
    r"极速(?:的)?(?:日常|聊天|对话)?(?:模式|模型|档|档位|通道)?|"
    r"自动(?:日常|聊天|对话)?(?:模式|调度|路由|分配|模型|档|档位)?|"
    r"默认(?:日常|聊天|闲聊|对话|自动)?(?:模式|调度|路由|模型|档|档位)?|"
    r"日常(?:聊天|闲聊|对话|快答|普通|默认|自动)?(?:模式|模型|档|档位|通道|路由)?|"
    r"平时(?:用的|的)?(?:日常|聊天|闲聊|默认)?(?:模式|模型|档|档位)?|"
    r"普通(?:聊天|日常|默认)?(?:模式|模型|档|档位)?|"
    r"原本(?:的)?(?:默认|日常|自动)?(?:模式|模型|档|档位)?"
)

_SWITCH_LEAD = r"^(?:请|麻烦|帮我|先)?(?:把(?:当前|现在)?(?:的)?(?:模型|通道|模式|路由)|模型|通道)?\s*"
_STANDALONE_SWITCH_RE = re.compile(
    _SWITCH_LEAD +
    r"(?:切换(?:到|成|为|回)?|切(?:到|成|为|回)?|换(?:成|到|为|回|用)?|改(?:用|成|为|回)?|"
    r"恢复(?:到|为|成|默认)?|还原(?:到|为|成)?|退回(?:到)?|回到|调(?:成|回)|使?用|设为|"
    r"锁定(?:到|成|为)?|锁(?:成|定|为)?)\s*"
    r"("
    r"claude\s*sonnet(?:\s*\d+(?:\.\d+)*)?|sonnet(?:\s*\d+(?:\.\d+)*)?|"
    r"claude(?:\s*opus)?(?:\s*\d+(?:\.\d+)*)?|opus(?:\s*\d+(?:\.\d+)*)?|克劳德|"
    r"gpt|codex|openai|chatgpt|"
    r"gemini(?:\s*\d+(?:\.\d+)*)?(?:\s*(?:neon|carbon|hydrogen))?|neon|carbon|hydrogen|双子座|氢|氖|碳|"
    r"deepseek|ds|深度求索|"
    r"orchestra|双脑(?:交响|会诊|推演|模式)?|交响(?:模式|推演)?|"
    + _AUTO_RESTORE_NOUN_BODY
    + r")"
    r"(?:\s*[·\-(\[（]?\s*(?:"
    + _EFFORT_TOKEN_BODY
    + r")(?:档|档位|配|思考|推理|思维|模式|模型)?\s*[)\]）]?)?"
    r"\s*(?:模型|模式|通道|档|档位)?[吧呀呢啦哈噢。！!~～？?]*$",
    re.IGNORECASE,
)

_STANDALONE_UNLOCK_AUTO_RE = re.compile(
    r"^(?:请|麻烦|帮我|先)?(?:解除|取消|关掉|退出)(?:当前)?(?:模型|通道|模式)?(?:锁定|固定)"
    r"[吧呀呢啦哈噢。！!~～？?]*$",
    re.IGNORECASE,
)

_MODEL_ADJACENT_EFFORT_RE = re.compile(
    r"(?:claude(?:\s*(?:opus|sonnet))?|opus|sonnet|克劳德|"
    r"gemini(?:\s*(?:neon|carbon|hydrogen))?|neon|carbon|hydrogen|双子座|氢|氖|碳|"
    r"gpt|codex|openai|chatgpt)"
    r"(?:[\s\-]*\d+(?:\.\d+)*)*"
    r"\s*[·\-(\[（]?\s*("
    + _EFFORT_TOKEN_BODY
    + r")(?:档|档位|配|思考|推理|思维|模式|模型)?(?=[)\]）\s，,。！!？?~～吧呀呢啦哈噢]|$)",
    re.IGNORECASE,
)

_COMPOUND_XHIGH_RE = re.compile(
    r"(?:极高|超高)(?:档|档位|配|思考|推理|思维|模式)?|(?<![a-z0-9_])x[-_\s]?high(?![a-z0-9_])",
    re.IGNORECASE,
)
_COMPOUND_HIGH_RE = re.compile(
    r"(?:(?:稍微|稍|再|更|往)?(?:高一点|高一档|高档|高阶|高级|高配|强一点|强一档|强力)|满血|旗舰|加强版|深度思考|(?<![a-z0-9_])high(?![a-z0-9_]))",
    re.IGNORECASE,
)
_COMPOUND_MED_RE = re.compile(
    r"(?:中档|中等档位|中度思考|标准档|(?<![a-z0-9_])(?:medium|med)(?![a-z0-9_]))",
    re.IGNORECASE,
)
_COMPOUND_LOW_RE = re.compile(
    r"(?:低档|低配|轻量(?:模型|档|模式)|极速(?:模型|档|模式)|低度思考|(?<![a-z0-9_])low(?![a-z0-9_]))",
    re.IGNORECASE,
)


_EN_LEAD = r"^(?:please\s+)?"
_EN_TAIL = r"(?:[,\s]+please)?[\s.!]*$"
_EN_MODEL_BODY = (
    r"claude\s*sonnet(?:\s*\d+(?:\.\d+)*)?|sonnet(?:\s*\d+(?:\.\d+)*)?|"
    r"claude(?:\s*opus)?(?:\s*\d+(?:\.\d+)*)?|opus(?:\s*\d+(?:\.\d+)*)?|"
    r"gpt|codex|openai|chatgpt|"
    r"gemini(?:\s*\d+(?:\.\d+)*)?(?:\s*(?:neon|carbon|hydrogen))?|neon|carbon|hydrogen|"
    r"deepseek|orchestra"
)
_EN_EFFORT_BODY = r"x[-_\s]?high|high|medium|med|low"
_EN_PERSISTENT_VERB_BODY = (
    r"switch(?:\s+over)?\s+to|change\s+(?:the\s+)?model\s+to|set\s+(?:the\s+)?model\s+to|lock(?:\s+in)?\s+to"
)
_EN_STANDALONE_SWITCH_RE = re.compile(
    _EN_LEAD
    + r"(?:"
    + _EN_PERSISTENT_VERB_BODY
    + r"|use)\s+(?:the\s+)?("
    + _EN_MODEL_BODY
    + r")(?:\s+(?:model|mode))?(?:\s*[·\-(]?\s*("
    + _EN_EFFORT_BODY
    + r")\)?(?:\s+(?:effort|thinking|tier))?)?"
    + _EN_TAIL,
    re.IGNORECASE,
)
_EN_AUTO_RESTORE_RE = re.compile(
    _EN_LEAD
    + r"(?:"
    r"(?:(?:switch|go|change|set|get)\s+(?:me\s+)?(?:back\s+)?(?:to\s+)?|restore\s+(?:the\s+)?|back\s+to\s+|"
    r"revert\s+to\s+|reset\s+to\s+|use\s+)(?:the\s+)?(?:auto(?:matic)?|default|normal)(?:\s+(?:model|mode|routing))?"
    r"|(?:the\s+)?(?:default|auto(?:matic)?)\s+(?:model|mode|routing)"
    r"|unlock(?:\s+the)?\s+model"
    r")"
    + _EN_TAIL,
    re.IGNORECASE,
)
_EN_CUSTOM_SWITCH_RE = re.compile(
    _EN_LEAD
    + r"(?:"
    + _EN_PERSISTENT_VERB_BODY
    + r"|use)\s+(?:the\s+)?([A-Za-z0-9_.\- ]{2,128}?)(?:\s+(?:model|mode|channel|provider))?"
    + _EN_TAIL,
    re.IGNORECASE,
)


def _normalize_effort_word(raw_eff: str) -> str | None:
    s = re.sub(r"[\s\-_]+", "", (raw_eff or "").strip().lower())
    if not s:
        return None
    if s in ("xhigh", "极高", "超高", "最高"):
        return "xhigh"
    if s in ("high", "高", "高档", "高配", "满血"):
        return "high"
    if s in ("medium", "med", "中", "中档", "中等", "标准"):
        return "medium"
    if s in ("low", "低", "低档", "低配", "轻量", "极速"):
        return "low"
    return None


def extract_explicit_effort(prompt: str) -> str | None:
    """提取用户显式指定的思考档位（low / medium / high / xhigh），严防『中文/提高/低延迟』等正文词汇误判。"""
    clean = _strip_system_wrapper(prompt)
    if not clean or is_routing_meta_question(clean):
        return None
    m_slash = _SLASH_EFFORT_SWITCH_RE.match(clean.strip())
    if m_slash:
        return _normalize_effort_word(m_slash.group(2))
    adj_matches = list(_MODEL_ADJACENT_EFFORT_RE.finditer(clean))
    if adj_matches:
        norm = _normalize_effort_word(adj_matches[-1].group(1))
        if norm is not None:
            return norm
    if _COMPOUND_XHIGH_RE.search(clean):
        return "xhigh"
    if _COMPOUND_HIGH_RE.search(clean):
        return "high"
    if _COMPOUND_MED_RE.search(clean):
        return "medium"
    if _COMPOUND_LOW_RE.search(clean):
        return "low"
    return None


def _normalize_switch_token(raw_tok: str) -> str:
    tok = re.sub(r"\s+", " ", (raw_tok or "").strip().lower())
    if tok.startswith(("auto", "自动", "默认", "日常", "平时", "普通", "原本")):
        return "auto"
    if "sonnet" in tok:
        return "sonnet"
    if tok.startswith(("claude", "opus", "克劳德")):
        return "claude"
    if tok.startswith(("gpt", "codex", "openai", "chatgpt")):
        return "gpt"
    if tok.startswith(("gemini", "neon", "carbon", "hydrogen", "双子座", "氢", "氖", "碳")):
        return "gemini"
    if tok.startswith(("deepseek", "ds", "深度求索")):
        return "domestic"
    if tok.startswith(("orchestra", "双脑", "交响")):
        return "orchestra"
    return "auto"


_CUSTOM_STANDALONE_SWITCH_RE = re.compile(
    r"^(?:请|麻烦|帮我|先)?(?:把(?:当前)?模型|把通道|把渠道|模型|渠道)?\s*"
    r"(?:切换(?:到|成|为|回)?|切(?:到|成|为|回)?|换(?:成|到|为|回|用)?|改(?:用|成|为|回)?|恢复(?:到|为|成)?|使?用|设为|调(?:成|回))\s*"
    r"([^\n，,。！!？?~～]{2,128}?)"
    r"\s*(?:模型|模式|通道|渠道|档)?[吧呀呢啦哈噢。！!~～？?]*$",
    re.IGNORECASE,
)


def parse_standalone_switch(prompt: str) -> tuple[str | None, str | None]:
    """识别纯模型切换短指令，返回 `(target_mode, explicit_effort)`。

    兼容版本号与尾随思考档位（如 `切Claude sonnet 高`、`切 Claude Sonnet 5.5 高`、`/sonnet high`、`切 opus 低`），
    以及口语化恢复默认（如 `改回日常聊天模型`、`换回日常模型`、`恢复默认模型`、`切回日常档`、`改回自动`）。
    若包含具体任务正文（如 `用 Claude 帮我润色这段话`），返回 `(None, None)`。
    """
    clean = strip_address_prefix(_strip_system_wrapper(prompt))
    if not clean or "\n" in clean or is_routing_meta_question(clean):
        return None, None
    low = clean.lower().rstrip("。！!~～ ")
    if low in _SLASH_SWITCH_MAP:
        return _SLASH_SWITCH_MAP[low], None
    if _STANDALONE_UNLOCK_AUTO_RE.match(clean):
        return "auto", None
    if _EN_AUTO_RESTORE_RE.match(clean):
        return "auto", None
    m_en_c = _EN_CUSTOM_SWITCH_RE.match(clean)
    if m_en_c:
        cprov_en = match_custom_provider_in_text(m_en_c.group(1).strip())
        if cprov_en is not None:
            return f"custom:{cprov_en['id']}", extract_explicit_effort(clean)
    m_en = _EN_STANDALONE_SWITCH_RE.match(clean)
    if m_en:
        return _normalize_switch_token(m_en.group(1)), _normalize_effort_word(m_en.group(2) or "")
    m_se = _SLASH_EFFORT_SWITCH_RE.match(clean.strip())
    if m_se:
        slash_cmd = m_se.group(1).lower()
        eff_val = _normalize_effort_word(m_se.group(2))
        if slash_cmd in _SLASH_SWITCH_MAP:
            return _SLASH_SWITCH_MAP[slash_cmd], eff_val
        cprov_s = match_custom_provider_in_text(slash_cmd[1:])
        if cprov_s is not None:
            return f"custom:{cprov_s['id']}", eff_val
    if low.startswith("/") and " " not in low and len(low) > 1:
        cprov = match_custom_provider_in_text(low[1:])
        if cprov is not None:
            return f"custom:{cprov['id']}", None
    # 优先匹配已启用的自定义渠道（防止自定义「Claude中转」被泛化词「Claude」截胡）
    mc = _CUSTOM_STANDALONE_SWITCH_RE.match(clean)
    if mc:
        cand_tok = mc.group(1).strip()
        # 排除明显带后续动作的句子
        if not re.search(r"(?:帮我|请帮|分析|润色|看看|写|查|改|翻译|总结|聊(?!(?:天模型|天模式|天档)))", cand_tok):
            cprov = match_custom_provider_in_text(cand_tok)
            if cprov is not None:
                return f"custom:{cprov['id']}", extract_explicit_effort(clean)
    m = _STANDALONE_SWITCH_RE.match(clean)
    if m:
        target = _normalize_switch_token(m.group(1))
        eff = ("low" if _COMPOUND_LOW_RE.search(clean) else None) if target == "auto" else extract_explicit_effort(clean)
        return target, eff
    return None, None


def switch_reference(clean: str) -> str:
    command = _CUSTOM_STANDALONE_SWITCH_RE.fullmatch(clean) or _EN_CUSTOM_SWITCH_RE.fullmatch(clean)
    return command[1] if command else ""


def access_reference(lead: str) -> tuple[str, str, bool] | None:
    """Read a transport qualifier only in the trusted switch command, never in task prose."""
    import unicodedata
    clean = strip_address_prefix(_strip_system_wrapper(lead)).strip()
    if not clean or len(clean) > 160 or clean.endswith(("?", "？")) or is_routing_meta_question(clean):
        return None
    clean = unicodedata.normalize("NFKC", clean).casefold()
    command = re.sub(r"^(?:这一?[轮次]|本[轮次]|just this turn)\s*", "", clean)
    ref = switch_reference(command).strip()
    if not ref:
        return None
    # ASR can split acronyms and emit full-width punctuation.
    ref = re.sub(r"(?<![a-z])g\s*p\s*t(?![a-z])", "gpt", ref)
    digits = "零一二三四五六七八九"
    ref = re.sub(rf"[{digits}\d]+(?:\s*[.点]\s*[{digits}\d]+)+",
                 lambda m: m[0].translate(str.maketrans(digits, "0123456789")), ref)
    ref = re.sub(r"(?<=\d)\s*[.点]\s*(?=\d)", ".", ref)
    marker = r"(a\s*p\s*i|订阅|subscription)(?:\s*(?:大脑|账号|渠道|通道|模式))?"
    suffix = re.search(r"(?:\s*的\s*)?" + marker + "$", ref)
    prefix = re.match(marker + r"(?:\s+|的|(?=" + "|".join(model_sync.MODEL_NAMESPACES) + r"))", ref)
    if suffix:
        name = ref[:suffix.start()].strip()
    elif prefix:
        name = ref[prefix.end():].strip()
    else:
        return None
    # A task like "用 Python 写一个 API" does not select an account.
    if (name and re.match(r"^(?:(?:请|先|帮我)\s*)?(?:使?用|use\s)", command)
            and re.search(r"[\u4e00-\u9fff]", name) and not re.search(r"[a-z0-9_.-]$", name)):
        return None
    return ("api" if (suffix or prefix)[1].startswith("a") else "subscription", name, command != clean)


def parse_standalone_mode_switch(prompt: str) -> str | None:
    """识别纯模型切换短指令（如 `/claude`、`切Claude sonnet 高`、`切到 硅基`、`切回自动`）。

    若包含具体任务正文（如 `用 Claude 帮我润色这段话`），返回 None。
    """
    if prompt and access_reference(prompt):
        return "access"
    mode = parse_standalone_switch(prompt)[0]
    if mode or not prompt:
        return mode
    # A relay only reserves a standalone setting. Resolution and mutation
    # happen on the desktop against the signed-in user's current catalog.
    clean = strip_address_prefix(_strip_system_wrapper(prompt))
    reference = switch_reference(clean)
    if reference and not clean.endswith(("?", "？")) and not has_attached_switch_task(clean):
        return model_sync.versioned_family(reference)
    return None


def is_route_matching_mode(route: RouteDecision, requested_mode: str) -> bool:
    """校验实际执行的路由是否真正命中用户显式点名的模型家族（杜绝静默伪切换）。"""
    req = (requested_mode or "").strip().lower()
    mlow = (route.model or "").lower()
    if req.startswith("custom:"):
        return route.provider.lower() == req
    if req in ("watergate_openai", "watergate"):
        return route.provider in ("watergate", "watergate_openai")
    if req == "watergate_gemini":
        return route.provider == "watergate_gemini"
    if req == "sonnet":
        return route.provider == "agy" and "sonnet" in mlow
    if req == "claude":
        return route.provider == "agy" and any(k in mlow for k in ("claude", "opus", "sonnet"))
    if req == "gemini":
        return route.provider == "watergate_gemini" or (
            route.provider == "agy" and not any(k in mlow for k in ("claude", "opus", "sonnet")))
    if req == "gpt":
        return route.provider in ("codex", "watergate", "watergate_openai")
    if req == "orchestra":
        return route.provider == "orchestra"
    if req == "domestic":
        return route.provider == "domestic"
    return True


# 1. 显式点名覆盖（100% 遵从老板指令；sonnet 置于泛化 claude 之前防截胡）
_PERSISTENT_SWITCH_VERB_PREFIX = (
    r"(?:切换(?:到|成|为)?|切(?:到|成|为)?|换(?:成|到|为|用)?|改(?:用|成|为)?|锁定(?:到|成|为)?|锁(?:成|定|为)?|设为|调成"
    r"|(?<![a-z])(?:" + _EN_PERSISTENT_VERB_BODY + r")(?![a-z]))"
)
_EXPLICIT_VERB_PREFIX = (
    r"(?:切换(?:到|成|为)?|切(?:到|成|为)?|换(?:成|到|为|用)?|改(?:用|成|为)?|锁定(?:到|成|为)?|锁(?:成|定|为)?|设为|调成|使?用|让|叫|调(?:用|成)?"
    r"|(?<![a-z])(?:" + _EN_PERSISTENT_VERB_BODY + r"|use|ask|run\s+with)(?![a-z]))"
)
EXPLICIT_MODEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:deepseek|ds(?![a-z0-9_])|深度求索)", re.IGNORECASE), "domestic"),
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:gpt|codex|chatgpt|openai)", re.IGNORECASE), "gpt"),
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:claude\s+)?sonnet(?![a-z0-9_])", re.IGNORECASE), "sonnet"),
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:claude|opus(?![a-z0-9_])|克劳德)", re.IGNORECASE), "claude"),
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:gemini|neon(?![a-z0-9_])|carbon(?![a-z0-9_])|hydrogen(?![a-z0-9_])|氢|氖|碳|双子座)", re.IGNORECASE), "gemini"),
    (re.compile(_EXPLICIT_VERB_PREFIX + r"\s*(?:orchestra|双脑(?:交响|会诊|推演|模式)?|交响(?:推演|模式)?)", re.IGNORECASE), "orchestra"),
)
_PERSISTENT_MODEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:deepseek|ds(?![a-z0-9_])|深度求索)", re.IGNORECASE), "domestic"),
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:gpt|codex|chatgpt|openai)", re.IGNORECASE), "gpt"),
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:claude\s+)?sonnet(?![a-z0-9_])", re.IGNORECASE), "sonnet"),
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:claude|opus(?![a-z0-9_])|克劳德)", re.IGNORECASE), "claude"),
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:gemini|neon(?![a-z0-9_])|carbon(?![a-z0-9_])|hydrogen(?![a-z0-9_])|氢|氖|碳|双子座)", re.IGNORECASE), "gemini"),
    (re.compile(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*(?:orchestra|双脑(?:交响|会诊|推演|模式)?|交响(?:推演|模式)?)", re.IGNORECASE), "orchestra"),
)

_MODEL_STATUS_SLASH = {"/status", "/model", "/whoami", "/brain"}
_MODEL_STATUS_QUERY_RE = re.compile(
    r"^(?:请问|问一下|查一下|看看|告诉我)?(?:你)?(?:现在|当前|目前|此刻)?"
    r"(?:走的是|走的|用的是|用的|在用|是|跑的是|挂的是)?"
    r"(?:哪个|什么|哪款|啥|哪种)?(?:大脑|模型|引擎|通道|路由|模式|订阅还是\s*api|api\s*还是订阅)"
    r"(?:状态|情况|啊|呢|呀|吗|嘛)?[？?。！!~～]*$",
    re.IGNORECASE,
)
_EN_MODEL_STATUS_RE = re.compile(
    r"^(?:please\s+)?(?:tell\s+me\s+)?(?:"
    r"(?:what|which)\s+(?:model|brain|engine|llm)\s+(?:are\s+you\s+(?:using|on|running(?:\s+on)?)"
    r"|is\s+(?:currently\s+|now\s+)?(?:running|active|in\s+use|being\s+used)|am\s+i\s+(?:using|on|talking\s+to))"
    r"(?:\s+(?:right\s+now|currently|now|at\s+the\s+moment))?"
    r"|(?:what(?:'s|\s+is)\s+)?(?:the\s+)?(?:current|active)\s+(?:model|brain|engine)(?:\s+status)?"
    r"|(?:model|brain|engine)\s+status"
    r")[\s.!?]*$",
    re.IGNORECASE,
)
_STATUS_ACTION_EXCLUSION_RE = re.compile(r"(?:帮我|请做|写|改|分析|总结|翻译|审|顺便|切|换)")

# 2. 正交能力特征探针
_IMAGE_GEN_RE = re.compile(
    r"(?:生成|画|制作|做一张|来一张|p一张|修一下).{0,12}(?:图|照片|相片|海报|壁纸|头像|插画)|文生图|生图",
    re.IGNORECASE,
)
# 重度烧 Token / 业务逻辑编码 / 批量重复工程 -> 分流给 GPT 6.2
_WORKLOAD_GPT_RE = re.compile(
    r"(?:```|traceback|\.py\b|\.kt\b|\.java\b|\.gradle\b|\.ts\b|\.js\b|\.sql\b|"
    r"代码|编码|业务逻辑|接口实现|写个?脚本|重构|排错|报错|bug|debug|内存泄漏|算法|"
    r"批量|全量|逐条|遍历|重复处理|转换格式)",
    re.IGNORECASE,
)
# 调研 / 方案梳理 / 汇报展示 / 常规论文与文档撰写 -> 分流给 Gemini Carbon(M/H) / Neon(H)
_RESEARCH_GEMINI_RE = re.compile(
    r"(?:调研|检索|对比|梳理|评估|规划|方案|周报|复盘|总结|论文|润色|降重|latex|综述|摘要|章节|大纲|文案|邮件正文|"
    r"ppt|幻灯片|演示文稿|稿子|讲稿|演讲稿|逐字稿|汇报|组会|文献|分享|开题|中期|答辩|报告|提纲|框架|纪要|"
    r"翻译|精翻|校对|审阅|改写|扩写|提炼|拆解|思路|分析|表格|excel|word|docx|pdf|简历|计划书|申请书|专利|设计文档|需求文档|prd)",
    re.IGNORECASE,
)
# 口语化升档信号（覆盖“高一点/强一点/聪明点/认真做/满血/旗舰”等各种日常说法）
_UPGRADE_HINT_RE = re.compile(
    r"(?:(?:稍微|稍|再|更|往)?(?:高一点|高一档|高档|高阶|高级|高配|强一点|强一档|强力|好一点|好点的|聪明一点|聪明点|厉害一点|厉害点)|"
    r"满血|旗舰|加强版|升档|升级模型|换强|换好点|别用低配|别用极速|认真点|认真做|仔细点|细致|慎重|专业点|高质量|高标准|深度思考|好好想想|"
    r"\b(?:neon|carbon|high|pro|ultra|max|xhigh|opus|stronger|smarter|better\s*model)\b)",
    re.IGNORECASE,
)
# 高门槛交响并发推演探针：仅老板显式要求多视角/双脑会诊/交叉验证/多模型对比权衡/orchestra 时触发，绝不拖慢日常快答
_ORCHESTRATE_RE = re.compile(
    r"(?:多视角(?:推演|会诊|论证|权衡|分析|交叉|评估)|"
    r"双脑(?:会诊|推演|并发|对比|权衡|交叉|论证)|"
    r"(?:跨视角|跨家族|双模型|多模型)?交叉验证|"
    r"(?:多模型|双模型)(?:对比权衡|对比推演|对比评估|并发推演|会诊|权衡)|"
    r"交响(?:推演|会诊|并发)|"
    r"\borchestra(?:te)?\b)",
    re.IGNORECASE,
)
# 仅极难高风险博弈/严苛终审或口语点名顶配才自动破格启用 Claude Opus
_APEX_CLAUDE_RE = re.compile(
    r"(?:回复审稿人|rebuttal|毒舌审稿|严苛审稿|终审修改|极难|顶配|最强模型|王牌模型|压箱底|终极审稿|大修回复)",
    re.IGNORECASE,
)
_DEEP_PLANNING_RE = re.compile(
    r"长期计划|学习计划|复习计划|训练计划|备考计划|课程规划|阶段规划|循序渐进|"
    r"每天.{0,12}(?:整理|生成|给我一个|出一道|训练)|第一.{4,120}第二",
    re.DOTALL,
)
_DEEP_RE = re.compile(r"(?:深度|全面|彻底|系统性|精修|架构设计|对比权衡|深入)", re.IGNORECASE)


def is_model_status_query(prompt: str) -> bool:
    """识别纯查询当前运行大脑/模型状态的短问（0 Token 由代码直接据实作答）。"""
    clean = strip_address_prefix(_strip_system_wrapper(prompt))
    if not clean or "\n" in clean or len(clean) > 45:
        return False
    low = clean.lower().rstrip("。！!？?~～ ")
    if low in _MODEL_STATUS_SLASH:
        return True
    if re.fullmatch(r"(?:你)?(?:现在|目前|当前)?(?:是)?满血(?:状态)?[吗么嘛]", low):
        return True
    if _EN_MODEL_STATUS_RE.match(clean):
        return True
    if _STATUS_ACTION_EXCLUSION_RE.search(clean):
        return False
    return bool(_MODEL_STATUS_QUERY_RE.match(clean))


_ROUTING_META_RE = re.compile(
    r"(?:满血|高配|旗舰|高档|升档|强模型).{0,8}(?:吗|么|嘛|[?？])"
    r"|(?:为什么|怎么|为何|为啥|咋).{0,22}(?:切|换|路由|后缀|模型|满血)"
    r"|(?:为啥|为什么|怎么又).{0,36}(?:bug|故障|网关|超时)"
    r"|(?:切到|换成|后缀|bug|模型|满血).{0,32}(?:是什么|什么意思|怎么变|算是?bug吗|需要我修吗)"
    r"|(?:网关|时限|超时|后缀|档位|满血|gateway|timeout).{0,36}(?:什么意思|算.{0,3}bug|需要我修|是什么意思)"
    r"|(?:why|how come)\s+(?:did|do|does|is|are|was|were|have|you|it)\b.{0,36}\b(?:switch\w*|chang\w*|rout\w*|model|suffix)\b"
    r"|(?:what does|is).{0,20}(?:gateway timeout|gateway deadline).{0,24}(?:mean|bug)",
    re.IGNORECASE,
)


def is_routing_meta_question(prompt: str) -> bool:
    """A question about a displayed model or gateway message, without a new task."""
    text = _strip_system_wrapper(prompt)
    standalone = re.fullmatch(
        r"(?:(?:这|那|这个|那个)?算(?:是|不算)?(?:个|一个)?\s*bug\s*(?:吗|么|嘛)?|"
        r"(?:需要|要不要)我(?:来|去)?修(?:复|一下)?(?:吗|么|嘛)?|"
        r"why (?:is|are) (?:it|you) using (?:gpt|gemini|claude|sonnet|deepseek))"
        r"[\s。.!！?？]*", text, re.IGNORECASE,
    )
    if not standalone and not _ROUTING_META_RE.search(text):
        return False
    if re.search(
        r"```|[\w./\\-]+\.(?:py|js|ts|java|kt|sql)\b|(?:请|帮我|给我)(?:排查|实现|修复|修改|重构|写)|"
        r"(?:排查|检查|修复|修改)(?:一下|这段|这个|这份)?(?:代码|脚本|函数)|"
        r"\b(?:fix|patch|debug|implement)\s+(?:this|the|my)\s+(?:code|script|function|bug)\b",
        text, re.IGNORECASE,
    ):
        return False
    return not re.search(
        r"(?:[，,。；;！!？?]|然后|顺便)\s*(?:现在|再|顺便|然后)?\s*"
        r"(?:请|帮我|给我|修复|实现|切到|切换到|改用|用\s*(?:gpt|gemini|claude)|please\b|implement\b|switch to\b)",
        text, re.IGNORECASE,
    )


_ATTACHED_TASK = re.compile(
    r"(?:写(?:个|一|代码|稿|封|份)|(?:帮我|给我)(?:写|做|分析|查|看|改|解释|算|整理)|"
    r"修复|重构|排查|实现|润色|总结|翻译|对比|做(?:个|一|份|ppt)|"
    r"\b(?:write|draft|summarize|translate|implement|debug|explain|compare|review|generate)\b)",
    re.IGNORECASE,
)


_SWITCH_SEPARATOR = re.compile(r"[,，:：;；。\r\n]|\b(?:and then|then)\b|然后|顺便", re.IGNORECASE)


def switch_clauses(text: str) -> list[str]:
    """Split only the leading control. Preserve the task, including its own separators."""
    sep = _SWITCH_SEPARATOR.search(text)
    head = text[:sep.start()] if sep else text
    task = _ATTACHED_TASK.search(head)
    if task and task.start() and switch_reference(head[:task.start()].strip()):
        return [head[:task.start()].strip(), text[task.start():]]
    if not sep:
        return [text]
    offset = sep.end()
    while offset < len(text):
        if text[offset].isspace():
            offset += 1
        elif sep := _SWITCH_SEPARATOR.match(text, offset):
            offset = sep.end()
        else:
            break
    return [head, text[offset:]]


def switch_task_body(prompt: str) -> str:
    """Consume a resolved switch once. Slice the original, never rebuild task text from tokens."""
    text = _strip_system_wrapper(prompt)
    pieces = switch_clauses(text)
    if len(pieces) == 1:
        return text if _ATTACHED_TASK.search(text) else ""
    body = pieces[1]
    tail = body.strip(" .!?！？，,。")
    if not tail or re.fullmatch(
        r"(?:谢谢|辛苦了|麻烦了|拜托了?|请|吧|好了|please|thanks|thank you|sir|boss)",
        tail, re.IGNORECASE,
    ) or parse_standalone_mode_switch(tail):
        return ""
    return body


def has_attached_switch_task(prompt: str) -> bool:
    return bool(switch_task_body(prompt))


_CUSTOM_EXPLICIT_HEAD_RE = re.compile(
    _EXPLICIT_VERB_PREFIX + r"\s*([^\n，,。！!？?]{2,24})",
    re.IGNORECASE,
)
_CUSTOM_PERSISTENT_HEAD_RE = re.compile(
    _PERSISTENT_SWITCH_VERB_PREFIX + r"\s*([^\n，,。！!？?]{2,24})",
    re.IGNORECASE,
)


_INLINE_AUTO_RESTORE_RE = re.compile(
    r"(?:(?:切换回|切回|换回|改回|调回|恢复(?:到|成|为)?|回到)\s*(?:"
    + _AUTO_RESTORE_NOUN_BODY
    + r")"
    r"|(?<![a-z])(?:go\s+back\s+to|switch\s+back\s+to|back\s+to|revert\s+to|restore(?:\s+the)?)\s+(?:the\s+)?"
    r"(?:auto(?:matic)?(?:\s+(?:model|mode|routing))?|default\s+(?:model|mode|routing))(?![a-z]))",
    re.IGNORECASE,
)


def extract_explicit_mode(prompt: str) -> str | None:
    clean = strip_address_prefix(_strip_system_wrapper(prompt))
    if is_routing_meta_question(clean):
        return None
    # A model control must lead the request. Never search through quoted or forwarded content.
    clean = re.sub(_SWITCH_LEAD, "", clean, count=1)
    if _ORCHESTRATE_RE.match(clean):
        return "orchestra"
    if _INLINE_AUTO_RESTORE_RE.match(clean):
        return "auto"
    if mc := _CUSTOM_EXPLICIT_HEAD_RE.match(clean):
        cprov = match_custom_provider_in_text(mc.group(1))
        if cprov is not None:
            return f"custom:{cprov['id']}"
    for pat, mode in EXPLICIT_MODEL_PATTERNS:
        if pat.match(clean):
            return mode
    return None


def extract_switch_intent(prompt: str) -> tuple[str | None, bool, bool]:
    """解析 (目标模型家族, 是否持久切通道动词, 是否附带高档/高配诉求)."""
    clean = _strip_system_wrapper(prompt)
    mode = extract_explicit_mode(clean)
    if mode is None:
        return None, False, False
    if mode == "auto":
        return "auto", True, False
    eff = extract_explicit_effort(clean)
    wants_high = eff in ("high", "xhigh")
    clean = re.sub(_SWITCH_LEAD, "", strip_address_prefix(clean), count=1)
    is_persistent = False
    if mode.startswith("custom:"):
        if mp := _CUSTOM_PERSISTENT_HEAD_RE.match(clean):
            cprov = match_custom_provider_in_text(mp.group(1))
            if cprov is not None and f"custom:{cprov['id']}" == mode:
                is_persistent = True
        return mode, is_persistent, wants_high
    for pat, pmode in _PERSISTENT_MODEL_PATTERNS:
        if pmode == mode and pat.match(clean):
            is_persistent = True
            break
    return mode, is_persistent, wants_high


def _short_tag(model_name: str, suffix: str) -> str:
    eff = {"L": "low", "M": "medium", "H": "high", "XH": "xhigh"}.get((suffix or "").upper(), "medium")
    return get_provider_display_tag("agy", model_name, eff)


def _has_domestic_key() -> tuple[bool, str]:
    from core.api_catalog import DEEPSEEK, resolve_model

    key = get_setting(("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY"))
    model = get_setting("DOMESTIC_MODEL", default="deepseek-chat")
    base = get_setting(("DOMESTIC_BASE_URL", "DOMESTIC_API_BASE"), default=DEEPSEEK)
    return bool(key), resolve_model(base, model, key)


def _with_domestic(fallbacks: tuple[RouteDecision, ...]) -> tuple[RouteDecision, ...]:
    has_dom, dom_model = _has_domestic_key()
    if has_dom:
        return (*fallbacks, RouteDecision("domestic", dom_model, "medium", "国内备", f"断网/限流兜底：{dom_model}"))
    return fallbacks


_GEMINI_TIER_ALIASES = {"hydrogen": "氢", "neon": "氖", "carbon": "碳"}


def gemini_tier_name(token: str) -> str:
    return next((name for name, alias in _GEMINI_TIER_ALIASES.items() if token == alias), token)


def _explicit_gemini_tier(text: str, english: str) -> bool:
    cjk = _GEMINI_TIER_ALIASES[english]
    model_context = r"(?:模型|模式|档位?|通道|低档|中档|高档|低配|中配|高配)"
    return bool(re.search(
        rf"(?<![a-z0-9_]){english}(?![a-z0-9_])|(?<![\u3400-\u9fff]){cjk}\s*{model_context}|"
        rf"(?:切换?(?:到|成|回)?|换(?:到|成|回)?|使用|用|启用|指定|锁定|选择|gemini(?:\s*4)?)"
        rf"\s*{cjk}(?=$|[\s，。,.！!？?：:]|{model_context}|帮我|来看|看一下|回答|处理)",
        text, re.IGNORECASE,
    ))


def _classify_intent(prompt: str, has_attachments: bool = False) -> tuple[str, bool]:
    """返回 (capability: fast | research | workload | apex | orchestra, is_deep)。"""
    text = prompt.strip()
    if is_routing_meta_question(text):
        return "fast", False
    has_upgrade = bool(_UPGRADE_HINT_RE.search(text))
    is_deep = bool(_DEEP_RE.search(text)) or has_upgrade or len(text) >= 260

    if _ORCHESTRATE_RE.search(text):
        return "orchestra", True
    if _APEX_CLAUDE_RE.search(text):
        return "apex", True
    if _DEEP_PLANNING_RE.search(text):
        return "research", True
    if _IMAGE_GEN_RE.search(text):
        return "research", has_upgrade
    # 超长重度输入（>=600字）或明确编码/业务逻辑/批量活 -> 交由耐烧的 GPT 池扛
    if _WORKLOAD_GPT_RE.search(text) or len(text) >= 600:
        return "workload", is_deep
    if _RESEARCH_GEMINI_RE.search(text) or has_attachments or is_deep:
        return "research", is_deep
    return "fast", False


def build_orchestra_route(
    reason: str = "",
    *,
    tiers: dict[str, str] | None = None,
) -> RouteDecision:
    """构建 Gemini 与 Codex 跨生态双脑并发推演路由与单路降级兜底链。"""
    t = tiers if tiers is not None else get_model_tiers(force_refresh=False)
    neon_h = t["neon_high"]
    g_deep = t.get("gpt_deep", model_sync.DEFAULT_TIERS["gpt_deep"])
    neon_tag = _short_tag(neon_h, "H")

    branch_a = OrchestraBranch(
        name="gemini_neon",
        provider="agy",
        family="gemini",
        model=neon_h,
        effort="high",
        tag=neon_tag,
        role_lens=(
            "全局检索、学术严谨性与风险盲区视角"
            "（重点审视事实与理论完备性、隐含假设漏洞、合规与安全隐患、极端反例盲区）"
        ),
    )
    branch_b = OrchestraBranch(
        name="gpt_astra",
        provider="codex",
        family="openai",
        model=g_deep,
        effort="high",
        tag=get_provider_display_tag("codex", g_deep, "high"),
        role_lens=(
            "系统工程、落地可行性与量化成本视角"
            "（重点审视工程实现复杂度、故障恢复韧性、时延/算力/维护成本量化与最小可行路径）"
        ),
    )
    fb_neon_h = RouteDecision("agy", neon_h, "high", neon_tag, f"双脑降级单路兜底：{neon_h}")
    fb_deep_h = RouteDecision("codex", g_deep, "high", get_provider_display_tag("codex", g_deep, "high"), f"双脑降级单路兜底：{g_deep}(high)")
    eff_reason = reason or f"AUTO·双脑交响推演 ({neon_h} + {g_deep})"
    return RouteDecision(
        provider="orchestra",
        model=f"{neon_h} + {g_deep}",
        effort="high",
        tag="Orchestra·双脑",
        reason=eff_reason,
        fallbacks=_with_domestic((fb_neon_h, fb_deep_h)),
        branches=(branch_a, branch_b),
    )


def _target_to_route_node(target: dict | None, reason_label: str) -> RouteDecision | None:
    if not isinstance(target, dict):
        return None
    prov = str(target.get("provider_id") or target.get("provider") or "").strip()
    if not prov or prov.lower() == "none":
        return None
    if prov not in ("agy", "codex"):
        from app.brain_config import _effective_api_target
        target = _effective_api_target(target)
    if prov.startswith("custom:") or (prov != "domestic" and is_direct_provider_id(prov)):
        cprov = find_custom_provider(prov, only_enabled=True)
        if cprov is None:
            return None
        prov = f"custom:{cprov['id']}"
        eff_model = (
            str(target.get("model") or "").strip()
            or str(cprov.get("default_model") or "").strip()
            or (cprov["models"][0] if cprov.get("models") else "")
        )
        effort = str(target.get("effort") or "medium").strip().lower()
        tag = get_provider_display_tag(prov, eff_model, effort)
        return RouteDecision(prov, eff_model, effort, tag, f"{reason_label}：{cprov['name']} ({eff_model})")

    eff_model = str(target.get("model") or "").strip()
    effort = str(target.get("effort") or "medium").strip().lower()
    if prov in ("codex", "agy"):
        eff_model = model_sync.resolve_cli_model(prov, eff_model, target.get("model_policy"))
    if prov == "domestic" and not eff_model:
        _, eff_model = _has_domestic_key()
    tag = get_provider_display_tag(prov, eff_model, effort)
    return RouteDecision(prov, eff_model or None, effort, tag, f"{reason_label}：{eff_model or prov}",
                         model_policy=target.get("model_policy"))


def resolve_configured_slot_route(slot_name: str, reason_prefix: str = "配置舱编排") -> RouteDecision | None:
    """若 `app/.brain_config.json` 配置了对应档位覆盖，则实时构建该档位的 `RouteDecision` 及其备胎链。"""
    cfg = get_brain_config()
    slots = cfg.get("routing_slots")
    if not isinstance(slots, dict) or slot_name not in slots:
        return None
    scfg = slots.get(slot_name)
    if not isinstance(scfg, dict):
        return None

    return _slot_to_route(scfg, reason_prefix, append_domestic=slot_name != "fallback")


def _slot_to_route(scfg: dict, reason_prefix: str, *, append_domestic: bool) -> RouteDecision | None:
    nodes: list[RouteDecision] = []
    for key_name, lbl in (
        ("primary", reason_prefix),
        ("fallback_1", "备胎1"),
        ("fallback_2", "备胎2"),
    ):
        nd = _target_to_route_node(scfg.get(key_name), lbl)
        if nd is not None:
            nodes.append(nd)
    if not nodes:
        return None

    head = nodes[0]
    tail = tuple(nodes[1:])
    if append_domestic and head.provider != "domestic" and not any(x.provider == "domestic" for x in tail):
        tail = _with_domestic(tail)
    return replace(head, fallbacks=tail)


def _apply_agy_quota_shift(
    route: RouteDecision, slot: str, session: _QuotaShiftSession | None, *, remember_slot: bool = False,
) -> RouteDecision:
    if route.provider == "agy" and _subscription_enabled("gemini"):
        return route
    if (
        slot not in ("research", "research_deep", "workload")
        or route.provider != "agy"
        or not any(alias in (route.model or "").lower() for alias in ("gemini", "hydrogen", "carbon", "neon", "argon"))
    ):
        return route
    if remember_slot:
        route = replace(route, quota_slot=slot)

    snapshot = agy_quota.get_cached_agy_quota()
    shifted, detail = (False, "") if snapshot is None else agy_quota.evaluate_gemini_quota_shift(
        currently_shifted=getattr(session, "quota_shifted", False), snapshot=snapshot,
    )
    if session is not None:
        session.quota_shifted = shifted
    if not shifted:
        return route

    deep = slot != "research"
    effort = "high" if deep else "medium"
    if agy_quota.is_agy_3p_healthy(snapshot):
        provider = "agy"
        tier = "opus_high" if deep else "sonnet_med"
        model = get_model_tiers(force_refresh=False).get(tier) or model_sync.DEFAULT_TIERS[tier]
    else:
        codex = inspect_codex_auth_status()
        if not codex.get("logged_in"):
            return route
        provider = "codex"
        models = codex.get("models") or []
        tiers = model_sync._derive_tiers([], models)
        model = tiers["gpt_deep" if deep else "gpt_go"]
        if models and model not in models:
            model = next((name for name in models if name.startswith("gpt-")), "")
            if not model:
                return route

    tail = tuple(
        fallback for fallback in route.fallbacks
        if (fallback.provider, fallback.model, fallback.effort) != (provider, model, effort)
    )
    return RouteDecision(
        provider, model, effort, get_provider_display_tag(provider, model, effort),
        f"[额度预警前置切流] {detail}，切换至 {model}",
        (*tail, replace(route, fallbacks=())),
        quota_slot=slot, unshifted_route=route,
    )


def _is_auto_quota_session(mode: str, session: _QuotaShiftSession | None) -> bool:
    return mode.lower() == "auto" and str(getattr(session, "mode", mode)).lower() == "auto"


def reuse_route_for_quota(
    route: RouteDecision, mode: str, slot: str, session: _QuotaShiftSession, *, allow_quota_shift: bool = True,
) -> RouteDecision:
    original = route.unshifted_route or route
    if not allow_quota_shift or not _is_auto_quota_session(mode, session):
        return original
    return _apply_agy_quota_shift(original, route.quota_slot or slot, session)


def build_escalated_route(
    target: str, family_mode: str = "auto", *, session: _QuotaShiftSession | None = None,
    allow_quota_shift: bool = True,
) -> RouteDecision:
    """当 Hydrogen (Low) 自判难度较高输出 [ESCALATE:...] 时升档；若当前锁定了模型家族则优先同族升档。"""
    t = get_model_tiers(force_refresh=False)
    g_go = t.get("gpt_go", model_sync.DEFAULT_TIERS["gpt_go"])
    g_deep = t.get("gpt_deep", model_sync.DEFAULT_TIERS["gpt_deep"])
    neon_h = t["neon_high"]
    carbon_h = t["carbon_high"]
    opus_h = t["claude_high"]
    sonnet_h = t.get("sonnet_high") or "Claude Sonnet 5.5 (High)"

    fb_gpt_h = RouteDecision("codex", g_go, "high", get_provider_display_tag("codex", g_go, "high"), f"兜底：{g_go}(high)")
    fb_neon_h = RouteDecision("agy", neon_h, "high", _short_tag(neon_h, "H"), f"兜底：{neon_h}")

    key = target.strip().lower()
    fam = (family_mode or "auto").strip().lower()
    if fam.startswith("custom:"):
        cprov = find_custom_provider(fam, only_enabled=True)
        if cprov is not None:
            cm = str(cprov.get("default_model") or (cprov["models"][0] if cprov.get("models") else ""))
            ctag = get_provider_display_tag(fam, cm, "high")
            return RouteDecision(fam, cm, "high", ctag, f"自定义同族升档·{cprov['name']}", _with_domestic((fb_neon_h,)))
    if fam == "gemini":
        if key in ("research_deep", "writing", "deep", "apex", "workload", "engineering", "orchestrate", "orchestra"):
            return RouteDecision("agy", neon_h, "high", _short_tag(neon_h, "H"), f"Gemini同族升档·{neon_h}", _with_domestic((fb_gpt_h,)))
        return RouteDecision("agy", carbon_h, "high", _short_tag(carbon_h, "H"), f"Gemini同族升档·{carbon_h}", _with_domestic((fb_gpt_h,)))
    if fam == "gpt":
        eff = "xhigh" if key in ("apex", "deep", "research_deep", "orchestrate", "orchestra") else "high"
        tag = get_provider_display_tag("codex", g_deep, eff)
        return RouteDecision("codex", g_deep, eff, tag, f"GPT同族升档·{g_deep}({eff})", _with_domestic((fb_neon_h,)))
    if fam == "sonnet":
        return RouteDecision("agy", sonnet_h, "high", _short_tag(sonnet_h, "H"), f"Sonnet同族升档·{sonnet_h}", _with_domestic((fb_neon_h, fb_gpt_h)))
    if fam == "claude":
        return RouteDecision("agy", opus_h, "high", _short_tag(opus_h, "H"), f"Claude同族升档·{opus_h}", _with_domestic((fb_neon_h, fb_gpt_h)))
    if fam == "orchestra" or key in ("orchestrate", "orchestra"):
        return build_orchestra_route(
            reason=f"自主升档·双脑交响推演 ({neon_h} + {g_deep})",
            tiers=t,
        )

    # AUTO 模式下优先读取配置舱自定义档位覆盖
    mapped_slot = (
        "apex"
        if key == "apex"
        else (
            "workload"
            if key in ("workload", "engineering")
            else ("research_deep" if key in ("research_deep", "writing", "deep") else "research")
        )
    )
    route = resolve_configured_slot_route(mapped_slot, f"自主升档·{mapped_slot}")
    if route is None:
        if mapped_slot == "apex":
            route = RouteDecision("agy", opus_h, "high", _short_tag(opus_h, "H"), f"自主升档·顶配王牌 {opus_h}", _with_domestic((fb_neon_h, fb_gpt_h)))
        elif mapped_slot == "workload":
            route = RouteDecision("codex", g_deep, "high", get_provider_display_tag("codex", g_deep, "high"), f"自主升档·重度工程 {g_deep}(high)", _with_domestic((fb_neon_h,)))
        elif mapped_slot == "research_deep":
            route = RouteDecision("agy", neon_h, "high", _short_tag(neon_h, "H"), f"自主升档·深度综合 {neon_h}", _with_domestic((fb_gpt_h,)))
        else:
            route = RouteDecision("agy", carbon_h, "high", _short_tag(carbon_h, "H"), f"自主升档·中坚分析 {carbon_h}", _with_domestic((fb_gpt_h,)))
    if allow_quota_shift and _is_auto_quota_session(fam, session):
        return _apply_agy_quota_shift(route, mapped_slot, session, remember_slot=True)
    return route


def can_route_native_audio(mode: str) -> bool:
    return mode in ("gemini", "claude", "sonnet") or bool(inspect_agy_status().get("logged_in"))


def _audio_route(preclassified_slot: str | None) -> RouteDecision:
    tiers = get_model_tiers(force_refresh=False)
    carbon, neon = tiers["carbon_med"], tiers["neon_high"]
    carbon_route = RouteDecision("agy", carbon, "medium", _short_tag(carbon, "M"), f"语音原生听觉·调研 {carbon}")
    neon_route = RouteDecision("agy", neon, "high", _short_tag(neon, "H"), f"语音原生听觉·重度任务 {neon}")
    if preclassified_slot in ("research_deep", "workload", "apex"):
        return RouteDecision("agy", neon, "high", neon_route.tag, neon_route.reason, (carbon_route,))
    if preclassified_slot == "research":
        return RouteDecision("agy", carbon, "medium", carbon_route.tag, carbon_route.reason, (neon_route,))

    fast_cfg = resolve_configured_slot_route("fast", "语音原生听觉极速直通")
    if fast_cfg is not None and fast_cfg.provider == "agy" and not any(
        key in (fast_cfg.model or "").lower() for key in ("claude", "opus", "sonnet")
    ):
        return fast_cfg
    fast = tiers["fast"]
    return RouteDecision("agy", fast, "low", _short_tag(fast, "L"),
                         f"语音原生听觉极速直通：{fast}", (carbon_route, neon_route))


def decide_route(
    prompt: str,
    mode: str = "auto",
    has_attachments: bool = False,
    has_audio: bool = False,
    force_deep: bool = False,
    explicit_effort: str | None = None,
    preclassified_slot: str | None = None,
    *,
    session: _QuotaShiftSession | None = None,
    has_image: bool | None = None,
    allow_quota_shift: bool = True,
    allow_unconfigured_audio: bool = False,
    selected_model: str | None = None,
) -> RouteDecision:
    """五层规范路由：日常/语音 Hydrogen 秒回 -> 调研/写作 Carbon·M/H & Neon·H -> 编码/烧Token重活 GPT-6.2 -> 仅点名/极难上 Claude。"""
    clean_prompt = _strip_system_wrapper(prompt)
    classified = preclassified_slot in ("fast", "research", "research_deep", "workload", "apex")
    req_effort = (explicit_effort or "").strip().lower() or None
    if req_effort is None and not classified:
        req_effort = extract_explicit_effort(clean_prompt)
    if req_effort not in ("low", "medium", "high", "xhigh"):
        req_effort = None

    if (mode == "auto" and req_effort != "low" and preclassified_slot in (None, "fast", "research", "workload")
            and (classified or has_audio) and _DEEP_PLANNING_RE.search(clean_prompt)):
        preclassified_slot = "research_deep"
    if has_audio and (
        allow_unconfigured_audio or get_model_tiers is not model_sync.get_model_tiers or can_route_native_audio(mode)
    ):
        return _audio_route(preclassified_slot)
    if classified:
        cap = "research" if preclassified_slot == "research_deep" else preclassified_slot
        is_deep = preclassified_slot in ("research_deep", "apex")
        if cap == "workload":
            is_deep = bool(_DEEP_RE.search(clean_prompt) or _UPGRADE_HINT_RE.search(clean_prompt)) or len(clean_prompt) >= 260
    else:
        cap, is_deep = _classify_intent(clean_prompt, has_attachments=has_attachments)
    if req_effort in ("high", "xhigh"):
        is_deep = True
    elif req_effort == "low":
        is_deep = False
    if force_deep and req_effort not in ("low", "medium"):
        is_deep = True
        if cap == "fast":
            cap = "research"
    route = _decide_non_audio_route(clean_prompt, mode, cap, is_deep, req_effort, selected_model)
    needs_vision = has_attachments if has_image is None else has_image
    if allow_quota_shift and not needs_vision and _is_auto_quota_session(mode, session):
        slot = "research_deep" if cap == "research" and is_deep else cap
        return _apply_agy_quota_shift(route, slot, session, remember_slot=True)
    return route


def _subscription_enabled(vendor):
    return bool(((get_brain_config().get("subscription_fallback") or {}).get(vendor) or {}).get("enabled"))


def _decide_non_audio_route(
    clean_prompt: str, mode: str, cap: str, is_deep: bool, req_effort: str | None,
    selected_model: str | None = None,
) -> RouteDecision:
    # A supplied tier catalog represents the caller's simulated CLI fleet.
    if mode == "auto" and get_model_tiers is model_sync.get_model_tiers:
        defaults = resolve_auto_default_slots()
        if defaults is not None:
            slot = "apex" if cap == "orchestra" else cap
            if cap == "research" and is_deep:
                slot = "research_deep"
            config = defaults.get(slot, {})
            chosen_primary_id = str((config.get("primary") or {}).get("provider_id") or "")
            fallback = defaults.get("fallback", {}).get("primary") or {}
            protected = ((chosen_primary_id == "agy" and _subscription_enabled("gemini"))
                         or (chosen_primary_id == "codex" and _subscription_enabled("openai")))
            if (not protected and fallback.get("provider_id") == "domestic" and not is_direct_provider_id(chosen_primary_id)
                    and not _is_overseas_reachable()):
                direct_backup = next((target for key in ("fallback_1", "fallback_2", "backup")
                                      if (target := config.get(key)) and is_direct_provider_id(target.get("provider_id"))
                                      and target.get("provider_id") != "domestic"), None)
                config = {"primary": direct_backup, "fallback_1": fallback} if direct_backup else defaults["fallback"]
            route = _slot_to_route(config, "AUTO·已接入渠道", append_domestic=False)
            if route is not None:
                return route
            return RouteDecision("unconfigured", None, "medium", "待接入", "请先在驾驶舱接入供应商。")

    has_dom, dom_model = _has_domestic_key()
    if mode == "domestic":
        label = domestic_model_label(dom_model)
        return RouteDecision("domestic", dom_model, "medium", label, f"手动指定国内 {label}")
    direct_mode = is_direct_provider_id(str(mode or ""))
    protected = ((mode in ("auto", "gemini") and _subscription_enabled("gemini"))
                 or (mode in ("auto", "gpt") and _subscription_enabled("openai")))
    if has_dom and not direct_mode and not protected and not _is_overseas_reachable():
        fb_slot = resolve_configured_slot_route("fallback", "未连海外代理·配置舱保底")
        if fb_slot is not None:
            return fb_slot
        label = domestic_model_label(dom_model)
        return RouteDecision("domestic", dom_model, "medium", label, f"检测到未连海外代理：秒切 {label} 接管")

    t = get_model_tiers(force_refresh=False)
    g_go = t.get("gpt_go", model_sync.DEFAULT_TIERS["gpt_go"])
    g_deep = t.get("gpt_deep", model_sync.DEFAULT_TIERS["gpt_deep"])

    fb_go_m = RouteDecision("codex", g_go, "medium", get_provider_display_tag("codex", g_go, "medium"), f"兜底：{g_go}(medium)")
    fb_go_h = RouteDecision("codex", g_go, "high", get_provider_display_tag("codex", g_go, "high"), f"兜底：{g_go}(high)")
    fb_deep_h = RouteDecision("codex", g_deep, "high", get_provider_display_tag("codex", g_deep, "high"), f"兜底：{g_deep}(high)")
    fb_carbon_m = RouteDecision("agy", t["carbon_med"], "medium", _short_tag(t["carbon_med"], "M"), f"兜底：{t['carbon_med']}")
    fb_neon_h = RouteDecision("agy", t["neon_high"], "high", _short_tag(t["neon_high"], "H"), f"兜底：{t['neon_high']}")

    # 1. 显式点名家族或自定义渠道模式
    if str(mode or "").startswith("custom:") or direct_mode:
        cprov = find_custom_provider(mode, only_enabled=True)
        if cprov is not None:
            models = cprov.get("models") or []
            chosen_m = str(cprov.get("default_model") or (models[0] if models else ""))
            if is_deep and len(models) >= 2:
                # 若模型列表含 reasoner / r1 / pro / opus 等高阶模型且触发深度意图，智能优先选用
                deep_cands = [m for m in models if any(k in m.lower() for k in ("r1", "reasoner", "opus", "pro", "max"))]
                if deep_cands:
                    chosen_m = deep_cands[0]
            eff = req_effort or ("high" if is_deep else "medium")
            tag = get_provider_display_tag(f"custom:{cprov['id']}", chosen_m, eff)
            return RouteDecision(
                f"custom:{cprov['id']}",
                chosen_m,
                eff,
                tag,
                f"指定渠道·{cprov['name']} ({chosen_m})",
                _with_domestic((fb_neon_h if is_deep else fb_carbon_m,)),
            )
    if mode in ("watergate_openai", "watergate_gemini"):
        eff = req_effort or ("high" if is_deep else "medium")
        default_m = "gemini-2.5-pro" if (mode == "watergate_gemini" and is_deep) else (
            "gemini-2.5-flash" if mode == "watergate_gemini" else ""
        )
        tag = get_provider_display_tag(mode, default_m, eff)
        return RouteDecision(mode, default_m or None, eff, tag, f"指定官方API·{mode}", _with_domestic((fb_carbon_m,)))
    if mode == "orchestra":
        return build_orchestra_route(
            reason=f"点名双脑交响推演 ({t['neon_high']} + {g_deep})",
            tiers=t,
        )
    if selected_model and mode in ("gemini", "gpt", "claude", "sonnet"):
        provider = "codex" if mode == "gpt" else "agy"
        pinned = _target_to_route_node(dict(provider_id=provider, model=selected_model,
                                           effort=req_effort, model_policy="pinned"), "会话指定")
        backup = (fb_neon_h if is_deep else fb_carbon_m) if mode == "gpt" else (fb_go_h if is_deep else fb_go_m)
        return replace(pinned, fallbacks=_with_domestic((backup,)))
    if mode == "sonnet":
        eff_s = req_effort or ("high" if is_deep else "medium")
        if eff_s == "low":
            m = t.get("sonnet_low") or "Claude Sonnet 5.5 (Low)"
            r_eff, suf = "low", "L"
        elif eff_s in ("high", "xhigh"):
            m = t.get("sonnet_high") or "Claude Sonnet 5.5 (High)"
            r_eff, suf = "high", "H"
        else:
            m = t.get("sonnet_med") or "Claude Sonnet 5.5 (Medium)"
            r_eff, suf = "medium", "M"
        return RouteDecision("agy", m, r_eff, _short_tag(m, suf), f"点名Sonnet·{m}", _with_domestic((fb_neon_h, fb_deep_h)))
    if mode == "claude":
        eff_c = req_effort or ("high" if is_deep else "medium")
        if eff_c == "low":
            m = t.get("opus_low") or t["claude_med"]
            r_eff, suf = "low", "L"
        elif eff_c in ("high", "xhigh"):
            m = t["claude_high"]
            r_eff, suf = "high", "H"
        else:
            m = t["claude_med"]
            r_eff, suf = "medium", "M"
        return RouteDecision("agy", m, r_eff, _short_tag(m, suf), f"点名Claude·{m}", _with_domestic((fb_neon_h, fb_deep_h)))
    if mode == "gemini":
        has_explicit_hydro = _explicit_gemini_tier(clean_prompt, "hydrogen")
        has_explicit_neon = _explicit_gemini_tier(clean_prompt, "neon")
        has_explicit_carbon = not has_explicit_neon and _explicit_gemini_tier(clean_prompt, "carbon")
        if req_effort is not None:
            suf = {"low": "L", "medium": "M", "high": "H", "xhigh": "XH"}[req_effort]
            if has_explicit_hydro:
                h_key = {"low": "fast", "medium": "hydrogen_med", "high": "hydrogen_high", "xhigh": "hydrogen_xhigh"}[req_effort]
                m = t.get(h_key) or t["fast"]
            elif has_explicit_neon:
                n_key = {"low": "neon_low", "medium": "neon_med", "high": "neon_high", "xhigh": "neon_xhigh"}[req_effort]
                m = t.get(n_key) or t["neon_high"]
            elif has_explicit_carbon:
                c_key = {"low": "carbon_low", "medium": "carbon_med", "high": "carbon_high", "xhigh": "carbon_high"}[req_effort]
                m = t.get(c_key) or t["carbon_med"]
            elif req_effort == "low":
                m = t["fast"]
            elif req_effort == "medium":
                m = t["carbon_med"]
            elif req_effort == "xhigh":
                m = t.get("neon_xhigh") or t["neon_high"]
            else:
                m = t["neon_high"]
            fb_g = fb_go_h if req_effort in ("high", "xhigh") else fb_go_m
            return RouteDecision("agy", m, req_effort, _short_tag(m, suf), f"Gemini·{m}", _with_domestic((fb_g,)))
        if cap == "fast" and not is_deep and not has_explicit_neon and not has_explicit_carbon:
            if not has_explicit_hydro:
                daily = resolve_configured_slot_route("fast", "Gemini·配置舱日常")
                if daily and daily.provider == "agy" and (daily.model or "").casefold().startswith("gemini "):
                    return daily
            return RouteDecision("agy", t["fast"], "low", _short_tag(t["fast"], "L"), f"Gemini·极速 {t['fast']}", _with_domestic((fb_carbon_m, fb_go_m)))
        if has_explicit_carbon and not bool(re.search(r"高一点|强一点|好一点|聪明|满血|旗舰|升档|neon", clean_prompt, re.IGNORECASE)):
            m = t["carbon_med"]
            return RouteDecision("agy", m, "medium", _short_tag(m, "M"), f"Gemini·{m}", _with_domestic((fb_go_m,)))
        m = t["neon_high"] if is_deep else t["carbon_med"]
        s = "H" if is_deep else "M"
        return RouteDecision("agy", m, "high" if is_deep else "medium", _short_tag(m, s), f"Gemini·{m}", _with_domestic((fb_go_h if is_deep else fb_go_m,)))
    if mode == "gpt":
        if req_effort in ("low", "medium", "high", "xhigh"):
            eff = req_effort
            gpt_m = g_deep if (is_deep or eff == "xhigh") else g_go
        else:
            eff = "xhigh" if is_deep else ("low" if cap == "fast" else "high")
            gpt_m = g_deep if is_deep else g_go
        tag = get_provider_display_tag("codex", gpt_m, eff)
        return RouteDecision("codex", gpt_m, eff, tag, f"点名GPT·{gpt_m}({eff})", _with_domestic((fb_neon_h if is_deep else fb_carbon_m,)))

    # 2. AUTO 五层规范分流（优先命中配置舱 6 档可视化编排，未配置时零损耗走系统默认）
    if cap == "orchestra":
        return build_orchestra_route(
            reason=f"AUTO·双脑交响推演 ({t['neon_high']} + {g_deep})",
            tiers=t,
        )

    if cap == "apex":
        ov = resolve_configured_slot_route("apex", "AUTO·配置舱王牌")
        if ov is not None:
            return ov
        m = t["claude_high"]
        return RouteDecision("agy", m, "high", _short_tag(m, "H"), f"AUTO·极难王牌 {m}", _with_domestic((fb_neon_h, fb_deep_h)))

    if cap == "workload":
        ov = resolve_configured_slot_route("workload", "AUTO·配置舱编码重活")
        if ov is not None:
            return ov
        eff = "xhigh" if is_deep else "high"
        gpt_m = g_deep if is_deep else g_go
        lbl = get_provider_display_tag("codex", gpt_m, eff)
        return RouteDecision("codex", gpt_m, eff, lbl, f"AUTO·编码/重度吞吐 {gpt_m}({eff})", _with_domestic((fb_neon_h,)))

    if cap == "research":
        if is_deep:
            ov = resolve_configured_slot_route("research_deep", "AUTO·配置舱深度写作")
            if ov is not None:
                return ov
            # 深度调研/学术撰写优先用 Neon (High) 替代 Claude，省王牌额度且推理扎实
            m = t["neon_high"]
            return RouteDecision("agy", m, "high", _short_tag(m, "H"), f"AUTO·深度调研/撰写 {m}", _with_domestic((fb_deep_h,)))
        ov = resolve_configured_slot_route("research", "AUTO·配置舱调研多模态")
        if ov is not None:
            return ov
        m = t["carbon_med"]
        return RouteDecision("agy", m, "medium", _short_tag(m, "M"), f"AUTO·调研/多模态 {m}", _with_domestic((fb_go_m,)))

    ov_fast = resolve_configured_slot_route("fast", "AUTO·配置舱日常秒回")
    if ov_fast is not None:
        return ov_fast
    # 默认极速快答：Hydrogen (Medium)
    return RouteDecision("agy", t["fast"], "medium", _short_tag(t["fast"], "M"), f"AUTO·日常极速 {t['fast']}", _with_domestic((fb_carbon_m, fb_go_m)))


_GENERIC_FOLLOWUP_RE = re.compile(
    r"^(?:然后呢|下一步(?:呢|干什么|做什么|点哪里)?|继续(?:吧|说|呢)?|再说说|我点哪里|点哪里|"
    r"还有呢|还有吗|好的|好啊|谢谢|感谢|明白|明白了|收到|嗯+|哦+|你好|您好|在吗|哈喽|"
    r"hi|hello|ok|okay|thanks|next|continue)$",
    re.IGNORECASE,
)


def _resolve_vault_index() -> tuple[Path, Path]:
    from core.paths import get_data_dir

    if VAULT_INDEX != _INIT_VAULT_INDEX:
        base = ROOT_DIR if ROOT_DIR != _INIT_ROOT_DIR else VAULT_INDEX.parent.parent.parent
        return VAULT_INDEX, base
    if ROOT_DIR != _INIT_ROOT_DIR:
        return ROOT_DIR / "memory" / "vault" / "INDEX.md", ROOT_DIR
    base = get_data_dir(auto_bootstrap=False)
    return base / "memory" / "vault" / "INDEX.md", base


def match_vault_cards(
    prompt: str,
    exclude: set[str] | None = None,
    max_cards: int = 2,
    *,
    allow_fts: bool = True,
) -> list[tuple[str, str]]:
    from core.triage_guard import extract_unpasted_text

    if max_cards <= 0:
        return []
    unpasted = extract_unpasted_text(prompt or "")
    if not unpasted.strip():
        return []

    skip = set(exclude or set())
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    vault_index, base_dir = _resolve_vault_index()

    if vault_index.exists():
        low = unpasted.lower()
        row_re = re.compile(r"^\|\s*\[([^\]]+)\]\(([^)]+)\)\s*\|\s*([^|]+?)\s*\|")
        matched: list[tuple[int, str, Path]] = []
        for line in vault_index.read_text(encoding="utf-8", errors="replace").splitlines():
            m = row_re.match(line)
            if not m:
                continue
            fname, rel_path, kw_str = m.group(1), m.group(2), m.group(3)
            if fname in skip:
                continue
            keywords = [k.strip().lower() for k in re.split(r"[、,，/\s]+", kw_str) if k.strip()]
            score = sum(1 for kw in keywords if kw in low)
            if score > 0:
                card_path = base_dir / rel_path
                if not card_path.exists():
                    card_path = vault_index.parent / fname
                if card_path.exists():
                    matched.append((score, fname, card_path))

        matched.sort(key=lambda x: x[0], reverse=True)
        for _score, fname, card_path in matched[:max_cards]:
            lines = card_path.read_text(encoding="utf-8", errors="replace").splitlines()[:65]
            result.append((fname, "\n".join(lines).strip()))
            seen.add(fname)

    # Strong INDEX.md keyword match -> never pad remaining slots with weak FTS5 hits.
    if result or not allow_fts:
        return result

    stripped = re.sub(r"[\s，,。！!？?、；;：:\"'`()（）【】\[\]~～·….-]+", "", unpasted)
    has_alnum4 = bool(re.search(r"[A-Za-z0-9]{4,}", unpasted))
    if not stripped or _GENERIC_FOLLOWUP_RE.match(stripped) or (len(stripped) <= 8 and not has_alnum4):
        return []

    try:
        from scripts.memory_index import search_memory

        fts_hits = search_memory(
            unpasted,
            scopes=("vault",),
            limit=max_cards,
            exclude_fnames=skip | seen,
        )
        for fname, content, _bm25 in fts_hits:
            if fname not in seen:
                result.append((fname, content))
                seen.add(fname)
    except Exception:
        pass

    return result


_NEW_TOPIC_NEGATION_RE = re.compile(
    r"(?:不要|别|不用|不必|千万别|先别|暂不)\s*(?:开|新建|换|重|清|忘)?\s*(?:新话题|换话题|重来|重新开始|新窗口|新对话|新会话|重置|清空|翻篇)",
    re.IGNORECASE,
)
_EN_NEW_TOPIC_BODY = (
    r"new\s+(?:topic|chat|session|window|conversation)|clean\s+slate|wipe\s+the\s+slate\s+clean|"
    r"(?:a\s+)?fresh\s+start|start\s+(?:fresh|over|anew)|change\s+(?:of|the)\s+(?:subject|topic)|"
    r"reset\s+(?:the\s+)?(?:session|chat|context)|clear\s+(?:the\s+)?(?:context|chat|history)"
)
_NEW_TOPIC_META_RE = re.compile(
    r"(?:(?:什么叫|什么是|怎么|如何|为什么|能不能|可不可以|会不会).*(?:新窗口|新会话|新话题|重来|重置))"
    r"|(?:^\s*(?:what|how|why|when|where|which|does|is|are)\b.*\b(?:" + _EN_NEW_TOPIC_BODY + r"))",
    re.IGNORECASE,
)
_NEW_TOPIC_EN_NEGATION_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|stop|not)\b.{0,24}?\b(?:" + _EN_NEW_TOPIC_BODY + r")",
    re.IGNORECASE,
)
_NEW_TOPIC_REF_RE = re.compile(
    r"^(?:这个|那个|刚才那个|上一个|上面那个)\s*(?:新话题|话题|新窗口|任务|脚本|代码)",
    re.IGNORECASE,
)
_NEW_TOPIC_SLASH_RE = re.compile(r"^/(?:new|reset|clear|fresh)(?:[\s:：,，]+(.*))?$", re.IGNORECASE | re.DOTALL)
_NEW_TOPIC_EN_RE = re.compile(
    r"^(?:(?:please|let'?s|let\s+us|can\s+we|could\s+we)\s+)*"
    r"(?:" + _EN_NEW_TOPIC_BODY + r")"
    r"(?:\s*(?:$|[:：,，.。!?！？\s]\s*(.*)))?$",
    re.IGNORECASE | re.DOTALL,
)
_PROJECT_OBJECT = r"(?:[这那一]?个)?(?:工程|项目)"


def project_switch_prefix(prefix: str, *, require_object: bool = False) -> bool:
    """Recognize an explicit scope change using the existing session-control grammar."""
    lead = switch_clauses(strip_address_prefix(prefix))[0].strip()
    lead = re.sub(_SWITCH_LEAD, "", re.sub(_EN_LEAD, "", lead, flags=re.I))
    obj = _PROJECT_OBJECT if require_object else rf"(?:{_PROJECT_OBJECT})?"
    return bool(re.fullmatch(_PERSISTENT_SWITCH_VERB_PREFIX + r"\s*" + obj, lead, re.I))


_NEW_TOPIC_ZH_RE = re.compile(
    r"^(?:(?:咱|咱们|我们)\s*)?(?:先|来|再|帮我|请|麻烦|给我|直接|\s)*"
    r"(?:"
    r"(?:新开|新建|另开|另起|重开|重启|开|换|切|转)(?:一个|个|一轮|一?下)?(?:全新的?|新的?|全新)?(?:话题|窗口|对话|会话|聊天|页|频道)"
    r"|(?:换个|换一?下|换|切个|切|来个|聊个|说个|谈个|问个|开启?个?)(?:新)?(?:话题|别的|其他的)"
    r"|(?:聊点|说点|问点|谈点)(?:别的|其他的|新的)"
    r"|(?:新话题|新窗口|新对话|新会话|新聊天|另起炉灶|翻个?篇|重新开始|重新来|从头开始|从头来|重来)"
    r"|(?:重置|清空|清掉|清理|清除|刷新)(?:一?下)?(?:当前|这个)?(?:会话|对话|窗口|上下文|聊天记录|记忆)"
    r"|(?:忘掉|忘记|忽略|别管|不管)(?:刚才|前面|上面|之前|先前)(?:说|聊|提)?的?"
    r"(?:那些|内容|对话|聊天|话题|事|话|" + _PROJECT_OBJECT + r")?"
    r"|(?:前面|刚才|上面)(?:说|聊|提)?的?(?:那些|话|内容)?(?:都|全|先)?(?:不算|作废|跳过)"
    r")"
    r"(?:\s*[吧呀呢啦哈噢了])*"
    r"(?:(?P<end>\s*[。！!~～？?]*\s*$)|(?:[:：,，。；;、\s]+|(?=(?:我想问|我问你|问一?下|帮我|麻烦|聊聊|说说|看看|查一?下|把)))(?P<rest>.*))$",
    re.IGNORECASE | re.DOTALL,
)


def parse_new_topic_intent(prompt: str) -> tuple[bool, str]:
    """识别口语化「新话题 / 重开窗口 / 翻篇」意图并剥离后续任务正文。

    返回 ``(is_reset, remainder_text)``：
    - 仅表达重开时返回 ``(True, "")``
    - 如 ``翻篇，帮我查下明早天气`` 返回 ``(True, "帮我查下明早天气")``
    - 否定句或 meta 提问返回 ``(False, "")``
    """
    clean = strip_address_prefix(_strip_system_wrapper(prompt))
    if not clean:
        return False, ""
    if (
        _NEW_TOPIC_NEGATION_RE.search(clean)
        or _NEW_TOPIC_EN_NEGATION_RE.search(clean)
        or _NEW_TOPIC_META_RE.search(clean)
        or _NEW_TOPIC_REF_RE.match(clean)
    ):
        return False, ""

    matched = False
    remainder = ""
    m_slash = _NEW_TOPIC_SLASH_RE.match(clean)
    if m_slash:
        matched = True
        remainder = (m_slash.group(1) or "").strip()
    else:
        m_en = _NEW_TOPIC_EN_RE.match(clean)
        if m_en:
            matched = True
            remainder = (m_en.group(1) or "").strip()
        else:
            m_zh = _NEW_TOPIC_ZH_RE.match(clean)
            if m_zh:
                matched = True
                remainder = (m_zh.group("rest") or "").strip()

    if not matched:
        return False, ""

    # 剥离开头残留标点或连续嵌套的“说点别的”引导词
    remainder = re.sub(r"^[,，。；;、:：\s]+", "", remainder).strip()
    if remainder:
        sub_reset, sub_rem = parse_new_topic_intent(remainder)
        if sub_reset:
            remainder = sub_rem
    return True, remainder


def format_switch_reply(
    target_mode: str,
    effort: str | None = None,
    locked_probe: RouteDecision | None = None,
    lang: str | None = None,
) -> str:
    """0 Token 切换回执（zh-CN 保持原有中文口吻，en 为英伦管家口吻）。"""
    eff_lang = _eff_lang(lang)
    en = eff_lang == "en"
    if target_mode == "auto":
        return f"Back on AUTO smart routing, {get_owner_title()}." if en else "已切回 AUTO 智能调度模式。"
    lbl = get_mode_label(target_mode, eff_lang)
    if locked_probe is not None and locked_probe.model and is_route_matching_mode(locked_probe, target_mode):
        detail = f" · {locked_probe.model}" if locked_probe.model.lower() != lbl.lower() else ""
    else:
        detail = f" · {effort.upper()}" if effort else ""
    if en:
        return f"Switched to {lbl}{detail}, {get_owner_title()}."
    return f"已锁定切换至 {lbl}{detail}（本通道后续对话持续生效；发「切回自动」恢复智能调度）。"


def format_reset_reply(lang: str | None = None) -> str:
    return f"Consider it wiped, {get_owner_title()}." if _eff_lang(lang) == "en" else "好，翻篇了。"
