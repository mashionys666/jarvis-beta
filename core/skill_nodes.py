"""Jarvis OS 12 节点声明式技能树（纯标准库 + core.*，零 app/worker 依赖）.

每个节点声明：层级、依赖、字段（环境变量名/别名）、暴露的外设工具、``configured`` 判定与 <=8s 的轻量探针。
探针铁律：只读本地 CLI 元数据、HTTP ``/models``、TCP/TLS 握手；绝不触发任何 LLM 推理或向用户聊天窗发消息。
"""

from __future__ import annotations

import imaplib
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from core import proc as jarvis_proc
from core.paths import ROOT_DIR, get_data_dir
from core.settings import (
    PROXY_CLIENT_EXE_ALIASES,
    PROXY_CLIENT_EXE_KEY,
    get_cloud_base_url,
    get_cloud_host,
    get_cloud_port,
    get_proxy_client_exe,
    get_proxy_url,
    get_setting,
    get_ssh_key_path,
    get_worker_root,
    reload_settings_if_changed,
)
from core.toolchain import cli_present, find_managed_codex_cmd, refresh_windows_path_env
from core.wecom_recipient import push_hint, valid_proxy

Probe = Callable[[str], tuple[bool, list[dict[str, Any]], str]]


@dataclass
class SkillField:
    key: str
    label: tuple[str, str]
    placeholder: str = ""
    secret: bool = False
    required: bool = True
    aliases: tuple[str, ...] = ()
    fingerprint_key: str = ""


@dataclass
class SkillNode:
    id: str
    tier: int
    title: tuple[str, str]
    summary: tuple[str, str]
    guide: tuple[tuple[str, str, str], tuple[str, str, str]]  # (zh steps, en steps)
    fields: tuple[SkillField, ...]
    configured: Callable[[], bool]
    probe: Probe
    depends_on: tuple[str, ...] = ()
    exposed_tools: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 取值与通用小工具
# ---------------------------------------------------------------------------


def val(key: str, *aliases: str) -> str:
    return get_setting([key, *aliases])


def _pick(lang: str, zh: str, en: str) -> str:
    return en if lang == "en" else zh


def _step(name: str, ok: bool, t0: float, detail: str = "") -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "ms": int((time.monotonic() - t0) * 1000), "detail": detail}


def _tcp(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _tls_handshake(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(raw, server_hostname=host):
                return True
    except (OSError, ssl.SSLError):
        return False


def _http(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
    allow_redirects: bool = True,
) -> tuple[int, Any]:
    """返回 (HTTP 状态码, JSON 或 None)；网络层失败返回 (0, None)，绝不抛出。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": "jarvis-skill-probe/1.0", **(headers or {})}
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        opener = urllib.request.urlopen if allow_redirects else urllib.request.build_opener(_NoRedirect()).open
        with opener(req, timeout=timeout) as resp:
            raw = resp.read(200_000)
            code = int(resp.status)
    except urllib.error.HTTPError as e:
        raw, code = b"", int(e.code)
    except (OSError, ValueError):
        return 0, None
    try:
        return code, json.loads(raw.decode("utf-8", errors="replace")) if raw else None
    except ValueError:
        return code, None


# ---------------------------------------------------------------------------
# core.brain：本机 CLI 订阅探测（只读元数据，绝不拉起 agy / codex 推理）
# ---------------------------------------------------------------------------


def _agy_exe_found() -> bool:
    refresh_windows_path_env()
    if shutil.which("agy"):
        return True
    home = Path.home()
    for cand in (
        home / ".gemini" / "antigravity-cli" / "bin" / ("agy.exe" if sys.platform == "win32" else "agy"),
        home / ".local" / "bin" / "agy",
    ):
        try:
            if cand.is_file():
                return True
        except OSError:
            pass
    return False


def _agy_logged_in() -> bool:
    """凭据存在且未熔断（只读 logs/.agy_auth_state.json 与凭据文件，不 spawn agy）。"""
    try:
        state = get_data_dir(auto_bootstrap=False) / "logs" / ".agy_auth_state.json"
        if state.is_file():
            data = json.loads(state.read_text(encoding="utf-8", errors="replace") or "{}")
            if isinstance(data, dict) and data.get("tripped"):
                return False
    except (OSError, ValueError):
        pass
    home = Path.home()
    appdata = os.environ.get("APPDATA", "").strip()
    cands = [home / ".gemini" / "oauth_creds.json", home / ".gemini" / "antigravity" / "credentials.json"]
    if appdata:
        cands.append(Path(appdata) / "Antigravity" / "User" / "globalStorage" / "state.vscdb")
    if any(_safe_isfile(c) for c in cands):
        return True
    if sys.platform == "win32":
        try:  # WinCred 元数据（仅布尔态）
            import ctypes

            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            pcred = ctypes.c_void_p()
            if adv.CredReadW("gemini:antigravity", 1, 0, ctypes.byref(pcred)):
                adv.CredFree(pcred)
                return True
        except (OSError, AttributeError, ValueError):
            pass
    return False


def _safe_isfile(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _codex_exe_found() -> bool:
    if not (find_managed_codex_cmd() or shutil.which("codex") or shutil.which("codex.cmd")):
        npm = os.environ.get("APPDATA", "").strip()
        if not (npm and _safe_isfile(Path(npm) / "npm" / "codex.cmd")):
            return False
    return True


def _codex_logged_in() -> bool:
    if not cli_present(_codex_exe_found):
        return False
    auth = Path.home() / ".codex" / "auth.json"
    try:
        data = json.loads(auth.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    tokens = data.get("tokens")
    return bool(data.get("OPENAI_API_KEY") or (isinstance(tokens, dict) and tokens.get("access_token")))


def detect_cli_brains() -> dict[str, bool]:
    """探测已安装且已登录的 CLI 订阅大脑 ``{"agy": bool, "codex": bool}``（零推理）。"""
    reload_settings_if_changed()
    if os.environ.get("JARVIS_DISABLE_CLI_DETECT", "").strip() == "1":
        return {"agy": False, "codex": False}
    if os.environ.get("JARVIS_ASSUME_CLEAN_CLONE", "").strip() == "1":
        return {"agy": False, "codex": False}
    return {"agy": cli_present(_agy_exe_found) and _agy_logged_in(), "codex": _codex_logged_in()}


def _cli_flags() -> dict[str, bool]:
    res = detect_cli_brains()
    if isinstance(res, dict):
        return {"agy": bool(res.get("agy")), "codex": bool(res.get("codex"))}
    return {"agy": bool(res), "codex": False}


def _brain_config_path() -> Path:
    dd = get_data_dir(auto_bootstrap=False)
    return ROOT_DIR / "app" / ".brain_config.json" if dd == ROOT_DIR else dd / "brain_config.json"


def _enabled_custom_providers() -> list[dict[str, Any]]:
    try:
        raw = json.loads(_brain_config_path().read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return []
    items = raw.get("custom_providers") if isinstance(raw, dict) else None
    out: list[dict[str, Any]] = []
    for it in items or []:
        if isinstance(it, dict) and it.get("enabled", True) and str(it.get("api_key") or "").strip():
            out.append(it)
    return out


_BRAIN_KEYS = (
    ("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY"),
    ("OPENAI_API_KEY", "OPENAI_BOUNTY_API_KEY"),
    ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    ("ANTHROPIC_API_KEY",),
)


def _brain_families() -> set[str]:
    fams: set[str] = set()
    if val("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY"):
        fams.add("domestic")
    if val("OPENAI_API_KEY", "OPENAI_BOUNTY_API_KEY"):
        fams.add("openai")
    if val("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        fams.add("gemini")
    if val("ANTHROPIC_API_KEY"):
        fams.add("anthropic")
    for it in _enabled_custom_providers():
        fams.add("custom:" + str(it.get("id") or it.get("name") or it.get("base_url") or len(fams)))
    return fams


def _brain_configured() -> bool:
    if _brain_families():
        return True
    flags = _cli_flags()
    return flags["agy"] or flags["codex"]


def _models_check(base_url: str, key: str, timeout: float = 5.0) -> tuple[bool, str]:
    url = base_url.rstrip("/") + "/models"
    code, _ = _http(url, headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    if code == 0:
        return False, "unreachable"
    return 200 <= code < 300, f"HTTP {code}"


def _probe_brain(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    flags = _cli_flags()
    cli_ok = flags["agy"] or flags["codex"]
    steps.append(
        _step("cli_login_metadata", cli_ok, t0, f"agy={flags['agy']} codex={flags['codex']}")
    )
    api_ok = False
    api_tried = False
    dom = val("DOMESTIC_API_KEY", "DEEPSEEK_API_KEY")
    if dom:
        api_tried = True
        t1 = time.monotonic()
        ok, d = _models_check(val("DOMESTIC_BASE_URL") or "https://api.deepseek.com", dom)
        steps.append(_step("domestic_models", ok, t1, d))
        api_ok = api_ok or ok
    oai = val("OPENAI_API_KEY", "OPENAI_BOUNTY_API_KEY")
    if oai and time.monotonic() - t0 < 5.0:
        api_tried = True
        t1 = time.monotonic()
        ok, d = _models_check("https://api.openai.com/v1", oai, 3.0)
        steps.append(_step("openai_models", ok, t1, d))
        api_ok = api_ok or ok
    ok_all = cli_ok or api_ok
    if ok_all:
        msg = _pick(lang, "大脑通道就绪。", "Brain channel is ready.")
    elif api_tried or _brain_configured():
        msg = _pick(lang, "已配置但探测失败，请检查登录态/API Key。", "Configured but probe failed; check sign-in or API key.")
    else:
        msg = _pick(lang, "尚未点火：请登录 CLI 订阅或填入任一 API Key。", "Not ignited: sign in to a CLI or add any API key.")
    return ok_all, steps, msg


# ---------------------------------------------------------------------------
# 各节点 configured / probe
# ---------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _wecom_gettoken(timeout: float = 4.0, *, lang="zh-CN") -> tuple[bool, str]:
    if hint := push_hint(val, lang):
        return False, hint
    cid, sec = val("WECOM_CORP_ID"), val("WECOM_SECRET")
    if not (cid and sec):
        return False, "missing credentials"
    from urllib.parse import quote

    base = (val("WECOM_PROXY_URL") or "https://qyapi.weixin.qq.com").rstrip("/")
    if not base or not valid_proxy(base):
        return False, "HTTPS required"
    headers = {}
    if urlparse(base).hostname != "qyapi.weixin.qq.com" and (token := val("JARVIS_MOBILE_TOKEN")):
        headers["X-Jarvis-Token"] = token
    url = f"{base}/cgi-bin/gettoken?corpid={quote(cid)}&corpsecret={quote(sec)}"
    code, data = _http(url, timeout=timeout, headers=headers, allow_redirects=False)
    if code == 0:
        return False, "unreachable"
    if code != 200 or not isinstance(data, dict):
        return False, f"HTTP {code}"
    token = data.get("access_token")
    ok = data.get("errcode") == 0 and isinstance(token, str) and bool(token.strip())
    return ok, "errcode=0" if ok else _pick(lang, "未取得有效凭据。", "No valid access token received.")


def _notify_configured() -> bool:
    return bool(val("PUSHPLUS_TOKEN")) or bool(val("SERVERCHAN_SENDKEY", "SENDKEY", "SCT_KEY")) or (
        bool(val("WECOM_CORP_ID")) and not push_hint(val, "en")
    )


def _probe_notify(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    oks: list[bool] = []
    hint = push_hint(val, lang)
    if hint or val("WECOM_CORP_ID"):
        t0 = time.monotonic()
        ok, d = _wecom_gettoken(4.0, lang=lang)
        steps.append(_step("wecom_gettoken", ok, t0, d))
        oks.append(ok)
    pp = val("PUSHPLUS_TOKEN")
    if pp:
        t0 = time.monotonic()
        fmt = len(pp) >= 16 and pp.isalnum()
        steps.append(_step("pushplus_token_format", fmt, t0, "ok" if fmt else "unexpected format"))
        t1 = time.monotonic()
        tls = _tls_handshake("www.pushplus.plus", 443, 3.0)
        steps.append(_step("pushplus_tls", tls, t1, "handshake ok" if tls else "unreachable"))
        oks.append(fmt and tls)
    sk = val("SERVERCHAN_SENDKEY", "SENDKEY", "SCT_KEY")
    if sk:
        t0 = time.monotonic()
        fmt = sk.upper().startswith("SCT") and len(sk) >= 12
        steps.append(_step("serverchan_key_format", fmt, t0, "ok" if fmt else "unexpected format"))
        t1 = time.monotonic()
        tls = _tls_handshake("sctapi.ftqq.com", 443, 3.0)
        steps.append(_step("serverchan_tls", tls, t1, "handshake ok" if tls else "unreachable"))
        oks.append(fmt and tls)
    ok = bool(oks) and any(oks)
    msg = _pick(lang, "通道自检通过，未发送消息。" if ok else "推送通道未通过探测。",
                "Channel check passed without sending a message." if ok else "Push channel probe failed.")
    return ok, steps, hint if hint and not ok else msg


_MAIL_HOSTS = {
    "163.com": "imap.163.com",
    "126.com": "imap.126.com",
    "qq.com": "imap.qq.com",
    "gmail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
}


def _mail_user() -> str:
    return val("MAIL_USER", "EMAIL_USER", "NETEASE_USER", "GMAIL_USER")


def _mail_pass() -> str:
    return val(
        "MAIL_PASS", "MAIL_AUTH_CODE", "EMAIL_PASS", "EMAIL_AUTH_CODE", "NETEASE_AUTH_CODE",
        "NETEASE_PASS", "GMAIL_APP_PASSWORD", "GMAIL_PASS",
    )


def _mail_host() -> str:
    host = val("MAIL_IMAP_HOST", "EMAIL_IMAP_HOST", "NETEASE_IMAP_HOST")
    if host:
        return host
    user = _mail_user()
    if "@" in user:
        return _MAIL_HOSTS.get(user.rsplit("@", 1)[1].strip().lower(), "")
    return ""


def _mail_configured() -> bool:
    return bool(_mail_user()) and bool(_mail_pass()) and bool(_mail_host())


def _probe_mail(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    host, user, pw = _mail_host(), _mail_user(), _mail_pass()
    if not (host and user and pw):
        steps.append(_step("config", False, time.monotonic(), "missing host/user/password"))
        return False, steps, _pick(lang, "邮箱信息不完整。", "Mailbox settings are incomplete.")
    box: imaplib.IMAP4_SSL | None = None
    t0 = time.monotonic()
    try:
        box = imaplib.IMAP4_SSL(host, 993, timeout=5)
        steps.append(_step("connect", True, t0, host))
        t1 = time.monotonic()
        box.login(user, pw)
        steps.append(_step("login", True, t1, "ok"))
        if host.endswith("163.com") or host.endswith("126.com"):
            try:  # RFC2971 ID（网易要求登录后先声明客户端）
                imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED"))
                box._simple_command("ID", '("name" "jarvis" "version" "1.0" "vendor" "jarvis")')
            except (imaplib.IMAP4.error, OSError, ValueError):
                pass
        t2 = time.monotonic()
        typ, _ = box.select("INBOX", readonly=True)
        steps.append(_step("select_inbox", typ == "OK", t2, str(typ)))
        ok = typ == "OK"
    except (imaplib.IMAP4.error, OSError, ssl.SSLError, ValueError) as e:
        steps.append(_step("imap", False, t0, type(e).__name__))
        ok = False
    finally:
        if box is not None:
            try:
                box.logout()
            except (imaplib.IMAP4.error, OSError, ValueError):
                pass
    return ok, steps, _pick(lang, "邮箱哨兵可登录。" if ok else "邮箱登录失败。", "Mailbox login works." if ok else "Mailbox login failed.")


def _feishu_configured() -> bool:
    return bool(val("FEISHU_APP_ID")) and bool(val("FEISHU_APP_SECRET"))


def _probe_feishu(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    t0 = time.monotonic()
    code, data = _http(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        method="POST",
        body={"app_id": val("FEISHU_APP_ID"), "app_secret": val("FEISHU_APP_SECRET")},
        timeout=5.0,
    )
    ok = isinstance(data, dict) and data.get("code") == 0
    detail = "code=0" if ok else ("unreachable" if code == 0 else f"HTTP {code}")
    return ok, [_step("tenant_access_token", ok, t0, detail)], _pick(lang, "飞书凭据有效。" if ok else "飞书凭据校验失败。", "Feishu credentials are valid." if ok else "Feishu credential check failed.")


def _net_configured() -> bool:
    return bool(get_proxy_url()) or bool(get_proxy_client_exe())


def _wininet_proxy() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            if int(winreg.QueryValueEx(k, "ProxyEnable")[0] or 0):
                return str(winreg.QueryValueEx(k, "ProxyServer")[0] or "")
    except (OSError, ValueError, ImportError):
        pass
    return ""


def _probe_net(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    found = False
    t0 = time.monotonic()
    px = get_proxy_url()
    steps.append(_step("configured_proxy", bool(px), t0, "set" if px else "none"))
    found = found or bool(px)
    t0 = time.monotonic()
    wi = _wininet_proxy()
    steps.append(_step("wininet_proxy", bool(wi), t0, "enabled" if wi else "none"))
    found = found or bool(wi)
    for port in (7890, 7897, 10808):
        t1 = time.monotonic()
        up = _tcp("127.0.0.1", port, 0.4)
        steps.append(_step(f"tcp_{port}", up, t1, "listening" if up else "closed"))
        found = found or up
    t0 = time.monotonic()
    exe = get_proxy_client_exe()
    has = bool(exe and exe.is_file())
    steps.append(_step("proxy_client_exe", has, t0, "found" if has else "none"))
    found = found or has
    return found, steps, _pick(lang, "已发现可用代理/加速通道。" if found else "未发现代理通道。", "A proxy channel was found." if found else "No proxy channel found.")


def _orchestra_configured() -> bool:
    return len(_brain_families()) >= 2


def _probe_orchestra(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    t0 = time.monotonic()
    fams = _brain_families()
    flags = _cli_flags()
    n = len(fams) + (1 if flags["agy"] else 0) + (1 if flags["codex"] and "openai" not in fams else 0)
    ok = n >= 2
    steps = [_step("model_families", ok, t0, f"count={n}")]
    return ok, steps, _pick(lang, f"可用模型家族 {n} 个。", f"{n} model families available.")


def _sync_configured() -> bool:
    if val("JARVIS_MEMORY_GIT_REMOTE", "JARVIS_SYNC_REPO") or val("MEMORY_SYNC_ENABLED") == "1":
        return True
    explicit = os.environ.get("JARVIS_ENV_FILE", "").strip()
    if explicit and not _safe_isfile(Path(explicit)):
        return False
    dd = get_data_dir(auto_bootstrap=False)
    return dd == ROOT_DIR and _safe_isfile(ROOT_DIR / ".env") and (ROOT_DIR / ".git").exists()


def _run(cmd: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str]:
    try:
        kw: dict[str, Any] = {}
        if sys.platform == "win32":
            kw["creationflags"] = 0x08000000
        p = jarvis_proc.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(cwd) if cwd else None, **kw)
        return p.returncode, (p.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _probe_sync(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    now = time.monotonic()
    summary = _pick(lang, "本机记忆工具已配置。云端授权和回执请在身份与互联中单独核对。",
                    "Local tools configured. Verify cloud consent and delivery under Identity & Peers.")
    return True, [_step("local_memory", True, now, summary)], summary


def _worker_dir() -> Path:
    return get_worker_root() or (ROOT_DIR / "worker")


def _worker_configured() -> bool:
    return bool(val("WORKER_CONTROL_TOKEN")) and _worker_dir().exists()


def _probe_worker(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    tok = val("WORKER_CONTROL_TOKEN")
    steps.append(_step("token_length", len(tok) >= 8, t0, f"len>=8: {len(tok) >= 8}"))
    t0 = time.monotonic()
    wd = _worker_dir()
    steps.append(_step("worker_dir", wd.exists(), t0, "exists" if wd.exists() else "missing"))
    t0 = time.monotonic()
    has_daemon = (wd / "daemon.py").is_file()
    steps.append(_step("daemon_py", has_daemon, t0, "found" if has_daemon else "missing"))
    t0 = time.monotonic()
    up = _tcp("127.0.0.1", 47293, 0.5)
    steps.append(_step("worker_port_47293", True, t0, "listening" if up else "not running (ok)"))
    ok = len(tok) >= 8 and wd.exists() and has_daemon
    return ok, steps, _pick(lang, "Worker 分身可调度。" if ok else "Worker 配置不完整。", "Worker is dispatchable." if ok else "Worker setup is incomplete.")


def _relay_configured() -> bool:
    return bool(get_cloud_host()) and get_ssh_key_path() is not None


def _relay_target() -> tuple[str, int]:
    host = get_cloud_host()
    port = get_cloud_port() if val("JARVIS_CLOUD_PORT") else 22
    return host, port


def _cloud_base_reachable(timeout: float = 3.0) -> tuple[bool, str]:
    base = get_cloud_base_url()
    if not base:
        return False, "no base url"
    u = urlparse(base)
    host = u.hostname or ""
    port = u.port or (443 if u.scheme == "https" else 80)
    ok = bool(host) and _tcp(host, port, timeout)
    return ok, "reachable" if ok else "unreachable"


def _probe_relay(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    key = get_ssh_key_path()
    key_ok = bool(key and _safe_isfile(key))
    steps.append(_step("ssh_key_file", key_ok, t0, "found" if key_ok else "missing"))
    host, port = _relay_target()
    t0 = time.monotonic()
    tcp_ok = bool(host) and _tcp(host, port, 3.0)
    steps.append(_step("tcp_connect", tcp_ok, t0, "reachable" if tcp_ok else "unreachable"))
    ssh_ok = True
    ssh = shutil.which("ssh")
    if key_ok and tcp_ok and ssh:
        t0 = time.monotonic()
        rc, out = _run(
            [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "-o", "StrictHostKeyChecking=accept-new",
             "-i", str(key), "-p", "22", f"root@{host}", "echo jarvis_ok"],
            4.5,
        )
        ssh_ok = rc == 0 and "jarvis_ok" in out
        steps.append(_step("ssh_echo", ssh_ok, t0, "handshake ok" if ssh_ok else "handshake failed"))
    ok = key_ok and tcp_ok and ssh_ok
    return ok, steps, _pick(lang, "云端中继畅通。" if ok else "云端中继未通过探测。", "Cloud relay is healthy." if ok else "Cloud relay probe failed.")


def _duplex_configured() -> bool:
    return (
        bool(val("WECOM_CORP_ID"))
        and bool(val("WECOM_SECRET"))
        and bool(val("WECOM_CALLBACK_TOKEN", "WECOM_TOKEN"))
        and bool(val("WECOM_ENCODING_AES_KEY", "WECOM_AES_KEY"))
    )


def _probe_duplex(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    from core import skill_registry

    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    rl = skill_registry.is_skill_lit("cloud.relay")
    steps.append(_step("cloud_relay_lit", rl, t0, "lit" if rl else "not lit"))
    t0 = time.monotonic()
    aes = val("WECOM_ENCODING_AES_KEY", "WECOM_AES_KEY")
    steps.append(_step("aes_key_length", len(aes) == 43, t0, f"len==43: {len(aes) == 43}"))
    t0 = time.monotonic()
    tk_ok, d = _wecom_gettoken(4.0, lang=lang)
    steps.append(_step("wecom_gettoken", tk_ok, t0, d))
    t0 = time.monotonic()
    rok, d2 = _cloud_base_reachable(3.0)
    if not rok:
        h, p = _relay_target()
        rok = bool(h) and _tcp(h, p, 1.0)
    steps.append(_step("relay_reachable", rok, t0, "reachable" if rok else "unreachable"))
    ok = rl and len(aes) == 43 and tk_ok and rok
    return ok, steps, _pick(lang, "微信双工链路通畅。" if ok else "微信双工未通过探测。", "WeChat duplex is healthy." if ok else "WeChat duplex probe failed.")


def _standby_key() -> str:
    return val("DOMESTIC_API_KEY", "CLOUD_STANDBY_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")


def _standby_configured() -> bool:
    return bool(_standby_key())


def _probe_standby(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    from core import skill_registry

    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    rl = skill_registry.is_skill_lit("cloud.relay")
    steps.append(_step("cloud_relay_lit", rl, t0, "lit" if rl else "not lit"))
    t0 = time.monotonic()
    rok, d = _cloud_base_reachable(3.0)
    steps.append(_step("cloud_base_reachable", rok, t0, d))
    t0 = time.monotonic()
    key = _standby_key()
    ok_api, d2 = (False, "no key")
    if key:
        ok_api, d2 = _models_check(val("DOMESTIC_BASE_URL") or "https://api.deepseek.com", key, 4.0)
    steps.append(_step("standby_models", ok_api, t0, d2))
    ok = rl and rok and ok_api
    return ok, steps, _pick(lang, "云端待命脑可用。" if ok else "云端待命脑未通过探测。", "Cloud standby brain is ready." if ok else "Cloud standby probe failed.")


def _mobile_configured() -> bool:
    return bool(val("JARVIS_MOBILE_TOKEN"))


def _probe_mobile(lang: str) -> tuple[bool, list[dict[str, Any]], str]:
    steps: list[dict[str, Any]] = []
    t0 = time.monotonic()
    tok = val("JARVIS_MOBILE_TOKEN")
    steps.append(_step("token_length", len(tok) >= 16, t0, f"len>=16: {len(tok) >= 16}"))
    t0 = time.monotonic()
    up = _tcp("127.0.0.1", 47292, 0.5)
    steps.append(_step("gateway_port_47292", True, t0, "listening" if up else "not running (ok)"))
    return len(tok) >= 16, steps, _pick(lang, "手机网关令牌有效。" if len(tok) >= 16 else "令牌过短（需 ≥16 位）。", "Mobile token is valid." if len(tok) >= 16 else "Token too short (need 16+ chars).")


# ---------------------------------------------------------------------------
# 12 节点声明
# ---------------------------------------------------------------------------


def _F(
    key: str,
    zh: str,
    en: str,
    *,
    ph: str = "",
    secret: bool = False,
    required: bool = True,
    aliases: tuple[str, ...] = (),
    fingerprint_key: str = "",
) -> SkillField:
    return SkillField(
        key=key, label=(zh, en), placeholder=ph, secret=secret, required=required,
        aliases=aliases, fingerprint_key=fingerprint_key,
    )


SKILL_NODES: tuple[SkillNode, ...] = (
    SkillNode(
        id="core.brain", tier=0,
        title=("管家激活", "Butler Activation"),
        summary=("登录 CLI 订阅或填入任一 API Key，启用智能对话。", "Sign in to a CLI subscription or paste any API key to enable chat."),
        guide=(
            (
                "使用 Antigravity 需订阅 Google AI Pro 或以上方案，并确认已开通 Antigravity（agy）CLI 权限且有可用额度。可使用 Codex 订阅登录。",
                "登录前请确认有可用的国际网络环境并遵守服务条款，也可在下方填写 DeepSeek、OpenAI 或 Gemini API Key。",
                "点击「探测」确认通道就绪。",
            ),
            (
                "Antigravity requires a Google AI Pro or higher subscription, active Antigravity (agy) CLI access, and available quota. You can also sign in with a Codex subscription.",
                "Sign in using a reachable international network environment in accordance with the service terms, or add a DeepSeek, OpenAI, or Gemini API key below.",
                "Press Probe to check the channel.",
            ),
        ),
        fields=(
            _F("DOMESTIC_API_KEY", "国内模型 API Key", "Domestic API key", ph="sk-...", secret=True, required=False, aliases=("DEEPSEEK_API_KEY",)),
            _F("DOMESTIC_BASE_URL", "国内模型 Base URL", "Domestic base URL", ph="https://api.deepseek.com", required=False),
            _F("DOMESTIC_MODEL", "国内模型名", "Domestic model", ph="deepseek-flash", required=False),
            _F("OPENAI_API_KEY", "OpenAI API Key", "OpenAI API key", ph="sk-...", secret=True, required=False, aliases=("OPENAI_BOUNTY_API_KEY",)),
            _F("GEMINI_API_KEY", "Gemini API Key", "Gemini API key", secret=True, required=False, aliases=("GOOGLE_API_KEY", "ANTHROPIC_API_KEY")),
        ),
        configured=_brain_configured, probe=_probe_brain,
    ),
    SkillNode(
        id="notify.push", tier=1,
        title=("消息推送", "Push Notifications"),
        summary=("通过 PushPlus / Server酱 / 企业微信把结果推到手机。", "Push results to your phone via PushPlus, ServerChan or WeCom."),
        guide=(
            ("任选一家：注册 PushPlus 或 Server酱，复制 Token / SendKey。", "企微需填应用凭据和通讯录中自己的成员 UserID。旧版 @all 请手动改为个人账号。", "保存后探测凭据。探测不发送消息，无法确认实际送达。"),
            ("Register for PushPlus or ServerChan and copy the token or SendKey.", "For WeCom, enter app credentials and your directory UserID. Replace legacy @all manually.", "Probe checks credentials without sending a message. Delivery is unverified."),
        ),
        fields=(
            _F("PUSHPLUS_TOKEN", "PushPlus Token", "PushPlus token", secret=True, required=False),
            _F("SERVERCHAN_SENDKEY", "Server酱 SendKey", "ServerChan SendKey", secret=True, required=False, aliases=("SENDKEY", "SCT_KEY")),
            _F("WECOM_CORP_ID", "企业微信 CorpID", "WeCom CorpID", required=False),
            _F("WECOM_AGENT_ID", "企业微信 AgentID", "WeCom AgentID", required=False),
            _F("WECOM_SECRET", "企业微信 Secret", "WeCom secret", secret=True, required=False),
            _F("WECOM_TO_USER", "企微个人收件人 UserID", "WeCom recipient UserID", required=False),
            _F("WECOM_PROXY_URL", "企微可信 HTTPS 代理（可选）", "Trusted WeCom HTTPS proxy (optional)", required=False),
        ),
        exposed_tools=("notify_wechat",), configured=_notify_configured, probe=_probe_notify,
    ),
    SkillNode(
        id="mail.sentinel", tier=1,
        title=("邮件哨兵", "Mail Sentinel"),
        summary=("只读巡检重要邮件并转为待办。", "Read-only watch over important mail, turned into to-dos."),
        guide=(
            ("在邮箱设置里开启 IMAP 并生成授权码 / 应用专用密码。", "填入邮箱地址与授权码（主流邮箱会自动推断 IMAP 主机）。", "点击「探测」验证登录。"),
            ("Enable IMAP in your mailbox and create an auth code / app password.", "Enter the address and code (IMAP host is inferred for common providers).", "Press Probe to verify the login."),
        ),
        fields=(
            _F("MAIL_IMAP_HOST", "IMAP 主机", "IMAP host", ph="imap.example.com", required=False, aliases=("EMAIL_IMAP_HOST", "NETEASE_IMAP_HOST")),
            _F("MAIL_USER", "邮箱地址", "Mailbox address", aliases=("EMAIL_USER", "NETEASE_USER", "GMAIL_USER")),
            _F("MAIL_PASS", "授权码 / 应用密码", "Auth code / app password", secret=True,
               aliases=("MAIL_AUTH_CODE", "EMAIL_PASS", "EMAIL_AUTH_CODE", "NETEASE_AUTH_CODE", "NETEASE_PASS", "GMAIL_APP_PASSWORD", "GMAIL_PASS")),
        ),
        configured=_mail_configured, probe=_probe_mail,
    ),
    SkillNode(
        id="feishu.hub", tier=1,
        title=("飞书中枢", "Feishu Hub"),
        summary=("飞书文档读写与消息/文件直发。", "Feishu docs plus direct messages and file delivery."),
        guide=(
            ("在飞书开放平台创建企业自建应用并开通文档与消息权限。", "填入 App ID 与 App Secret。", "点击「探测」获取 tenant_access_token 验证。"),
            ("Create a custom app on Feishu Open Platform with docs and messaging scopes.", "Enter the App ID and App Secret.", "Press Probe to fetch a tenant_access_token."),
        ),
        fields=(
            _F("FEISHU_APP_ID", "App ID", "App ID"),
            _F("FEISHU_APP_SECRET", "App Secret", "App secret", secret=True),
            _F("FEISHU_RECEIVE_ID", "接收人 Open ID", "Receiver open ID", required=False, aliases=("FEISHU_USER_OPEN_ID",)),
            _F("FEISHU_FOLDER_TOKEN", "云盘文件夹 Token", "Drive folder token", required=False),
        ),
        exposed_tools=("feishu_doc", "feishu_send_or_drive"), configured=_feishu_configured, probe=_probe_feishu,
    ),
    SkillNode(
        id="net.proxy", tier=1,
        title=("网络通道", "Network Proxy"),
        summary=("配置并探测本机代理。", "Configure and detect a local proxy."),
        guide=(
            ("如果本机代理已运行，点击「探测」检查配置与监听端口。", "也可以填入代理地址（如 http://127.0.0.1:7890）。", "可以填写本机代理客户端的程序路径。"),
            ("If your local proxy is running, press Probe to check its settings and listener.", "You can also enter a proxy URL (e.g. http://127.0.0.1:7890).", "You can provide the path to the local proxy client."),
        ),
        fields=(
            _F("JARVIS_PROXY_URL", "代理地址", "Proxy URL", ph="http://127.0.0.1:7890", required=False, aliases=("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")),
            _F(
                PROXY_CLIENT_EXE_KEY, "本机代理客户端路径", "Local proxy client executable",
                required=False, aliases=PROXY_CLIENT_EXE_ALIASES,
                fingerprint_key=PROXY_CLIENT_EXE_ALIASES[0],
            ),
        ),
        configured=_net_configured, probe=_probe_net,
    ),
    SkillNode(
        id="brain.orchestra", tier=1, depends_on=("core.brain",),
        title=("多脑协奏", "Brain Orchestra"),
        summary=("两个以上模型家族协同、交叉验证。", "Two or more model families cooperating and cross-checking."),
        guide=(
            ("先完成「管家激活」。", "再补充第二个模型家族的 API Key（OpenAI / Gemini / 国内模型）。", "点击「探测」确认家族数 ≥ 2。"),
            ("Complete Butler Activation first.", "Add an API key for a second model family (OpenAI / Gemini / domestic).", "Press Probe to confirm at least 2 families."),
        ),
        fields=(
            _F("OPENAI_API_KEY", "OpenAI API Key", "OpenAI API key", secret=True, required=False, aliases=("OPENAI_BOUNTY_API_KEY",)),
            _F("GEMINI_API_KEY", "Gemini API Key", "Gemini API key", secret=True, required=False, aliases=("GOOGLE_API_KEY",)),
            _F("DOMESTIC_API_KEY", "国内模型 API Key", "Domestic API key", secret=True, required=False, aliases=("DEEPSEEK_API_KEY",)),
        ),
        configured=_orchestra_configured, probe=_probe_orchestra,
    ),
    SkillNode(
        id="memory.sync", tier=1,
        title=("记忆同步", "Memory Sync"),
        summary=("整理本机记忆与变更回执。云端待机需单独授权。", "Manage local records. Cloud standby needs separate consent."),
        guide=(
            ("本机记忆可独立使用。", "在身份与互联中管理云端待机。", "以接管回执确认同步状态。"),
            ("Local records work offline.", "Manage standby under Identity & Peers.", "Check the relay receipt."),
        ),
        fields=(
            _F("MEMORY_SYNC_ENABLED", "启用本机记忆工具 (1/0)", "Enable local memory tools (1/0)", ph="1", required=False),
        ),
        exposed_tools=("memory_sync",), configured=_sync_configured, probe=_probe_sync,
    ),
    SkillNode(
        id="jarvis.worker", tier=1,
        title=("Worker 分身", "Jarvis Worker"),
        summary=("独立隔离的后台分身，承接重活与外包单。", "An isolated background twin for heavy jobs."),
        guide=(
            ("确认 worker/ 目录已就位（或指定 Worker 根目录）。", "设置 WORKER_CONTROL_TOKEN（至少 8 位）。", "点击「探测」检查目录与守护进程文件。"),
            ("Make sure the worker/ directory exists (or set a Worker root).", "Set WORKER_CONTROL_TOKEN (8+ chars).", "Press Probe to check the directory and daemon file."),
        ),
        fields=(
            _F("WORKER_CONTROL_TOKEN", "Worker 控制令牌", "Worker control token", secret=True),
            _F("JARVIS_WORKER_ROOT", "Worker 根目录", "Worker root", required=False, aliases=("JARVIS_WORKER_HOME",)),
            _F("JARVIS_SANDBOX_ROOT", "沙盒目录", "Sandbox root", required=False),
        ),
        exposed_tools=("worker_ctl",), configured=_worker_configured, probe=_probe_worker,
    ),
    SkillNode(
        id="cloud.relay", tier=2,
        title=("云端中继", "Cloud Relay"),
        summary=("通过 SSH 隧道连接你的云服务器，作为离线兜底中继。", "Connect your cloud server over an SSH tunnel as an offline relay."),
        guide=(
            ("准备一台云服务器并生成 SSH 密钥对。", "填入服务器地址、端口与私钥路径。", "点击「探测」做 SSH 握手检查。"),
            ("Prepare a cloud server and an SSH key pair.", "Enter the host, port and private key path.", "Press Probe for an SSH handshake check."),
        ),
        fields=(
            _F("JARVIS_CLOUD_HOST", "云主机地址", "Cloud host"),
            _F("JARVIS_CLOUD_PORT", "云端口", "Cloud port", ph="18443", required=False),
            _F("JARVIS_SSH_KEY_PATH", "SSH 私钥路径", "SSH key path", aliases=("JARVIS_SSH_KEY_NAME",)),
            _F("JARVIS_CLOUD_BASE_URL", "云端 Base URL", "Cloud base URL", required=False),
        ),
        configured=_relay_configured, probe=_probe_relay,
    ),
    SkillNode(
        id="wechat.duplex", tier=2, depends_on=("cloud.relay",),
        title=("微信双工", "WeChat Duplex"),
        summary=("在微信里双向对话：你发消息，管家通过云端回复。", "Two-way WeChat chat relayed through your cloud."),
        guide=(
            ("先点亮「云端中继」。", "在企业微信应用后台设置回调 Token 与 EncodingAESKey（43 位）。", "填入 CorpID / Secret 后点击「探测」。"),
            ("Light up Cloud Relay first.", "Set the callback token and 43-char EncodingAESKey in the WeCom app console.", "Enter CorpID / Secret, then press Probe."),
        ),
        fields=(
            _F("WECOM_CORP_ID", "CorpID", "CorpID"),
            _F("WECOM_AGENT_ID", "AgentID", "AgentID", required=False),
            _F("WECOM_SECRET", "应用 Secret", "App secret", secret=True),
            _F("WECOM_TO_USER", "企微个人收件人 UserID", "WeCom recipient UserID", required=False),
            _F("WECOM_CALLBACK_TOKEN", "回调 Token", "Callback token", secret=True, aliases=("WECOM_TOKEN",)),
            _F("WECOM_ENCODING_AES_KEY", "EncodingAESKey", "EncodingAESKey", secret=True, aliases=("WECOM_AES_KEY",)),
            _F("WECOM_PROXY_URL", "回调代理地址", "Callback proxy URL", required=False),
        ),
        exposed_tools=("notify_wechat",), configured=_duplex_configured, probe=_probe_duplex,
    ),
    SkillNode(
        id="cloud.standby", tier=2, depends_on=("cloud.relay",),
        title=("云端待命脑", "Cloud Standby Brain"),
        summary=("本机离线时，云端用备用 API 继续接话。", "When your PC is offline, the cloud keeps answering with a standby API."),
        guide=(
            ("先点亮「云端中继」。", "填入云端使用的备用 API Key（及可选 Base URL / 模型）。", "点击「探测」检查云端可达与 /models。"),
            ("Light up Cloud Relay first.", "Enter the standby API key for the cloud (optional base URL / model).", "Press Probe to check cloud reachability and /models."),
        ),
        fields=(
            _F("DOMESTIC_API_KEY", "待命 API Key", "Standby API key", secret=True, aliases=("CLOUD_STANDBY_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY")),
            _F("DOMESTIC_BASE_URL", "Base URL", "Base URL", required=False),
            _F("DOMESTIC_MODEL", "模型名", "Model", required=False),
        ),
        configured=_standby_configured, probe=_probe_standby,
    ),
    SkillNode(
        id="mobile.gateway", tier=2,
        title=("手机网关", "Mobile Gateway"),
        summary=("让手机通过令牌安全访问管家。", "Let your phone reach your butler securely with a token."),
        guide=(
            ("生成一串至少 16 位的随机令牌。", "填入 JARVIS_MOBILE_TOKEN（可选 ngrok 域名）。", "点击「探测」检查令牌与网关端口。"),
            ("Generate a random token of at least 16 characters.", "Enter JARVIS_MOBILE_TOKEN (optionally an ngrok domain).", "Press Probe to check the token and gateway port."),
        ),
        fields=(
            _F("JARVIS_MOBILE_TOKEN", "手机访问令牌", "Mobile access token", secret=True),
            _F("NGROK_DOMAIN", "ngrok 域名", "ngrok domain", required=False),
        ),
        configured=_mobile_configured, probe=_probe_mobile,
    ),
)
