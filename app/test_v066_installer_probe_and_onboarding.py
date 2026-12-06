"""Batch 2 regression coverage for installation and desktop onboarding."""

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

from app import cockpit_window
from core.bootstrap import ensure_instance_initialized, save_icebreaker_answers
from core.identity import get_agent_profile
from core.paths import ROOT_DIR
from core.tool_audit import record_tool_call
from scripts import cockpit_inbox_api, cockpit_net_probe


class WindowsBootstrapTests(unittest.TestCase):
    def test_existing_launchers_and_pinned_installer(self):
        launcher = ROOT_DIR / "一键安装启动_Setup.bat"
        self.assertIn(
            r'powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File "%~dp0scripts\windows_bootstrap.ps1"',
            launcher.read_text(encoding="utf-8"),
        )
        for name in ("启动Jarvis助手.vbs", "打开全息总览.vbs"):
            self.assertTrue((ROOT_DIR / name).is_file())
        script = (ROOT_DIR / "scripts/windows_bootstrap.ps1").read_text(encoding="utf-8")
        self.assertIn("python-3.13.5-amd64.exe", script)
        self.assertRegex(script, r"\$sha256\s*=\s*'c1cb40978b28f696b111c36034a1bdeda17d25e35c74a08ef5e5ff405a63fc20'")
        self.assertRegex(script, r"Get-FileHash\b[^\n]*-Algorithm SHA256")

    @unittest.skipUnless(shutil.which("powershell.exe"), "Windows PowerShell is required for the AST check")
    def test_windows_bootstrap_powershell_ast(self):
        command = r"""
$p = Join-Path (Get-Location) 'scripts/windows_bootstrap.ps1'
$tokens = $null
$errors = $null
$null = [System.Management.Automation.Language.Parser]::ParseFile($p, [ref]$tokens, [ref]$errors)
if ($errors) { $errors | ForEach-Object { [Console]::Error.WriteLine($_.Message) }; exit 1 }
$source = [IO.File]::ReadAllText($p, [Text.Encoding]::UTF8)
$body = [regex]::Match($source, '(?s)<#\r?\n(?<body>.*)\r?\n#>\s*\z').Groups['body'].Value
if (-not $body) { throw 'Missing UTF-8 bootstrap body' }
$null = [System.Management.Automation.Language.Parser]::ParseInput($body, [ref]$tokens, [ref]$errors)
if ($errors) { $errors | ForEach-Object { [Console]::Error.WriteLine($_.Message) }; exit 1 }
"""
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            cwd=ROOT_DIR, capture_output=True, text=True, errors="replace", timeout=20,
        )
        self.assertEqual(process.returncode, 0, process.stderr)


class NetProbeTests(unittest.TestCase):
    def probe(self, target, **kwargs):
        with patch.object(cockpit_net_probe, "read_dotenv_map", return_value={}), \
             patch.object(cockpit_net_probe, "detect_local_proxy_url", return_value=kwargs.pop("proxy", None)):
            result = cockpit_net_probe.run_environment_and_network_probe(target=target, **kwargs)
        self.assertTrue(result["ok"])
        return {check["id"]: check for check in result["checks"]}

    def test_login_endpoints_are_reachable_with_local_proxy(self):
        proxy = "http://127.0.0.1:7890"
        with patch.object(cockpit_net_probe, "_http_probe", return_value=(302, None, None)) as fetch:
            checks = self.probe("oauth", proxy=proxy)
        self.assertEqual({check["status"] for check in checks.values()}, {"ok"})
        self.assertEqual(checks["openai"]["message"], "已连通国际网络环境")
        self.assertEqual({args.args[0] for args in fetch.call_args_list}, {
            "https://auth.openai.com/", "https://accounts.google.com/",
        })
        self.assertTrue(all(args.kwargs["proxy_url"] == proxy for args in fetch.call_args_list))

    def test_international_service_unreachable_offers_direct_channel(self):
        with patch.object(cockpit_net_probe, "_http_probe", side_effect=TimeoutError):
            check = self.probe("openai")["openai"]
        self.assertEqual(check["status"], "fail")
        self.assertIn("当前网络无法访问官方登录服务", check["message"])
        self.assertIn("DeepSeek", check["message"])
        self.assertTrue(check["steps"])

    def test_peer_reports_http_on_tls_port_and_clock_skew(self):
        with patch.object(cockpit_net_probe, "get_relay_settings", return_value=("https://relay.example:18443", "")), \
             patch.object(cockpit_net_probe, "_http_probe", side_effect=[OSError(), (200, None, None)]) as fetch:
            mismatch = self.probe("peer")["peer"]
        self.assertEqual(mismatch["issue"], "tls_mismatch")
        self.assertEqual(fetch.call_args.args[0], "http://relay.example:18443/health")

        remote = format_datetime(datetime.fromtimestamp(2_000_000_000, tz=timezone.utc), usegmt=True)
        with patch.object(cockpit_net_probe, "get_relay_settings", return_value=("http://relay.example:18443", "")), \
             patch.object(cockpit_net_probe, "_http_probe", return_value=(200, remote, None)), \
             patch.object(cockpit_net_probe.time, "time", return_value=2_000_000_180):
            skew = self.probe("peer")["peer"]
        self.assertEqual(skew["status"], "warn")
        self.assertEqual(skew["clock_skew_seconds"], 180)
        self.assertIn("同步", skew["steps"][0])

    def test_api_models_reports_tools_without_returning_key(self):
        spec = {"model": "deepseek-chat", "base_url": "https://api.example/v1", "api_key": "secret-test-key"}
        models = {"data": [{"id": "deepseek-chat", "supports_tools": True}]}
        with patch.object(cockpit_net_probe, "_api_requests", return_value=[("domestic", "DeepSeek", spec)]), \
             patch.object(cockpit_net_probe, "_http_probe", return_value=(200, None, models)) as fetch:
            check = self.probe("api")["domestic"]
        self.assertEqual(fetch.call_args.args[0], "https://api.example/v1/models")
        self.assertTrue(check["supports_tools"])
        self.assertNotIn("secret-test-key", json.dumps(check))


class OnboardingAndCockpitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = Path(temp.name)

    def test_conversational_answers_save_profile_and_rules(self):
        data = ensure_instance_initialized(self.data_dir, "zh-CN")
        answers = {
            "owner_title": "姐姐", "agent_name": "小星",
            "focus_areas": ["写论文与查文献", "日程提醒与记账"],
            "style": "干练直接\n温和贴心",
        }
        for _ in range(2):
            result = save_icebreaker_answers(answers, data_dir=data)
        identity = get_agent_profile(data)
        self.assertEqual((identity["owner_title"], identity["agent_name"]), ("姐姐", "小星"))
        self.assertEqual((result["owner_title"], result["agent_name"]), ("姐姐", "小星"))
        profile = (data / "memory/profile.md").read_text(encoding="utf-8")
        rules = (data / "memory/rules.md").read_text(encoding="utf-8")
        self.assertIn("管家名字：小星", profile)
        self.assertIn("偏好称呼：姐姐", profile)
        self.assertIn("写论文与查文献 / 日程提醒与记账", profile)
        self.assertEqual(rules.count("个人沟通偏好：干练直接 温和贴心"), 1)
        self.assertIn("核心准则保护", rules)
        self.assertTrue((data / ".onboarded").is_file())

    def test_http_first_run_probe_and_personalized_wake(self):
        from threading import Thread
        from urllib.request import ProxyHandler, Request, build_opener

        from scripts import cockpit_server

        data = self.data_dir
        auth = cockpit_server.CockpitAuthManager(auth_file=data / "auth.json")
        with patch.object(cockpit_server, "maybe_trigger_background_radar_check"):
            server = cockpit_server.CockpitHttpServer(
                ("127.0.0.1", 0), auth_manager=auth, data_dir=data, env_path=data / ".env",
                config_path=data / "brain_config.json", enable_auto_shutdown=False,
            )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))

        def request(endpoint, body=None):
            payload = None if body is None else json.dumps(body).encode("utf-8")
            req = Request(f"http://127.0.0.1:{server.server_port}/api/{endpoint}", data=payload,
                          headers={"X-Cockpit-Req": "1", "Content-Type": "application/json"})
            with client.open(req, timeout=5) as response:
                return json.load(response)

        with patch.object(cockpit_server, "run_environment_and_network_probe",
                          return_value={"ok": True, "checks": [], "target": "all"}) as probe, \
             patch("jarvis_ctl.try_ipc_control_hud", return_value={"ok": False}) as wake, \
             patch("jarvis_ctl.spawn_detached_hud") as spawn:
            self.assertTrue(request("config/net-probe", {"target": "all"})["ok"])
            probe.assert_called_once_with(target="all", env_path=data / ".env",
                                          config_path=data / "brain_config.json", data_dir=data)
            self.assertTrue(request("hud/wake", {"onboarding_greeting": True})["ok"])
            wake.assert_called_once_with("WAKE_ONBOARDING")
            spawn.assert_called_once_with(onboarding_greeting=True)

        record_tool_call(data, tool="todo_manage", tier="read", duration_ms=7, ok=True)
        self.assertEqual(request("overview")["overview"]["recent_tool_calls"],
                         [{"tool": "todo_manage", "tier": "read", "duration_ms": 7, "ok": True}])

    def test_standalone_window_arguments(self):
        profile = self.data_dir / "cockpit-profile"
        args = cockpit_window.build_app_browser_args("msedge.exe", "http://127.0.0.1:47295", profile_dir=profile)
        self.assertEqual(args[0], "msedge.exe")
        self.assertIn("--app=http://127.0.0.1:47295", args)
        self.assertIn(f"--user-data-dir={profile}", args)
        self.assertTrue(any(arg.startswith("--window-size=") for arg in args))
        with patch.object(cockpit_window, "ensure_cockpit_server", return_value=False), \
             patch.object(cockpit_window.subprocess, "Popen") as popen:
            self.assertFalse(cockpit_window.open_cockpit(prefer_webview=False)["ok"])
        popen.assert_not_called()

    def test_overview_only_exposes_last_fifty_sanitized_calls(self):
        path = self.data_dir / "tool_audit.jsonl"
        older = [
            dict(tool="todo_manage", tier="read", duration_ms=i, ok=True, args={"token": "secret-test-key"})
            for i in range(60)
        ]
        path.write_text(
            "\n".join(json.dumps(row) for row in older) + '\n{broken\n{"tool":"secret-test-key"}\n',
            encoding="utf-8",
        )
        record_tool_call(self.data_dir, tool="todo_manage", tier="confirm", duration_ms=123, ok=False)
        calls = cockpit_inbox_api.build_public_overview_payload(data_dir=self.data_dir, activity_only=True)["recent_tool_calls"]
        self.assertEqual(len(calls), 50)
        self.assertEqual(calls[0], dict(tool="todo_manage", tier="read", duration_ms=11, ok=True))
        self.assertEqual(calls[-1], dict(tool="todo_manage", tier="confirm", duration_ms=123, ok=False))
        self.assertNotIn("secret-test-key", json.dumps(calls))


if __name__ == "__main__":
    unittest.main()
