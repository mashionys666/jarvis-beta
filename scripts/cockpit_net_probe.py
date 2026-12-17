"""Read-only environment and connectivity diagnostics for the local Cockpit."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

from app.brain_config import (
    _normalize_anthropic_models_url,
    _normalize_gemini_models_url,
    _normalize_openai_models_url,
    _resolve_api_credentials_for_spec,
    get_brain_config,
    read_dotenv_map,
    should_use_proxy,
)
from app.config import ENV_FILE
from app.game_guard import detect_local_proxy_url, win_subprocess_kwargs
from core import proc as jarvis_proc
from core.paths import find_python_cli
from core.peer_settings import get_relay_settings
from core.toolchain import _find_managed_node_tool, find_git_exe, get_managed_toolchain_dir

_TIMEOUT = 4
_MAX_MODELS_BYTES = 1024 * 1024
_TARGETS = {"all", "local", "oauth", "openai", "google", "api", "peer"}
_OAUTH = {
    "openai": ("OpenAI 登录", "https://auth.openai.com/"),
    "google": ("Google 登录", "https://accounts.google.com/"),
}
_AUTH_UNREACHABLE = "当前网络无法访问官方登录服务，请先开启可用的国际网络环境，或直接选择下方 DeepSeek 等国内 API Key 免配置直连"
_CLOCK_HINT = "请在系统日期和时间设置中启用自动同步，并校准中继服务器时钟。"
_TRANSPORT_ERRORS = (OSError, ValueError, http.client.HTTPException)


def _check(check_id, label, status, message, steps=(), **details):
    return dict(id=check_id, label=label, status=status, message=message, steps=list(steps), **details)


def _tool_check(check_id, label, executable, missing_hint):
    if executable:
        args = [executable]
        if check_id == "python" and Path(executable).stem.lower() == "py":
            args.append("-3")
        try:
            proc = jarvis_proc.run(
                [*args, "--version"], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=_TIMEOUT, check=True, **win_subprocess_kwargs(),
            )
            if version := re.search(r"\b\d+(?:\.\d+){1,3}\b", proc.stdout + proc.stderr):
                if check_id == "python" and tuple(map(int, version[0].split(".")[:2])) < (3, 10):
                    return _check(check_id, label, "warn", f"当前版本为 {version[0]}", [missing_hint], version=version[0])
                return _check(check_id, label, "ok", f"已就绪 · {version[0]}", version=version[0])
        except (OSError, subprocess.SubprocessError):
            pass
    return _check(check_id, label, "warn", "当前不可用", [missing_hint])


def _local_checks(data_dir, proxy_url):
    node_exe = "node.exe" if os.name == "nt" else "node"
    managed_node = _find_managed_node_tool(node_exe, data_dir)
    managed_dir = os.path.normcase(os.path.abspath(get_managed_toolchain_dir(data_dir) / "node"))
    system_path = os.pathsep.join(
        item for item in os.get_exec_path()
        if os.path.normcase(os.path.abspath(item.strip('"'))) != managed_dir
    )
    system_node = shutil.which(node_exe, path=system_path)
    checks = [
        _tool_check("python", "Python", find_python_cli(), "安装 Python 3.10 或更高版本，或修复 Jarvis 使用的 Python，随后重试。"),
        _tool_check("node_managed", "Jarvis 管理的 Node.js", managed_node, "如需使用托管 Node.js，请在账号设置中运行 Codex 安装。"),
        _tool_check("node_system", "系统 Node.js", system_node, "如需使用系统 Node.js，请安装 Node.js 并重新打开 Jarvis。"),
        _tool_check("git", "Git", find_git_exe(data_dir), "安装 Git 并重新打开 Jarvis。"),
    ]
    checks.append(_check(
        "proxy", "本机代理", "ok" if proxy_url else "skipped",
        "已检测到代理配置" if proxy_url else "未检测到，使用直连",
    ))
    return checks


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_probe(url, *, method="GET", proxy_url=None, headers=None, read_json=False, data=None):
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else {}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirect())
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(request, timeout=_TIMEOUT) as response:
            payload = None
            if read_json:
                content = response.read(_MAX_MODELS_BYTES + 1)
                if len(content) <= _MAX_MODELS_BYTES:
                    try:
                        payload = json.loads(content)
                    except ValueError:
                        pass
            return response.status, response.headers.get("Date"), payload
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.headers.get("Date") if error.headers else None, None


def _oauth_check(check_id, proxy_url):
    label, url = _OAUTH[check_id]
    for route in (proxy_url, None) if proxy_url else (None,):
        try:
            status, _, _ = _http_probe(url, method="HEAD", proxy_url=route)
            if status in (405, 501):
                status, _, _ = _http_probe(url, proxy_url=route)
            if 200 <= status < 500 and status != 407:
                return _check(check_id, label, "ok", "已连通国际网络环境", http_status=status)
        except _TRANSPORT_ERRORS:
            continue
    return _check(
        check_id, label, "fail", _AUTH_UNREACHABLE,
        ["确认本机能在浏览器中打开官方登录页面，然后重新检测。", "也可以通过下方 API Key 录入接入 DeepSeek。"],
    )


def _api_requests(config_path, env_path):
    providers = [
        ("domestic", "直连备用 API", "domestic"),
        ("watergate_openai", "OpenAI API", "watergate_openai"),
        ("watergate_gemini", "Gemini API", "watergate_gemini"),
    ]
    for idx, provider in enumerate(get_brain_config(config_path).get("custom_providers", []), 1):
        if provider.get("enabled"):
            providers.append((f"custom_api_{idx}", f"自定义 API {idx}", provider["id"]))
    for check_id, label, provider_id in providers:
        spec = _resolve_api_credentials_for_spec(provider_id, config_path=config_path, env_path=env_path)
        if spec.get("api_key"):
            yield check_id, label, spec


def _supports_tools(payload, models, default_model):
    if not isinstance(payload, dict):
        return None
    selected_model = default_model.removeprefix("models/")
    for item in models:
        model_id = item.get("id") or item.get("name")
        if not isinstance(model_id, str) or model_id.removeprefix("models/") != selected_model:
            continue
        for metadata in (item, item.get("capabilities")):
            if not isinstance(metadata, dict):
                continue
            if type(metadata.get("supports_tools")) is bool:
                return metadata["supports_tools"]
        supported = item.get("supported_parameters")
        if isinstance(supported, list) and all(isinstance(param, str) for param in supported):
            return "tools" in supported or "functions" in supported
    supports_tools = payload.get("supports_tools")
    return supports_tools if type(supports_tools) is bool else None


def _api_request(check_id, label, spec, proxy_url):
    base_url = spec.get("base_url") or ""
    api_key = spec["api_key"]
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment):
            raise ValueError("Invalid API base URL")
        protocol = spec.get("protocol")
        if protocol == "gemini":
            url = _normalize_gemini_models_url(base_url)
            headers = {"x-goog-api-key": api_key}
        elif protocol == "anthropic":
            url = _normalize_anthropic_models_url(base_url)
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        else:
            url = _normalize_openai_models_url(base_url)
            headers = {"Authorization": f"Bearer {api_key}"}
    except ValueError:
        return _check(check_id, label, "warn", "接口地址无效", ["请检查已保存的 Base URL。"], supports_tools=None)

    use_proxy = proxy_url and should_use_proxy(base_url, spec.get("use_proxy", "auto"))
    for route in (proxy_url, None) if use_proxy else (None,):
        try:
            status, _, payload = _http_probe(url, proxy_url=route, headers=headers, read_json=True)
        except _TRANSPORT_ERRORS:
            continue
        if status == 407:
            continue
        if status in (401, 403):
            return _check(
                check_id, label, "fail", f"接口拒绝访问 · HTTP {status}",
                ["请检查已保存的 API Key 和模型访问权限。"], supports_tools=None,
            )
        if not 200 <= status < 300:
            return _check(
                check_id, label, "fail", f"/models 请求失败 · HTTP {status}",
                ["请检查 Base URL 和接口协议后重试。"], supports_tools=None,
            )
        entries = (payload.get("data") or payload.get("models")) if isinstance(payload, dict) else None
        models = [item for item in entries if isinstance(item, dict)] if isinstance(entries, list) else []
        count = sum(bool(item.get("id") or item.get("name")) for item in models)
        tools = _supports_tools(payload, models, spec.get("model") or "")
        return _check(
            check_id, label, "ok" if count else "warn",
            f"/models 已连通 · {count} 个模型" if count else "接口已响应，未识别到模型列表",
            supports_tools=tools, model_count=count,
        )
    return _check(
        check_id, label, "fail", "无法连接 API 接口",
        ["请确认接口地址、网络连接和渠道的代理设置后重试。"], supports_tools=None,
    )


def _peer_check(data_dir, env_path):
    label = "跨端中继"
    url, _ = get_relay_settings(data_dir, env_path=env_path)
    if not url:
        return _check("peer", label, "skipped", "尚未配置中继", ["可在「身份与互联」中填写中继地址。"])
    parsed = urlsplit(url)
    try:
        status, server_date, _ = _http_probe(f"{url}/health")
    except _TRANSPORT_ERRORS as exc:
        if parsed.scheme == "https" and parsed.port == 18443:
            # The peer client uses direct HTTP for bare :18443 addresses.
            try:
                _http_probe(f"http://{parsed.netloc}/health")
            except _TRANSPORT_ERRORS:
                pass
            else:
                return _check(
                    "peer", label, "fail", "中继端口 18443 当前使用 HTTP",
                    ["请核对 HTTPS 监听端口和证书。不要通过明文 HTTP 发送令牌。"],
                    issue="tls_mismatch",
                )
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, ssl.SSLError):
            return _check("peer", label, "fail", "中继 HTTPS 握手失败", ["请检查中继协议和服务器证书。"])
        return _check("peer", label, "fail", "无法连接中继", ["请检查中继地址、端口和服务器状态。"])

    try:
        remote_time = parsedate_to_datetime(server_date)
        if remote_time.tzinfo is None:
            remote_time = remote_time.replace(tzinfo=timezone.utc)
        skew = abs(time.time() - remote_time.timestamp())
        if skew > 120:
            return _check(
                "peer", label, "warn", f"中继可达，本机与服务器时钟相差约 {round(skew)} 秒",
                [_CLOCK_HINT], clock_skew_seconds=round(skew), http_status=status,
            )
    except (TypeError, ValueError, OverflowError, AttributeError, OSError):
        pass
    if 200 <= status < 300:
        from core import secure_relay
        from core.identity import get_identity_data_dir
        from core.peer_crypto import normalize_relay_box_public_key

        try:
            code, _, hello = _http_probe(url + secure_relay.HELLO, method="POST", data=b"{}",
                                         headers={"Content-Type": "application/json"}, read_json=True)
            if (code != 200 or not isinstance(hello, dict) or hello.get("ok") is not True
                    or hello.get("v") != secure_relay.VERSION):
                return _check("peer", label, "fail", "中继可达，但加密协议未就绪",
                              ["请核对云端版本与反向代理配置。"], issue="relay_version", http_status=code)
            public = normalize_relay_box_public_key(hello["public"])
            pin = secure_relay.pinned_key(url, get_identity_data_dir(data_dir))
            if pin and pin != public:
                return _check("peer", label, "fail", "中继公钥与本机记录不一致",
                              ["请通过可信渠道复核公钥。"], issue="relay_identity")
            if not pin and not secure_relay.trusted_bootstrap(url):
                return _check("peer", label, "fail", "首次连接需通过 HTTPS 或预先核实公钥",
                              issue="relay_untrusted")
        except (OSError, ValueError, http.client.HTTPException, KeyError, TypeError):
            return _check("peer", label, "fail", "加密中继握手失败", issue="relay_handshake")
        return _check("peer", label, "ok", "中继支持加密协议，尚未验证消息投递", http_status=status)
    return _check(
        "peer", label, "warn", f"中继可达 · 健康检查返回 HTTP {status}",
        ["请确认中继服务和地址配置。"], http_status=status,
    )


def _delivery_checks(env_path):
    """Configuration checks only. Never send a test notification or an authentication token."""
    from core.settings import get_cloud_base_url, get_setting

    for key, title, url in [
        ("wake", "远程唤醒", get_cloud_base_url(env_file=env_path)),
        ("wecom_proxy", "微信主动推送代理", get_setting("WECOM_PROXY_URL", env_file=env_path)),
    ]:
        if not url:
            continue
        try:
            parts = urlsplit(url)
            tls = parts.scheme == "https" and bool(parts.hostname)
        except ValueError:
            tls = False
        if not tls:
            yield _check(key, title, "fail", "该通道已停用，令牌只能通过 HTTPS 发送",
                         ["请配置可信 HTTPS 服务地址并核对证书。"], issue="https_required")
        else:
            yield _check(key, title, "skipped", "已配置 HTTPS，未发送真实请求")


def run_environment_and_network_probe(*, target: str = "all", env_path=None, config_path=None, data_dir=None) -> dict:
    """Check the selected environment without changing settings or returning credentials."""
    target = str(target or "all").strip().lower()
    if target not in _TARGETS:
        return {"ok": False, "error": "未知自检目标", "checks": []}

    env_path = Path(env_path) if env_path is not None else Path(data_dir) / ".env" if data_dir else ENV_FILE
    if config_path is None and data_dir:
        config_path = Path(data_dir) / "brain_config.json"
    elif config_path is not None:
        config_path = Path(config_path)
    proxy_url = None
    if target != "peer":
        proxy_url = detect_local_proxy_url({**os.environ, **read_dotenv_map(env_path)})
    checks = []
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="cockpit-probe") as pool:
        jobs = []
        for service in _OAUTH:
            if target in ("all", "oauth", service):
                jobs.append(pool.submit(_oauth_check, service, proxy_url))
        if target in ("all", "api"):
            api_jobs = [
                pool.submit(_api_request, *args, proxy_url)
                for args in _api_requests(config_path, env_path)
            ]
            if api_jobs:
                jobs.extend(api_jobs)
            else:
                jobs.append(pool.submit(
                    _check, "api", "API 渠道", "skipped", "尚未配置 API Key",
                    ["可先保存可用的 API Key，再检查 /models。"], supports_tools=None,
                ))
        if target in ("all", "peer"):
            jobs.append(pool.submit(_peer_check, data_dir, env_path))
            checks.extend(_delivery_checks(env_path))
        if target in ("all", "local"):
            checks.extend(_local_checks(data_dir, proxy_url))
        checks.extend(job.result() for job in jobs)
    return {"ok": True, "target": target, "checks": checks}
