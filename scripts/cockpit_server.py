#!/usr/bin/env python3
"""Jarvis OS — 总览桌面本机微服务端 (`127.0.0.1:47295`)、2FA 身份校验接口与模型账号管理 API.

安全与轻量设计原则：
1. 仅绑定 `127.0.0.1` 回环地址（拒绝监听非本地地址），校验 `Host`/`Origin` 与 `X-Cockpit-Req: 1`；
2. 管理密码使用随机盐单向哈希存储于 `app/.cockpit_auth.json`，恒定时间比对，连续输错 5 次自动锁定 300 秒；
3. 会话采用 32 字节随机令牌（`HttpOnly; SameSite=Strict`，30 分钟滑动过期），未解锁状态一切 `/api/config/*` 与 `/api/lineage/*` 均返回 401；
4. 所有查询响应均脱敏 API Key（`sk-****abcd`），绝不在前端源码、查询接口或黑匣子日志中暴露明文密钥；
5. 关窗自回收：前端每 15s 发送轻量心跳，关闭窗口后约 12s（或静默 180s）自动优雅退出进程。
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping
import hashlib
import hmac
import http.cookies
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.brain_config import (  # noqa: E402
    BRAIN_CONFIG_FILE,
    _find_agy_exe,
    _find_codex_cmd,
    _sanitize_custom_provider,
    _sanitize_routing_slots,
    build_routing_preset,
    fetch_provider_models,
    get_brain_config,
    get_connected_provider_ids,
    resolve_brain_config_path,
    get_masked_cockpit_state,
    is_masked_or_keep,
    read_dotenv_map,
    save_brain_config,
    scrub_secret,
    test_provider_connectivity,
    update_dotenv_vars,
)
from app.config import ENV_FILE  # noqa: E402
from app.subscription_settings import save_builtin  # noqa: E402
from core import proc as jarvis_proc
from core.arch_graph import (  # noqa: E402
    build_architecture_graph,
    list_skills_safe,
    probe_skill_safe,
    save_skill_config_safe,
)
from core.i18n import get_lang, normalize_lang, set_lang  # noqa: E402
from core.bootstrap import _instance_flags, save_icebreaker_answers, skip_onboarding
from core.updater import apply_update, check_for_updates
from core.paths import get_data_dir, installed_state_dir  # noqa: E402
from core.settings import get_cloud_host, get_ssh_key_path  # noqa: E402
from core.theme import resolve_theme
from core.user_theme import RESET_FILENAME, THEME_FILENAME
from core.upstream_radar import maybe_trigger_background_radar_check
from app.game_guard import clear_agy_auth_breaker, detect_local_proxy_url, resolve_working_proxy_env  # noqa: E402
from app.model_sync import get_model_tiers  # noqa: E402
from scripts.blackbox_trim import append_blackbox  # noqa: E402
from scripts.cockpit_cli_bootstrap import (  # noqa: E402
    CliBootstrapError, cancel_oauth_proc, install_agy, install_codex, register_oauth_proc, run_codex_oauth_login,
)
from scripts.cockpit_identity_api import handle_identity_api, lineage_status_payload, notify_hud_identity_changed, to_plain_dict
from scripts.cockpit_style_api import handle_style_api
from scripts.cockpit_lifecycle import handle_hud_action, schedule_server_restart, spawn_updated_cockpit as _spawn_updated_cockpit
from scripts.cockpit_net_probe import run_environment_and_network_probe
from scripts.cockpit_inbox_api import (
    CockpitInboxApi, _refresh_static_cockpit_html_safe, build_public_overview_payload, read_memory_tree_overview,
)

COCKPIT_HOST = "127.0.0.1"
COCKPIT_PORT = 47295
AUTH_FILE = installed_state_dir(ROOT_DIR / "app") / ".cockpit_auth.json"
ICON_FILE = ROOT_DIR / "app" / "jarvis.ico"
COOKIE_NAME = "jarvis_cockpit_sid"
PBKDF2_ITERATIONS = 260_000
SESSION_TTL_SEC = 1800.0  # 30 分钟无操作自动重锁
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_DURATION_SEC = 300.0  # 连续 5 次输错锁 5 分钟
WINDOW_CLOSE_GRACE_SEC = 12.0  # 页面关闭后等待 12s（兼容 F5 刷新重连）后退出
IDLE_SHUTDOWN_SEC = 180.0  # 3 分钟完全无心跳自动退出
MAX_BODY_BYTES = 256 * 1024
CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_CONSOLE = 0x00000010

_OAUTH_LOCK = threading.RLock()
_OAUTH_FLOWS: dict[str, dict[str, Any]] = {}


class CockpitAuthManager:
    """本机密码校验、防连续试错锁定与内存态 HttpOnly 会话管理器。"""

    def __init__(
        self,
        auth_file: Path = AUTH_FILE,
        *,
        session_ttl_sec: float = SESSION_TTL_SEC,
        max_failed_attempts: int = MAX_FAILED_ATTEMPTS,
        lockout_sec: float = LOCKOUT_DURATION_SEC,
    ) -> None:
        self.auth_file = auth_file
        self.session_ttl_sec = session_ttl_sec
        self.max_failed_attempts = max_failed_attempts
        self.lockout_sec = lockout_sec
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._failed_attempts: int = 0
        self._lockout_until_mono: float = 0.0

    def _read_record_unlocked(self) -> dict[str, Any] | None:
        if not self.auth_file.is_file():
            return None
        try:
            data = json.loads(self.auth_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("salt_b64") and data.get("dk_b64"):
                return data
        except Exception:
            pass
        return None

    def _write_password_unlocked(self, password: str) -> None:
        salt = os.urandom(16)
        it = PBKDF2_ITERATIONS
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, it)
        payload = {
            "version": 1,
            "algo": "pbkdf2_hmac_sha256",
            "iterations": it,
            "salt_b64": base64.b64encode(salt).decode("ascii"),
            "dk_b64": base64.b64encode(dk).decode("ascii"),
            "updated_at": round(time.time(), 3),
        }
        self.auth_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.auth_file.with_name(f".{self.auth_file.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.auth_file)

    def _verify_password_unlocked(self, password: str, rec: dict[str, Any]) -> bool:
        try:
            salt = base64.b64decode(str(rec["salt_b64"]))
            expected = base64.b64decode(str(rec["dk_b64"]))
            it = int(rec.get("iterations") or PBKDF2_ITERATIONS)
            cand = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, it)
            return hmac.compare_digest(cand, expected)
        except Exception:
            return False

    def is_initialized(self) -> bool:
        with self._lock:
            return self._read_record_unlocked() is not None

    def lockout_remaining_sec(self) -> int:
        with self._lock:
            rem = self._lockout_until_mono - time.monotonic()
            return max(0, int(round(rem))) if rem > 0 else 0

    def _issue_session_unlocked(self) -> str:
        now = time.monotonic()
        expired = [sid for sid, exp in self._sessions.items() if exp <= now]
        for sid in expired:
            self._sessions.pop(sid, None)
        token = secrets.token_urlsafe(32)
        self._sessions[token] = now + self.session_ttl_sec
        return token

    def check_session(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            now = time.monotonic()
            exp = self._sessions.get(token)
            if exp is None or exp <= now:
                self._sessions.pop(token, None)
                return False
            self._sessions[token] = now + self.session_ttl_sec
            return True

    def revoke_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(token, None)

    def setup_initial_password(self, password: str) -> tuple[bool, str, str]:
        """首次设置管理密码（若已初始化则禁止覆盖，返回 False）。"""
        pw = (password or "").strip()
        if len(pw) < 4:
            return False, "", "管理密码至少需要 4 位字符"
        with self._lock:
            if self._read_record_unlocked() is not None:
                return False, "", "管理密码已初始化，禁止重复重置"
            self._write_password_unlocked(pw)
            self._failed_attempts = 0
            self._lockout_until_mono = 0.0
            sid = self._issue_session_unlocked()
            return True, sid, ""

    def login(self, password: str) -> tuple[bool, str, str, int]:
        """校验密码并返回 `(ok, sid, error_msg, status_code)`。"""
        with self._lock:
            now = time.monotonic()
            if self._lockout_until_mono > now:
                rem = max(1, int(round(self._lockout_until_mono - now)))
                return False, "", f"密码连续错误次数过多，请等待 {rem} 秒后再试", 429

            rec = self._read_record_unlocked()
            if rec is None:
                return False, "", "尚未设置初始管理密码，请先完成首次设密", 400

            if not self._verify_password_unlocked(password or "", rec):
                self._failed_attempts += 1
                if self._failed_attempts >= self.max_failed_attempts:
                    self._lockout_until_mono = now + self.lockout_sec
                    self._failed_attempts = 0
                    return (
                        False,
                        "",
                        f"密码连续输错 {self.max_failed_attempts} 次，已暂时锁定 {int(self.lockout_sec)} 秒",
                        429,
                    )
                left = self.max_failed_attempts - self._failed_attempts
                return False, "", f"密码不正确（还剩 {left} 次尝试机会）", 401

            self._failed_attempts = 0
            self._lockout_until_mono = 0.0
            sid = self._issue_session_unlocked()
            return True, sid, "", 200

    def change_password(self, current_password: str, new_password: str) -> tuple[bool, str, str, int]:
        new_pw = (new_password or "").strip()
        if len(new_pw) < 4:
            return False, "", "新密码至少需要 4 位字符", 400
        ok, _old_sid, err, code = self.login(current_password)
        if not ok:
            return False, "", err, code
        with self._lock:
            self._sessions.clear()
            self._write_password_unlocked(new_pw)
            new_sid = self._issue_session_unlocked()
            return True, new_sid, "", 200


# ---------------------------------------------------------------------------
# OAuth 无黑框静默登录管理 与 云端节点 同步器
# ---------------------------------------------------------------------------
def _set_oauth_flow(
    target: str, status: str, message: str, *, ok: bool = True, installing: bool = False, auth_url: str = "",
) -> None:
    with _OAUTH_LOCK:
        prev_url = (_OAUTH_FLOWS.get(target) or {}).get("auth_url", "") if status == "running" else ""
        _OAUTH_FLOWS[target] = {
            "target": target, "status": status, "ok": ok, "message": message,
            "installing": installing, "auth_url": auth_url or prev_url, "updated_at": round(time.time(), 2),
        }


def get_oauth_flows_snapshot() -> dict[str, dict[str, Any]]:
    with _OAUTH_LOCK:
        return {k: dict(v) for k, v in _OAUTH_FLOWS.items()}


def _run_codex_login(cmd: list[str], child_env: dict[str, str]) -> None:
    def _on_url(url: str) -> None:
        _set_oauth_flow(
            "codex", "running",
            "已在 Chrome/Edge 拉起 OpenAI 授权页；若未弹出可点右侧「复制登录链接」粘到浏览器最上方地址栏打开…",
            auth_url=url,
        )

    st, msg = run_codex_oauth_login(jarvis_proc.popen, cmd, child_env, on_url=_on_url)
    if (_OAUTH_FLOWS.get("codex") or {}).get("status") == "idle":
        return
    _set_oauth_flow("codex", st, msg, ok=(st == "done"))
    if st == "done":
        notify_hud_identity_changed(action="RELOAD_CONFIG")


def _run_agy_login(cmd: list[str], child_env: dict[str, str], *, just_installed: bool = False) -> None:
    clear_agy_auth_breaker()
    popen_kwargs: dict[str, Any] = {"cwd": str(ROOT_DIR), "env": child_env}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.lpTitle = "Google 账号登录 — 授权完成后关闭此窗口即可"
        popen_kwargs.update(startupinfo=si, creationflags=CREATE_NEW_CONSOLE)

    proc = jarvis_proc.popen(cmd, visible=True, **popen_kwargs)  # Interactive Antigravity sign-in.
    register_oauth_proc("agy", proc)
    try:
        proc.wait(timeout=600.0)
    except subprocess.TimeoutExpired:
        if just_installed:
            _set_oauth_flow(
                "agy", "error", "等待登录窗口关闭超时。请完成 Google 授权并关闭窗口，再重试登录或刷新模型。", ok=False,
            )
        else:
            _set_oauth_flow("agy", "done", "登录窗口仍在运行，授权完成后点「刷新可用模型」即可同步。")
        return
    clear_agy_auth_breaker()
    get_model_tiers(force_refresh=True)
    _refresh_static_cockpit_html_safe()
    _set_oauth_flow("agy", "done", "已更新账号状态。可用模型将在后台刷新。")
    notify_hud_identity_changed(action="RELOAD_CONFIG")


def _run_oauth_worker(target: str, cmd: list[str] | None) -> None:
    from core.toolchain import refresh_windows_path_env

    def install_progress(message: str) -> None:
        _set_oauth_flow(target, "running", message, installing=True)

    try:
        child_env = dict(resolve_working_proxy_env(refresh_windows_path_env()))
        px = detect_local_proxy_url(child_env)
        if px:
            child_env["HTTP_PROXY"] = px
            child_env["HTTPS_PROXY"] = px
            child_env["NO_PROXY"] = "localhost,127.0.0.1,::1"

        if target == "codex":
            if not cmd:
                cmd = install_codex(child_env, _find_codex_cmd, install_progress)
                _set_oauth_flow("codex", "running", "Codex CLI 安装完成，已在浏览器拉起 OpenAI 账号授权，请完成网页登录…")
            _run_codex_login(cmd, child_env)
        else:
            just_installed = not cmd
            if not cmd:
                cmd = [install_agy(child_env, _find_agy_exe, install_progress)]
                _set_oauth_flow(
                    "agy", "running", "Antigravity CLI 安装完成，正在等待完成 Google 账号登录授权…"
                    "授权完成后关闭登录窗口，系统将自动同步模型。",
                )
            _run_agy_login(cmd, child_env, just_installed=just_installed)
    except CliBootstrapError as exc:
        _set_oauth_flow(target, "error", str(exc), ok=False)
    except Exception as exc:
        label = "OpenAI" if target == "codex" else "Google"
        _set_oauth_flow(target, "error", f"启动 {label} 登录失败：{exc}", ok=False)


def launch_oauth_terminal(target: str) -> dict[str, Any]:
    """静默拉起账号授权流程并在网页内反馈进度（杜绝动态生成 .ps1 黑底蓝字弹窗与生硬命令说明）。"""
    t = (target or "").strip().lower()
    if t == "refresh_models":
        tiers = get_model_tiers(force_refresh=True)
        _refresh_static_cockpit_html_safe()
        notify_hud_identity_changed(action="RELOAD_CONFIG")
        return {
            "ok": True,
            "status": "done",
            "message": "已请求后台刷新模型目录。若暂时无法连接，将保留上次可用的型号。",
            "tiers": tiers,
        }

    if t in {"cancel_codex", "cancel_agy"}:
        base = t.removeprefix("cancel_")
        _set_oauth_flow(base, "idle", "")
        cancel_oauth_proc(base)
        return {"ok": True, "target": base, "status": "idle", "message": "已取消当前登录等待，可立即重新发起。"}

    t = {"install_codex": "codex", "install_agy": "agy"}.get(t, t)
    if t not in {"codex", "agy"}:
        return {"ok": False, "error": f"暂不支持的账号类型: {target}"}

    with _OAUTH_LOCK:
        active = _OAUTH_FLOWS.get(t)
        if active and active["status"] == "running":
            return dict(active)
        if t == "codex":
            cmd = _find_codex_cmd()
            thread_name = "CockpitCodexOAuth" if cmd else "CockpitCodexBootstrap"
            progress = "正在浏览器中等待完成 OpenAI 账号授权…"
            message = "已在后台拉起浏览器登录页面，请在浏览器中选择 OpenAI 账号完成授权，页面会自动更新状态。"
            install_message = "正在准备安装 OpenAI Codex CLI，请稍候…"
        else:
            exe = _find_agy_exe()
            cmd = [exe] if exe else None
            thread_name = "CockpitAgyOAuth" if cmd else "CockpitAgyBootstrap"
            progress = "正在等待完成 Google 账号登录授权…"
            message = "已打开干净的 Google 登录窗口，按提示完成网页授权后关闭该小窗，页面将自动同步最新模型。"
            install_message = "正在尝试自动安装 Google Antigravity，请稍候…"
        installing = not cmd
        if installing:
            message = progress = install_message
        _set_oauth_flow(t, "running", progress, installing=installing)

    worker = threading.Thread(target=_run_oauth_worker, args=(t, cmd), name=thread_name, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        message = "无法启动账号设置，请重试。"
        _set_oauth_flow(t, "error", message, ok=False)
        return {"ok": False, "target": t, "status": "error", "message": message}
    return {"ok": True, "target": t, "status": "running", "installing": installing, "message": message}


def notify_hud_lang_changed(lang: str, *, timeout: float = 0.6) -> bool:
    """通过本机鉴权总线通知运行中的唤醒窗语言已切换；窗口未运行时静默返回 False。"""
    try:
        from core.ipc_bus import IpcBusClient

        client = IpcBusClient()
        new_lang = normalize_lang(lang)
    except Exception:
        return False
    attempts: tuple[tuple[str, dict[str, Any]], ...] = (
        ("hud.set_lang", {"lang": new_lang}),
        ("hud.control", {"action": "RELOAD_LANG", "lang": new_lang}),
        ("hud.control", {"action": "LANG", "lang": new_lang}),
    )
    for method, params in attempts:
        try:
            client.call(method, params, timeout=min(timeout, 0.4))
            return True
        except Exception:
            continue
    return False


def sync_domestic_to_ecs(*, env_path: Path = ENV_FILE, lang: str | None = None) -> dict[str, Any]:
    """通过 SSH 加密通道将本机 `.env` 备用 API 配置同步至云端节点并重启云端值守服务。"""
    env_map = read_dotenv_map(env_path)
    ecs_host = (get_cloud_host(env_file=env_path) or "").strip()
    if not ecs_host:
        return {
            "ok": False,
            "error": (
                "尚未配置云服务器节点，请先在总览「能力矩阵」中配置云端中继基座（JARVIS_CLOUD_HOST）后再同步。"
                if normalize_lang(lang) == "zh-CN"
                else "Cloud relay node is not configured yet. Please configure Cloud Relay (JARVIS_CLOUD_HOST) in the Capability Matrix first."
            ),
        }
    dom_key = (env_map.get("DOMESTIC_API_KEY") or "").strip()
    dom_base = (env_map.get("DOMESTIC_BASE_URL") or "https://api.deepseek.com/v1").strip()
    dom_model = (env_map.get("DOMESTIC_MODEL") or "deepseek-chat").strip()
    from core.api_catalog import resolve_model
    dom_model = resolve_model(dom_base, dom_model, dom_key)

    if not dom_key:
        return {"ok": False, "error": "本机尚未填写备用 API 密钥，请先保存后再同步云端"}

    ssh_exe = shutil.which("ssh")
    if not ssh_exe:
        return {"ok": False, "error": "本机未找到 OpenSSH 客户端 (ssh.exe)"}

    key_cand = get_ssh_key_path(env_file=env_path)
    ssh_cmd = [
        ssh_exe,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if key_cand is not None and key_cand.is_file():
        ssh_cmd.extend(["-i", str(key_cand)])
    ssh_cmd.extend(
        [
            f"root@{ecs_host}",
            "python3 -c 'import json,os,pathlib,re,subprocess,sys; "
            "u=json.loads(sys.stdin.read()); p=pathlib.Path(\"/opt/jarvis_os/.env\"); "
            "lines=p.read_text(\"utf-8\").splitlines() if p.exists() else []; "
            "seen=set(); out=[]; "
            "[((out.append(f\"{k}={u[k]}\"), seen.add(k)) if (m:=re.match(r\"^([A-Za-z_][A-Za-z0-9_]*)=.*$\",ln)) and (k:=m.group(1)) in u and k not in seen else (None if m and m.group(1) in u else out.append(ln))) for ln in lines]; "
            "[out.append(f\"{k}={v}\") for k,v in u.items() if k not in seen]; "
            "tmp=p.with_name(\".env.cockpit.tmp\"); tmp.write_text(\"\\n\".join(out)+\"\\n\",\"utf-8\"); os.replace(tmp,p); "
            "subprocess.run([\"systemctl\",\"restart\",\"jarvis-cloud.service\"],check=True); "
            "st=subprocess.check_output([\"systemctl\",\"is-active\",\"jarvis-cloud.service\"],text=True).strip(); "
            "print(\"ECS_SYNC_OK:\" + st)'",
        ]
    )
    stdin_payload = json.dumps(
        {
            "DOMESTIC_BASE_URL": dom_base,
            "DOMESTIC_API_KEY": dom_key,
            "DOMESTIC_MODEL": dom_model,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    try:
        proc = jarvis_proc.run(
            ssh_cmd,
            input=stdin_payload,
            capture_output=True,
            timeout=20.0,
            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or "ECS_SYNC_OK:" not in out:
            detail = scrub_secret(err or out or f"exit={proc.returncode}", dom_key)
            return {"ok": False, "error": f"云端同步失败：{detail[:200]}"}
        svc_state = out.split("ECS_SYNC_OK:", 1)[-1].strip()
        append_blackbox(
            "总览配置同步云端备用 API",
            f"- host: `{ecs_host}` | model: `{dom_model}` | service: `{svc_state}`",
        )
        return {
            "ok": True,
            "message": f"已同步至云端节点并更新值守服务（状态：{svc_state}）",
        }
    except Exception as exc:
        return {"ok": False, "error": scrub_secret(f"云端连接异常：{exc}", dom_key)[:220]}


# ---------------------------------------------------------------------------
# 开发者身份校验（2FA）接口桥接层（延迟导入 core.lineage，严格解锁会话门禁）
# ---------------------------------------------------------------------------
def _load_lineage_module() -> Any | None:
    try:
        from core import lineage  # type: ignore[import-not-found]

        return lineage
    except ImportError:
        return None


def handle_lineage_status() -> tuple[int, dict[str, Any]]:
    return lineage_status_payload(_load_lineage_module(), read_memory_tree_overview())


def handle_lineage_challenge() -> tuple[int, dict[str, Any]]:
    lineage = _load_lineage_module()
    if lineage is None:
        return 503, {"ok": False, "error": "身份校验模块尚未就绪"}
    fn = getattr(lineage, "issue_enrollment_challenge", None) or getattr(lineage, "issue_genesis_challenge", None)
    if not callable(fn):
        return 503, {"ok": False, "error": "挑战签发接口不可用"}
    return 200, {"ok": True, "challenge": str(fn())}


def handle_lineage_enroll(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    lineage = _load_lineage_module()
    if lineage is None:
        return 503, {"ok": False, "error": "身份校验模块尚未就绪，请稍后再试"}

    raw_cur = body.get("current_code")
    current_code = str(raw_cur).strip() if raw_cur is not None else ""
    raw_seal = body.get("auth_seal")
    auth_seal = str(raw_seal).strip() if raw_seal is not None else ""
    try:
        raw = lineage.generate_totp_enrollment(current_code=current_code, auth_seal=auth_seal)
    except (ValueError, PermissionError) as exc:
        return 400, {"ok": False, "error": str(exc) or "当前动态码校验未通过，无法更换绑定"}
    except Exception as exc:
        return 500, {"ok": False, "error": f"生成绑定二维码失败：{exc}"}

    if isinstance(raw, tuple) and len(raw) >= 2:
        return 200, {
            "ok": True,
            "qr_svg": str(raw[0] or ""),
            "secret_b32": str(raw[1] or ""),
        }

    data = to_plain_dict(raw)
    if data.get("ok") is False:
        return 400, {
            **data,
            "ok": False,
            "error": str(data.get("error") or data.get("message") or "无法生成绑定二维码，请核对当前动态码"),
        }
    qr_svg = str(data.get("qr_svg") or data.get("svg") or "")
    secret_b32 = str(data.get("secret_b32") or data.get("secret") or "")
    return 200, {
        **data,
        "ok": True,
        "qr_svg": qr_svg,
        "secret_b32": secret_b32,
    }


def handle_lineage_confirm(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    lineage = _load_lineage_module()
    if lineage is None:
        return 503, {"ok": False, "error": "身份校验模块尚未就绪，请稍后再试"}

    code = str(body.get("code") or "").strip()
    if not code:
        return 400, {"ok": False, "error": "请输入验证器显示的 6 位数字"}

    try:
        raw = lineage.confirm_totp_enrollment(code)
    except (ValueError, PermissionError) as exc:
        return 400, {"ok": False, "error": str(exc) or "6 位动态码不正确或已过期"}
    except Exception as exc:
        return 500, {"ok": False, "error": f"确认绑定异常：{exc}"}

    if isinstance(raw, bool):
        if raw:
            append_blackbox("完成 2FA 动态口令验证器绑定", "- status: `enrolled`")
            return 200, {"ok": True, "enrolled": True, "verified": True, "message": "动态口令验证器绑定成功"}
        return 400, {"ok": False, "error": "6 位动态码不正确或已过期，请核对最新数字"}

    if isinstance(raw, tuple) and len(raw) >= 1:
        ok_flag = bool(raw[0])
        msg = str(raw[1]) if len(raw) >= 2 and raw[1] else ("动态口令验证器绑定成功" if ok_flag else "动态码校验未通过")
        if ok_flag:
            append_blackbox("完成 2FA 动态口令验证器绑定", "- status: `enrolled`")
            return 200, {"ok": True, "enrolled": True, "verified": True, "message": msg}
        return 400, {"ok": False, "error": msg}

    data = to_plain_dict(raw)
    ok_flag = bool(data.get("ok", data.get("enrolled", data.get("verified", True))))
    if ok_flag:
        append_blackbox("完成 2FA 动态口令验证器绑定", "- status: `enrolled`")
        return 200, {
            **data,
            "ok": True,
            "enrolled": True,
            "verified": True,
            "message": str(data.get("message") or "动态口令验证器绑定成功"),
        }
    return 400, {
        **data,
        "ok": False,
        "error": str(data.get("error") or data.get("message") or "6 位动态码不正确或已过期"),
    }


def handle_lineage_verify(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    lineage = _load_lineage_module()
    if lineage is None:
        return 503, {"ok": False, "error": "身份校验模块尚未就绪，请稍后再试"}

    code = str(body.get("code") or "").strip()
    if not code:
        return 400, {"ok": False, "verified": False, "error": "请输入 6 位动态码"}

    try:
        raw = lineage.verify_creator_code(code)
    except (ValueError, PermissionError) as exc:
        return 400, {"ok": False, "verified": False, "error": str(exc) or "动态码校验未通过"}
    except Exception as exc:
        return 500, {"ok": False, "verified": False, "error": f"身份校验异常：{exc}"}

    if isinstance(raw, bool):
        if raw:
            return 200, {"ok": True, "verified": True, "message": "开发者身份校验通过"}
        return 400, {"ok": False, "verified": False, "error": "动态码不正确或已过期，请核对验证器上的 6 位数字"}

    if isinstance(raw, tuple) and len(raw) >= 1:
        ok_flag = bool(raw[0])
        msg = str(raw[1]) if len(raw) >= 2 and raw[1] else ("开发者身份校验通过" if ok_flag else "动态码校验未通过")
        if ok_flag:
            return 200, {"ok": True, "verified": True, "message": msg}
        return 400, {"ok": False, "verified": False, "error": msg}

    data = to_plain_dict(raw)
    ok_flag = bool(data.get("ok", data.get("verified", False)))
    if ok_flag:
        return 200, {
            **data,
            "ok": True,
            "verified": True,
            "message": str(data.get("message") or "开发者身份校验通过"),
        }
    return 400, {
        **data,
        "ok": False,
        "verified": False,
        "error": str(data.get("error") or data.get("message") or "动态码不正确或已过期"),
    }


# ---------------------------------------------------------------------------
# HTTP Server & Handler
# ---------------------------------------------------------------------------
class CockpitHttpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        auth_manager: CockpitAuthManager | None = None,
        config_path: Path | None = None,
        env_path: Path = ENV_FILE,
        enable_auto_shutdown: bool = True,
        data_dir: Path | None = None,
    ) -> None:
        host, _port = server_address
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError(f"安全红线：总览服务严禁监听非本地回环地址 ({host!r})")
        super().__init__(server_address, _CockpitRequestHandler)
        self.auth = auth_manager or CockpitAuthManager()
        self.env_path = env_path
        skill_data_dir = None
        if data_dir is not None:
            skill_data_dir = Path(data_dir)
        elif Path(env_path).resolve() != Path(ENV_FILE).resolve():
            skill_data_dir = Path(env_path).resolve().parent
        self.effective_data_dir = skill_data_dir or get_data_dir(auto_bootstrap=False)
        if config_path is not None:
            self.config_path = Path(config_path)
        elif self.effective_data_dir != ROOT_DIR:
            self.config_path = self.effective_data_dir / "brain_config.json"
        else:
            self.config_path = resolve_brain_config_path()
        self.last_ping_mono: float = time.monotonic()
        self.window_closed_mono: float | None = None
        self._shutdown_triggered = False
        self.restart_on_update = False
        self.restart_requested = False
        self.server_instance = secrets.token_hex(16)
        self.onboarding_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._html_lock = threading.Lock()
        self._html_cache: tuple[tuple, float, str] | None = None
        self.inbox_api = CockpitInboxApi(self.effective_data_dir, skill_data_dir=skill_data_dir)
        maybe_trigger_background_radar_check(data_dir=self.effective_data_dir)
        if enable_auto_shutdown:
            t = threading.Thread(target=self._auto_shutdown_loop, name="CockpitIdleWatchdog", daemon=True)
            t.start()

    def build_live_html(self, lang: str) -> str:
        from scripts.build_cockpit import build_cockpit_html

        data = self.effective_data_dir
        paths = (self.env_path, self.config_path, data / "memory" / ".agent_identity.json",
                 data / THEME_FILENAME, data / RESET_FILENAME,
                 data / "dashboard" / "TODAY.md", data / "dashboard" / "todos.md", data / ".onboarded")
        with self._html_lock:
            mtimes = []
            for path in paths:
                try:
                    mtimes.append(Path(path).stat().st_mtime_ns)
                except OSError:
                    mtimes.append(None)
            theme = resolve_theme()
            key = (lang, theme, *mtimes)
            if self._html_cache and self._html_cache[0] == key and time.monotonic() - self._html_cache[1] < 20:
                return self._html_cache[2]
            page = build_cockpit_html(live_server=True, lang=lang, theme=theme, data_dir=data,
                                      config_path=self.config_path, env_path=self.env_path)
            self._html_cache = (key, time.monotonic(), page)
            return page

    def schedule_update_restart(self) -> None:
        schedule_server_restart(self)

    def touch_activity(self, *, clear_window_closed: bool = True) -> None:
        with self._state_lock:
            self.last_ping_mono = time.monotonic()
            if clear_window_closed:
                self.window_closed_mono = None

    def mark_window_closed(self) -> None:
        with self._state_lock:
            if self.window_closed_mono is None:
                self.window_closed_mono = time.monotonic()

    def _auto_shutdown_loop(self) -> None:
        while not self._shutdown_triggered:
            time.sleep(2.0)
            now = time.monotonic()
            should_exit = False
            with self._state_lock:
                if self.window_closed_mono is not None and (now - self.window_closed_mono) >= WINDOW_CLOSE_GRACE_SEC:
                    should_exit = True
                elif (now - self.last_ping_mono) >= IDLE_SHUTDOWN_SEC:
                    should_exit = True
            if should_exit:
                self._shutdown_triggered = True
                try:
                    self.shutdown()
                except Exception:
                    pass
                break


class _CockpitRequestHandler(BaseHTTPRequestHandler):
    server: CockpitHttpServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_port
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _allowed_origins(self) -> set[str]:
        port = self.server.server_port
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _drain_small_body(self) -> None:
        if getattr(self, "_body_consumed", False) or getattr(self, "command", "") != "POST":
            return
        self._body_consumed = True
        try:
            length = int(self.headers.get("Content-Length") or "0")
            if 0 < length <= MAX_BODY_BYTES:
                self.rfile.read(length)
        except Exception:
            pass

    def _check_host_and_origin(self, *, require_csrf_header: bool = True) -> bool:
        client_ip = (self.client_address[0] or "").strip()
        if client_ip not in ("127.0.0.1", "::1"):
            self._send_json(403, {"ok": False, "error": "仅允许本机回环访问"})
            return False
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr not in self._allowed_hosts():
            self._send_json(403, {"ok": False, "error": "非法 Host 请求头"})
            return False
        origin_hdr = (self.headers.get("Origin") or "").strip().lower()
        if origin_hdr and origin_hdr not in self._allowed_origins():
            self._send_json(403, {"ok": False, "error": "非法跨源请求 (Origin mismatch)"})
            return False
        if require_csrf_header and self.headers.get("X-Cockpit-Req") != "1":
            self._send_json(403, {"ok": False, "error": "缺少安全请求头 X-Cockpit-Req"})
            return False
        return True

    def _get_session_token(self) -> str | None:
        raw_cookie = self.headers.get("Cookie")
        if not raw_cookie:
            return None
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except Exception:
            return None
        morsel = jar.get(COOKIE_NAME)
        return morsel.value if morsel else None

    def _require_unlocked(self) -> bool:
        sid = self._get_session_token()
        if not self.server.auth.check_session(sid):
            self._send_json(401, {"ok": False, "error": "会话尚未解锁或已超时，请先验证本机管理密码"})
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY_BYTES:
            self._body_consumed = True
            self._send_json(413, {"ok": False, "error": "请求体积超出上限"})
            return None
        self._body_consumed = True
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                self._send_json(400, {"ok": False, "error": "请求体必须为 JSON 对象"})
                return None
            return obj
        except Exception:
            self._send_json(400, {"ok": False, "error": "JSON 格式解析失败"})
            return None

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        set_cookie_sid: str | None = None,
        clear_cookie: bool = False,
    ) -> None:
        if status >= 400:
            self._drain_small_body()
        if self.command == "POST" and 200 <= status < 300 and self.path.partition("?")[0] not in (
            "/api/ping", "/api/window-closed", "/api/config/provider/test", "/api/config/provider/models",
        ):
            with self.server._html_lock:
                self.server._html_cache = None
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if set_cookie_sid:
            self.send_header(
                "Set-Cookie",
                f"{COOKIE_NAME}={set_cookie_sid}; HttpOnly; SameSite=Strict; Path=/",
            )
        elif clear_cookie:
            self.send_header(
                "Set-Cookie",
                f"{COOKIE_NAME}=deleted; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
            )
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html_text: str) -> None:
        body = html_text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none';",
        )
        self.end_headers()
        self.wfile.write(body)

    def _skills_snapshot(self, eff_lang: str) -> list[dict[str, Any]]:
        return list_skills_safe(
            eff_lang,
            data_dir=self.server.effective_data_dir,
            env_path=self.server.env_path,
            config_path=self.server.config_path,
        )

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if handle_style_api(self, path) or handle_identity_api(self, path) or self.server.inbox_api.handle(self, path):
            return

        if path in ("/", "/index.html"):
            if not self._check_host_and_origin(require_csrf_header=False):
                return
            self.server.touch_activity(clear_window_closed=True)
            req_lang = urllib.parse.parse_qs(parsed.query).get("lang", [""])[0].strip()
            eff_lang = normalize_lang(req_lang) if req_lang else get_lang(self.server.effective_data_dir)
            self._send_html(self.server.build_live_html(eff_lang))
            return

        if path == "/api/architecture/tasks":
            from scripts.cockpit_paths import serve_paths
            return serve_paths(self, parsed.query, resolve_theme)

        if path in ("/api/architecture", "/api/skills/list", "/api/i18n/lang"):
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            self.server.touch_activity(clear_window_closed=True)
            qs = urllib.parse.parse_qs(parsed.query)
            req_lang = (qs.get("lang") or [""])[0].strip()
            eff_lang = normalize_lang(req_lang) if req_lang else get_lang(self.server.effective_data_dir)
            if path == "/api/i18n/lang":
                self._send_json(200, {"ok": True, "lang": get_lang(self.server.effective_data_dir)})
                return
            if path == "/api/architecture":
                try:
                    graph = build_architecture_graph(
                        eff_lang,
                        data_dir=self.server.effective_data_dir,
                        config_path=self.server.config_path,
                        env_path=self.server.env_path,
                    )
                except Exception as exc:
                    traceback.print_exc()
                    graph = {"lang": eff_lang, "layers": [], "edges": [], "stats": {}, "error": f"{type(exc).__name__}: {exc}"}
                self._send_json(200, {"ok": True, "graph": graph})
                return
            skills = self._skills_snapshot(eff_lang)
            self._send_json(
                200,
                {
                    "ok": True,
                    "lang": eff_lang,
                    "skills": skills,
                    "summary": {
                        "total": len(skills),
                        "lit": sum(1 for s in skills if s.get("state") == "LIT"),
                        "brain_lit": any(s.get("id") == "core.brain" and s.get("state") == "LIT" for s in skills),
                    },
                },
            )
            return

        if path == "/favicon.ico":
            if ICON_FILE.is_file():
                try:
                    ico_bytes = ICON_FILE.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/x-icon")
                    self.send_header("Content-Length", str(len(ico_bytes)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.end_headers()
                    self.wfile.write(ico_bytes)
                    return
                except OSError:
                    pass
            self.send_response(204)
            self.end_headers()
            return

        if path == "/api/ping":
            restart_probe = parsed.query == "restart=1"
            if not self._check_host_and_origin(require_csrf_header=restart_probe):
                return
            self.server.touch_activity(clear_window_closed=True)
            payload = {"ok": True, "app": "jarvis_cockpit"}
            if restart_probe:
                payload["server_instance"] = self.server.server_instance
            self._send_json(200, payload)
            return

        if path == "/api/update/check":
            if self._check_host_and_origin(require_csrf_header=True):
                self._send_json(200, check_for_updates(ROOT_DIR))
            return

        if path == "/api/overview":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            from scripts.cockpit_activity import public_activity

            if parsed.query in {"quota=1", "activity=1"}:
                overview = build_public_overview_payload(
                    data_dir=self.server.effective_data_dir,
                    quota_only=parsed.query == "quota=1", activity_only=parsed.query == "activity=1",
                )
                if parsed.query == "activity=1":
                    overview["activity"] = public_activity(self.server.effective_data_dir)
                self._send_json(200, {"ok": True, "overview": overview})
                return
            self.server.touch_activity(clear_window_closed=True)
            overview = build_public_overview_payload(
                data_dir=self.server.effective_data_dir,
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            overview["activity"] = public_activity(self.server.effective_data_dir)
            self._send_json(200, {"ok": True, "overview": overview})
            return

        if path == "/api/auth/status":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            self.server.touch_activity(clear_window_closed=True)
            sid = self._get_session_token()
            overview = build_public_overview_payload(
                data_dir=self.server.effective_data_dir,
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "initialized": self.server.auth.is_initialized(),
                    "unlocked": self.server.auth.check_session(sid),
                    "locked_sec": self.server.auth.lockout_remaining_sec(),
                    "overview": overview,
                },
            )
            return

        if path == "/api/config/state":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            if not self._require_unlocked():
                return
            self.server.touch_activity(clear_window_closed=True)
            state = get_masked_cockpit_state(
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            mem_overview = read_memory_tree_overview()
            if mem_overview is not None:
                state["memory_tree"] = mem_overview
            state["oauth_flows"] = get_oauth_flows_snapshot()
            self._send_json(200, {"ok": True, "state": state})
            return

        if path == "/api/config/oauth/status":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            if not self._require_unlocked():
                return
            self.server.touch_activity(clear_window_closed=True)
            state = get_masked_cockpit_state(
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "flows": get_oauth_flows_snapshot(),
                    "state": state,
                },
            )
            return

        if path == "/api/lineage/status":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            if not self._require_unlocked():
                return
            self.server.touch_activity(clear_window_closed=True)
            status_code, payload = handle_lineage_status()
            self._send_json(status_code, payload)
            return

        if path == "/api/lineage/challenge":
            if not self._check_host_and_origin(require_csrf_header=True):
                return
            if not self._require_unlocked():
                return
            self.server.touch_activity(clear_window_closed=True)
            status_code, payload = handle_lineage_challenge()
            self._send_json(status_code, payload)
            return

        self._send_json(404, {"ok": False, "error": "未知接口路径"})

    def do_POST(self) -> None:
        self._body_consumed = False
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if handle_style_api(self, path) or handle_identity_api(self, path) or self.server.inbox_api.handle(self, path):
            return
        if path == "/api/window-closed":
            if not self._check_host_and_origin(require_csrf_header=False):
                return
            self._drain_small_body()
            self.server.mark_window_closed()
            self._send_json(200, {"ok": True})
            return
        if path == "/api/ping":
            if not self._check_host_and_origin(require_csrf_header=False):
                return
            self._drain_small_body()
            self.server.touch_activity(clear_window_closed=True)
            self._send_json(200, {"ok": True, "app": "jarvis_cockpit"})
            return

        if not self._check_host_and_origin(require_csrf_header=True):
            return
        self.server.touch_activity(clear_window_closed=True)

        body = self._read_json_body()
        if body is None:
            return

        if path == "/api/mcp":
            if not self._require_unlocked():
                return
            if parsed.query:
                self._send_json(400, {"ok": False, "error": "MCP 请求不接受查询参数"})
                return
            from scripts.cockpit_mcp_api import handle_mcp

            self._send_json(*handle_mcp(self.server.effective_data_dir, body))
            return

        if path in ("/api/onboarding/complete", "/api/onboarding/skip"):
            data = self.server.effective_data_dir
            with self.server.onboarding_lock:
                if _instance_flags(data)["onboarded"] and not self._require_unlocked():
                    return
                try:
                    if path.endswith("/skip"):
                        result = skip_onboarding(data_dir=data)
                    else:
                        result = save_icebreaker_answers(body, data_dir=data)
                        result["onboarding"] = dict(**_instance_flags(data), brain_lit=bool(
                            get_connected_provider_ids(config_path=self.server.config_path, env_path=self.server.env_path)))
                        if result.get("agent_name"):
                            notify_hud_identity_changed(data)
                    _refresh_static_cockpit_html_safe(self.server.config_path)
                except (OSError, ValueError) as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
            self._send_json(200, result)
            return
        if path == "/api/update/apply":
            if self.server.auth.is_initialized() and not self._require_unlocked():
                return
            result = apply_update(ROOT_DIR, expected_sha=body.get("remote_sha") or "")
            updated = result["ok"] and result.get("status") == "updated"
            if updated:
                result = {**result, "server_instance": self.server.server_instance}
            self._send_json(200 if result["ok"] else 409, result)
            if updated:
                self.server.schedule_update_restart()
            return
        if handle_hud_action(self, path, body):
            return

        # --- i18n / capability matrix endpoints ---
        if path == "/api/i18n/lang":
            new_lang = set_lang(str(body.get("lang") or ""), data_dir=self.server.effective_data_dir)
            _refresh_static_cockpit_html_safe(self.server.config_path)
            hud_notified = False
            if Path(self.server.env_path).resolve() == Path(ENV_FILE).resolve():
                hud_notified = notify_hud_lang_changed(new_lang)
            self._send_json(200, {"ok": True, "lang": new_lang, "hud_notified": hud_notified})
            return
        if path in ("/api/skills/save", "/api/skills/probe"):
            if not self._require_unlocked():
                return
            skill_id = str(body.get("skill_id") or body.get("id") or "").strip()
            raw_values = body.get("values")
            values = raw_values if isinstance(raw_values, Mapping) else {}
            eff_lang = normalize_lang(body.get("lang") or get_lang(self.server.effective_data_dir))
            status = 200
            if path == "/api/skills/save" or any(
                str(v or "").strip() and "****" not in str(v) for v in values.values()
            ):
                res = save_skill_config_safe(
                    skill_id,
                    values,
                    data_dir=self.server.effective_data_dir,
                    env_path=self.server.env_path,
                    lang=eff_lang,
                )
                status = 200 if res.get("ok", True) else 400
                if status == 200:
                    notify_hud_identity_changed(self.server.effective_data_dir, action="RELOAD_CONFIG")
            if path == "/api/skills/probe" and status == 200:
                res = probe_skill_safe(
                    skill_id,
                    eff_lang,
                    data_dir=self.server.effective_data_dir,
                    env_path=self.server.env_path,
                    config_path=self.server.config_path,
                )
            _refresh_static_cockpit_html_safe(self.server.config_path)
            payload = {**res, "ok": bool(res.get("ok", True) if path == "/api/skills/save" else res.get("ok"))}
            payload["skills"] = self._skills_snapshot(eff_lang)
            self._send_json(status, payload)
            return

        # --- Auth endpoints ---
        if path == "/api/auth/setup":
            ok, sid, err = self.server.auth.setup_initial_password(str(body.get("password") or ""))
            if not ok:
                self._send_json(403 if "已初始化" in err else 400, {"ok": False, "error": err})
                return
            append_blackbox("总览配置舱首次设置管理密码", "- status: `initialized`")
            self._send_json(200, {"ok": True, "initialized": True, "unlocked": True}, set_cookie_sid=sid)
            return
        if path == "/api/auth/login":
            ok, sid, err, code = self.server.auth.login(str(body.get("password") or ""))
            if not ok:
                self._send_json(code, {"ok": False, "error": err, "locked_sec": self.server.auth.lockout_remaining_sec()})
                return
            self._send_json(200, {"ok": True, "unlocked": True}, set_cookie_sid=sid)
            return
        if path == "/api/auth/logout":
            self.server.auth.revoke_session(self._get_session_token())
            self._send_json(200, {"ok": True, "unlocked": False}, clear_cookie=True)
            return
        if path == "/api/auth/change-password":
            ok, sid, err, code = self.server.auth.change_password(
                str(body.get("current_password") or ""),
                str(body.get("new_password") or ""),
            )
            if not ok:
                self._send_json(code, {"ok": False, "error": err})
                return
            append_blackbox("总览配置舱修改管理密码", "- status: `password_rotated`")
            self._send_json(200, {"ok": True, "message": "管理密码已更新"}, set_cookie_sid=sid)
            return

        # --- Lineage 2FA endpoints (strictly require unlocked session) ---
        if path.startswith("/api/lineage/"):
            if not self._require_unlocked():
                return
            if path == "/api/lineage/challenge":
                st, payload = handle_lineage_challenge()
                self._send_json(st, payload)
                return
            if path == "/api/lineage/enroll":
                st, payload = handle_lineage_enroll(body)
                self._send_json(st, payload)
                return
            if path == "/api/lineage/confirm":
                st, payload = handle_lineage_confirm(body)
                self._send_json(st, payload)
                return
            if path == "/api/lineage/verify":
                st, payload = handle_lineage_verify(body)
                self._send_json(st, payload)
                return
            self._send_json(404, {"ok": False, "error": "未知校验接口"})
            return

        if path != "/api/providers/save" and not path.startswith("/api/config/"):
            self._send_json(404, {"ok": False, "error": "未知接口路径"})
            return

        if not (path == "/api/config/net-probe" and not self.server.auth.is_initialized()
                and _instance_flags(self.server.effective_data_dir)["needs_onboarding"]) and not self._require_unlocked():
            return
        if path == "/api/config/ledger":
            from app.personal_ledger import cockpit
            self._send_json(*cockpit(self.server.effective_data_dir, body))
            return
        if path == "/api/config/subscription-fallback":
            from app.subscription_settings import cockpit
            return self._send_json(*cockpit(self.server.config_path, self.server.env_path, body))
        if path == "/api/config/save":
            if "routing_slots" in body or "preset" in body:
                self._handle_routing_save(body)
            else:
                self._handle_provider_save(body)
            return
        if path in ("/api/config/provider/save", "/api/providers/save"):
            self._handle_provider_save(body)
            return
        if path == "/api/config/net-probe":
            res = run_environment_and_network_probe(target=body.get("target", "all"), env_path=self.server.env_path,
                                                    config_path=self.server.config_path, data_dir=self.server.effective_data_dir)
            self._send_json(200 if res["ok"] else 400, res)
            return
        if path == "/api/config/provider/test":
            res = test_provider_connectivity(body, model=str(body.get("model") or "").strip() or None,
                                             config_path=self.server.config_path, env_path=self.server.env_path)
            self._send_json(200, res)
            return
        if path == "/api/config/provider/models":
            res = fetch_provider_models(body, config_path=self.server.config_path, env_path=self.server.env_path)
            self._send_json(200, res)
            return
        if path == "/api/config/routing/save":
            self._handle_routing_save(body)
            return
        if path == "/api/config/oauth/launch":
            res = launch_oauth_terminal(str(body.get("target") or ""))
            if res.get("installing"):
                self._send_json(200, res)
                return
            state = get_masked_cockpit_state(
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            state["oauth_flows"] = get_oauth_flows_snapshot()
            self._send_json(200 if res.get("ok") else 400, {**res, "state": state})
            return
        if path == "/api/config/sync-ecs":
            res = sync_domestic_to_ecs(
                env_path=self.server.env_path,
                lang=get_lang(self.server.effective_data_dir),
            )
            self._send_json(200 if res.get("ok") else 400, res)
            return

        self._send_json(404, {"ok": False, "error": "未知配置接口"})

    def _handle_provider_save(self, body: dict[str, Any]) -> None:
        saved_ref = None
        from app.provider_center import check_save
        if error := check_save(body, self.server.config_path, self.server.env_path):
            return self._send_json(400, {"ok": False, "error": error})
        action = str(body.get("action") or "upsert_custom").strip().lower()
        cfg = get_brain_config(self.server.config_path)
        cfg.pop("subscription_fallback", None)  # Do not reinstate a concurrently revoked policy.

        if action == "save_builtin":
            pid = str(body.get("id") or body.get("provider_id") or "").strip()
            env_updates: dict[str, str | None] = {}
            ov_map = dict(cfg.get("builtin_overrides") or {})

            if pid == "domestic":
                base_url = str(body.get("base_url") or "https://api.deepseek.com/v1").strip().rstrip("/")
                def_model = str(body.get("default_model") or "deepseek-chat").strip() or "deepseek-chat"
                from core.api_catalog import resolve_model
                def_model = resolve_model(base_url, def_model)
                env_updates["DOMESTIC_BASE_URL"] = base_url
                env_updates["DOMESTIC_MODEL"] = def_model
                raw_key = body.get("api_key")
                if bool(body.get("clear_key")):
                    env_updates["DOMESTIC_API_KEY"] = ""
                elif raw_key is not None and str(raw_key).strip() and not is_masked_or_keep(str(raw_key)):
                    env_updates["DOMESTIC_API_KEY"] = str(raw_key).strip()
                update_dotenv_vars(
                    env_updates,
                    env_path=self.server.env_path,
                    update_environ=(self.server.env_path == ENV_FILE),
                )
                append_blackbox("配置舱更新备用 API", f"- base_url: `{base_url}` | model: `{def_model}`")

            elif pid == "watergate_openai":
                base_url = str(body.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
                cap = max(0.5, float(body.get("monthly_cap_usd") or 12.0))
                go_m = str(body.get("go_model") or "").strip()
                deep_m = str(body.get("deep_model") or "").strip()
                env_updates["OPENAI_MONTHLY_BUDGET_USD"] = f"{cap:.2f}"
                if go_m:
                    env_updates["OPENAI_API_GO_MODEL"] = go_m
                if deep_m:
                    env_updates["OPENAI_API_DEEP_MODEL"] = deep_m
                env_updates["OPENAI_BASE_URL"] = base_url
                raw_key = body.get("api_key")
                if bool(body.get("clear_key")):
                    env_updates["OPENAI_API_KEY"] = ""
                elif raw_key is not None and str(raw_key).strip() and not is_masked_or_keep(str(raw_key)):
                    env_updates["OPENAI_API_KEY"] = str(raw_key).strip()
                update_dotenv_vars(
                    env_updates,
                    env_path=self.server.env_path,
                    update_environ=(self.server.env_path == ENV_FILE),
                )
                prev_ov = dict(ov_map.get("watergate_openai") or {})
                prev_ov["base_url"] = base_url
                if isinstance(body.get("models"), list):
                    prev_ov["models"] = [str(x).strip() for x in body["models"] if str(x).strip()]
                ov_map["watergate_openai"] = prev_ov
                cfg["builtin_overrides"] = ov_map
                save_builtin(cfg, "openai", self.server.config_path, self.server.env_path)
                append_blackbox("配置舱更新 OpenAI 备用接口", f"- base_url: `{base_url}` | cap: `${cap:.2f}`")

            elif pid == "watergate_gemini":
                base_url = str(body.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").strip().rstrip("/")
                cap = max(0.5, float(body.get("monthly_cap_usd") or 28.0))
                env_updates["GEMINI_MONTHLY_BUDGET_USD"] = f"{cap:.2f}"
                raw_key = body.get("api_key")
                if bool(body.get("clear_key")):
                    env_updates["GEMINI_API_KEY"] = ""
                elif raw_key is not None and str(raw_key).strip() and not is_masked_or_keep(str(raw_key)):
                    env_updates["GEMINI_API_KEY"] = str(raw_key).strip()
                update_dotenv_vars(
                    env_updates,
                    env_path=self.server.env_path,
                    update_environ=(self.server.env_path == ENV_FILE),
                )
                prev_ov = dict(ov_map.get("watergate_gemini") or {})
                prev_ov["base_url"] = base_url
                if isinstance(body.get("models"), list):
                    prev_ov["models"] = [str(x).strip() for x in body["models"] if str(x).strip()]
                ov_map["watergate_gemini"] = prev_ov
                cfg["builtin_overrides"] = ov_map
                save_builtin(cfg, "gemini", self.server.config_path, self.server.env_path)
                append_blackbox("配置舱更新 Gemini 备用接口", f"- cap: `${cap:.2f}`")
            else:
                self._send_json(400, {"ok": False, "error": f"未知的内置渠道: {pid}"})
                return

        elif action == "delete_custom":
            target_id = str(body.get("id") or "").strip().lower()
            customs = [c for c in cfg.get("custom_providers", []) if c["id"].lower() != target_id]
            cfg["custom_providers"] = customs
            save_brain_config(cfg, config_path=self.server.config_path)
            append_blackbox("配置舱删除自定义 API 渠道", f"- id: `{target_id}`")

        elif action == "toggle_custom":
            target_id = str(body.get("id") or "").strip().lower()
            enabled_val = bool(body.get("enabled", True))
            customs = list(cfg.get("custom_providers", []))
            for item in customs:
                if item["id"].lower() == target_id:
                    item["enabled"] = enabled_val
                    break
            cfg["custom_providers"] = customs
            save_brain_config(cfg, config_path=self.server.config_path)

        else:
            customs = list(cfg.get("custom_providers", []))
            req_id = str(body.get("id") or "").strip()
            existing_idx = next(
                (i for i, c in enumerate(customs) if req_id and c["id"].lower() == req_id.lower()),
                None,
            )
            existing_key = str(customs[existing_idx].get("api_key") or "") if existing_idx is not None else ""
            sanitized = _sanitize_custom_provider(body, existing_key=existing_key)
            saved_ref = "custom:" + sanitized["id"]
            if existing_idx is None:
                existing_idx = next(
                    (i for i, c in enumerate(customs) if c["id"].lower() == sanitized["id"].lower()),
                    None,
                )
                if existing_idx is not None and not sanitized["api_key"] and not body.get("clear_key"):
                    sanitized["api_key"] = str(customs[existing_idx].get("api_key") or "")

            if existing_idx is not None:
                customs[existing_idx] = sanitized
            else:
                customs.append(sanitized)
            cfg["custom_providers"] = customs
            save_brain_config(cfg, config_path=self.server.config_path)
            append_blackbox(
                "配置舱保存自定义 API 渠道",
                f"- id: `{sanitized['id']}` | name: `{sanitized['name']}` | protocol: `{sanitized['protocol']}` | models: `{len(sanitized['models'])}`",
            )

        _refresh_static_cockpit_html_safe(self.server.config_path)
        state = get_masked_cockpit_state(config_path=self.server.config_path, env_path=self.server.env_path)
        notify_hud_identity_changed(self.server.effective_data_dir, action="RELOAD_CONFIG")
        self._send_json(200, {"ok": True, "message": "已保存生效", "state": state, "saved_ref": saved_ref})

    def _handle_routing_save(self, body: dict[str, Any]) -> None:
        cfg = get_brain_config(self.server.config_path)
        cfg.pop("subscription_fallback", None)
        preset = str(body.get("preset") or "").strip()
        if preset:
            slots = build_routing_preset(
                preset,
                config_path=self.server.config_path,
                env_path=self.server.env_path,
            )
            cfg["active_preset"] = "system_default" if preset in ("system_default", "reset") else preset
            cfg["routing_slots"] = slots
            append_blackbox("配置舱切换模型分配预设", f"- preset: `{cfg['active_preset']}`")
        else:
            raw_slots = body.get("routing_slots")
            cfg["routing_slots"] = _sanitize_routing_slots(raw_slots)
            cfg["active_preset"] = str(body.get("active_preset") or "custom")
            append_blackbox("配置舱保存自定义模型分配", f"- configured_slots: `{list(cfg['routing_slots'].keys())}`")

        save_brain_config(cfg, config_path=self.server.config_path)
        _refresh_static_cockpit_html_safe(self.server.config_path)
        state = get_masked_cockpit_state(config_path=self.server.config_path, env_path=self.server.env_path)
        notify_hud_identity_changed(self.server.effective_data_dir, action="RELOAD_CONFIG")
        self._send_json(200, {"ok": True, "message": "模型分配已保存，下一句对话立即生效！", "state": state})

# ---------------------------------------------------------------------------
# 单实例智能探测与桌面窗口启动桥接
# ---------------------------------------------------------------------------
def is_cockpit_server_alive(port: int = COCKPIT_PORT, timeout: float = 0.45) -> bool:
    url = f"http://{COCKPIT_HOST}:{port}/api/ping"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="POST", data=b"{}")
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(1024).decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("app") == "jarvis_cockpit"
    except Exception:
        return False


def open_browser_app_window(url: str) -> None:
    """统一通过 `app.cockpit_window.open_cockpit` 拉起原生窗口或独立无地址栏应用窗口。"""
    from app.cockpit_window import open_cockpit

    clean_url = (url or f"http://{COCKPIT_HOST}:{COCKPIT_PORT}").rstrip("/")
    open_cockpit(url=clean_url, ensure_server=False)


def ensure_background_server_and_open(port: int = COCKPIT_PORT) -> str:
    """供桌面唤醒窗调用：确保本机总览服务在线，并以独立桌面窗口打开。"""
    from app.cockpit_window import open_cockpit

    res = open_cockpit(port=port, ensure_server=True)
    return str(res.get("url") or f"http://{COCKPIT_HOST}:{port}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis 总览本机微服务端与配置中心")
    parser.add_argument("--open", action="store_true", help="启动或复用本机服务并打开独立桌面总览窗口")
    parser.add_argument("--serve-only", action="store_true", help="仅后台启动微服务端（不主动弹窗）")
    parser.add_argument("--port", type=int, default=COCKPIT_PORT, help="监听端口（默认 47295）")
    args = parser.parse_args()

    port = args.port
    url = f"http://{COCKPIT_HOST}:{port}"
    should_open = args.open and not args.serve_only
    if is_cockpit_server_alive(port, timeout=0.05):
        if should_open:
            open_browser_app_window(url)
        return 0
    try:
        srv = CockpitHttpServer((COCKPIT_HOST, port), enable_auto_shutdown=True)
    except OSError:
        if should_open and is_cockpit_server_alive(port):
            open_browser_app_window(url)
        return 0
    if should_open:
        window_url = f"http://{COCKPIT_HOST}:{srv.server_port}"
        threading.Thread(target=open_browser_app_window, args=(window_url,), daemon=True).start()
    threading.Thread(target=_refresh_static_cockpit_html_safe, name="CockpitStaticRefresh", daemon=True).start()
    srv.restart_on_update = True
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    if srv.restart_requested:
        _spawn_updated_cockpit(srv.server_port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
