"""Unit & integration tests for Brain Config Center, CustomApiRunner, and Cockpit Micro-Server."""

from __future__ import annotations

import asyncio
import http.cookies
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app.brain_config as bc  # noqa: E402
from core import proc as jarvis_proc
from app.brain_config import (  # noqa: E402
    CustomApiRunner,
    build_protocol_request,
    build_routing_preset,
    get_brain_config,
    get_masked_cockpit_state,
    mask_api_key,
    parse_protocol_response,
    read_dotenv_map,
    save_brain_config,
    should_use_proxy,
    update_dotenv_vars,
)
from app.router import (  # noqa: E402
    RouteDecision,
    decide_route,
    extract_explicit_mode,
    extract_switch_intent,
    get_mode_label,
    is_route_matching_mode,
    parse_standalone_mode_switch,
)
from scripts.build_cockpit import build_cockpit_html  # noqa: E402
from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer  # noqa: E402


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        if self.path.endswith("/models"):
            auth = self.headers.get("Authorization") or ""
            if "Bearer sk-mock-upstream-secret-9876" not in auth:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"bad key"}')
                return
            payload = {"data": [{"id": "deepseek-ai/DeepSeek-V3"}, {"id": "deepseek-ai/DeepSeek-R1"}]}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        raw = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        auth = self.headers.get("Authorization") or ""
        if "Bearer sk-mock-upstream-secret-9876" not in auth:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"invalid api key"}')
            return
        model = raw.get("model", "mock-model")
        resp = {
            "id": "chatcmpl-test",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
        }
        body = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestBrainConfigAndProtocols(unittest.TestCase):
    def test_mask_api_key_never_exposes_plaintext(self) -> None:
        raw_oai = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"
        raw_ant = "sk-ant-api03-SECRETTOKENVALUE9988"
        self.assertEqual(mask_api_key(""), "")
        self.assertEqual(mask_api_key("12345"), "****")
        m_oai = mask_api_key(raw_oai)
        m_ant = mask_api_key(raw_ant)
        self.assertEqual(m_oai, "sk-****1234")
        self.assertEqual(m_ant, "sk-ant-****9988")
        self.assertNotIn("ABCDEF", m_oai)
        self.assertNotIn("SECRETTOKEN", m_ant)
        # Verify agy display tag extracts baked model effort instead of mismatched slot effort
        self.assertEqual(bc.get_provider_display_tag("agy", "Gemini 4 Hydrogen (Low)", "medium"), "Hydro·L")
        self.assertEqual(bc.get_provider_display_tag("agy", "Claude Opus 5.5 (High)", "medium"), "Opus·H")
        self.assertEqual(bc.get_provider_display_tag("agy", "Claude Sonnet 5.5 (High)", "low"), "Sonnet·H")
        self.assertEqual(bc.get_provider_display_tag("agy", "claude-sonnet-5-5-medium", "high"), "Sonnet·M")

    def test_safe_dotenv_update_preserves_comments_and_other_vars(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env_p = Path(td) / ".env"
            original = (
                "# Top comment line\n"
                "JARVIS_BACKEND=auto\n"
                "\n"
                "# Domestic section\n"
                "DOMESTIC_BASE_URL=https://api.deepseek.com/v1\n"
                "DOMESTIC_API_KEY=sk-old-secret-1111\n"
                "WECOM_SECRET=keep_me_untouched_999\n"
            )
            env_p.write_text(original, encoding="utf-8")

            update_dotenv_vars(
                {
                    "DOMESTIC_API_KEY": "sk-new-secret-2222\r\nINJECTED=bad",
                    "GEMINI_MONTHLY_BUDGET_USD": "28.00",
                },
                env_path=env_p,
                update_environ=False,
            )
            after_txt = env_p.read_text(encoding="utf-8")
            self.assertIn("# Top comment line", after_txt)
            self.assertIn("# Domestic section", after_txt)
            self.assertIn("WECOM_SECRET=keep_me_untouched_999", after_txt)
            self.assertNotIn("sk-old-secret-1111", after_txt)
            # Ensure newline injection was stripped into a single line
            parsed = read_dotenv_map(env_p)
            self.assertEqual(parsed["WECOM_SECRET"], "keep_me_untouched_999")
            self.assertEqual(parsed["GEMINI_MONTHLY_BUDGET_USD"], "28.00")
            self.assertTrue(parsed["DOMESTIC_API_KEY"].startswith("sk-new-secret-2222"))
            self.assertNotIn("INJECTED", parsed)

    def test_smart_proxy_selection_and_three_protocols(self) -> None:
        self.assertFalse(should_use_proxy("https://api.siliconflow.cn/v1", "auto"))
        self.assertFalse(should_use_proxy("https://api.deepseek.com/v1", "auto"))
        self.assertFalse(should_use_proxy("https://dashscope.aliyuncs.com/compatible-mode/v1", "auto"))
        self.assertFalse(should_use_proxy("https://api.moonshot.cn/v1", "auto"))
        self.assertTrue(should_use_proxy("https://openrouter.ai/api/v1", "auto"))
        self.assertTrue(should_use_proxy("https://api.openai.com/v1", "auto"))
        self.assertTrue(should_use_proxy("https://api.anthropic.com", "auto"))
        self.assertTrue(should_use_proxy("https://generativelanguage.googleapis.com/v1beta", "auto"))
        self.assertFalse(should_use_proxy("https://openrouter.ai/api/v1", "direct"))
        self.assertTrue(should_use_proxy("https://api.siliconflow.cn/v1", "proxy"))

        img = [("image/png", "iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB")]

        # 1) OpenAI
        u1, h1, p1 = build_protocol_request(
            "openai",
            "https://openrouter.ai/api/v1",
            "sk-oai-test",
            "openai/gpt-4.1",
            system_prompt="SYS",
            user_text="Look",
            image_parts=img,
        )
        self.assertEqual(u1, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(h1["Authorization"], "Bearer sk-oai-test")
        self.assertEqual(p1["messages"][0], {"role": "system", "content": "SYS"})
        self.assertEqual(p1["messages"][1]["content"][1]["type"], "image_url")
        self.assertEqual(
            parse_protocol_response("openai", {"choices": [{"message": {"content": "Hello OAI"}}]}),
            "Hello OAI",
        )

        # 2) Anthropic
        u2, h2, p2 = build_protocol_request(
            "anthropic",
            "https://api.anthropic.com",
            "sk-ant-test",
            "claude-sonnet-4-20250514",
            system_prompt="SYS_ANT",
            user_text="Look Ant",
            image_parts=img,
        )
        self.assertEqual(u2, "https://api.anthropic.com/v1/messages")
        self.assertEqual(h2["x-api-key"], "sk-ant-test")
        self.assertEqual(h2["anthropic-version"], "2023-06-01")
        self.assertEqual(p2["system"], "SYS_ANT")
        self.assertEqual(p2["messages"][0]["content"][0]["source"]["type"], "base64")
        self.assertEqual(
            parse_protocol_response("anthropic", {"content": [{"type": "text", "text": "Hello Claude"}]}),
            "Hello Claude",
        )

        # 3) Gemini (strictly header key, never URL!)
        u3, h3, p3 = build_protocol_request(
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta",
            "AIzaSySecretKeyTest1234",
            "models/gemini-2.5-pro",
            system_prompt="SYS_GEM",
            user_text="Look Gem",
            image_parts=img,
        )
        self.assertEqual(u3, "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent")
        self.assertNotIn("key=", u3.lower())
        self.assertNotIn("AIzaSy", u3)
        self.assertEqual(h3["x-goog-api-key"], "AIzaSySecretKeyTest1234")
        self.assertEqual(p3["contents"][0]["parts"][0]["inlineData"]["mimeType"], "image/png")
        self.assertEqual(
            parse_protocol_response(
                "gemini",
                {"candidates": [{"content": {"parts": [{"thought": True, "text": "skip"}, {"text": "Hello Gem"}]}}]},
            ),
            "Hello Gem",
        )

    def test_hot_reload_routing_and_natural_wechat_switching(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            cfg_p = Path(td) / ".brain_config.json"
            with (
                mock.patch.object(bc, "BRAIN_CONFIG_FILE", cfg_p),
                mock.patch("app.router._is_overseas_reachable", return_value=True),
            ):
                save_brain_config(
                    {
                        "active_preset": "custom",
                        "custom_providers": [
                            {
                                "id": "custom_siliconflow",
                                "name": "硅基流动",
                                "aliases": ["硅基", "sf"],
                                "enabled": True,
                                "protocol": "openai",
                                "base_url": "https://api.siliconflow.cn/v1",
                                "api_key": "sk-sf-super-secret-8899",
                                "models": ["deepseek-ai/DeepSeek-V3", "deepseek-ai/DeepSeek-R1"],
                                "default_model": "deepseek-ai/DeepSeek-V3",
                                "use_proxy": "direct",
                            }
                        ],
                        "routing_slots": {
                            "workload": {
                                "primary": {
                                    "provider_id": "custom:custom_siliconflow",
                                    "model": "deepseek-ai/DeepSeek-V3",
                                    "effort": "high",
                                },
                                "fallback_1": {
                                    "provider_id": "agy",
                                    "model": "Gemini 4 Neon (High)",
                                    "effort": "high",
                                },
                                "fallback_2": None,
                            }
                        },
                    },
                    config_path=cfg_p,
                )

                # Hot-reload check on workload prompt
                r_work = decide_route("写个Python脚本重构路由模块")
                self.assertEqual(r_work.provider, "custom:custom_siliconflow")
                self.assertEqual(r_work.model, "deepseek-ai/DeepSeek-V3")

                # Natural WeChat standalone switch & inline switch
                self.assertEqual(parse_standalone_mode_switch("切到 硅基"), "custom:custom_siliconflow")
                self.assertEqual(parse_standalone_mode_switch("/硅基"), "custom:custom_siliconflow")
                self.assertEqual(extract_explicit_mode("用 硅基流动 帮我看看这段报错"), "custom:custom_siliconflow")
                sw_mode, is_pers, _ = extract_switch_intent("切换到 硅基 帮我分析一下方案")
                self.assertEqual(sw_mode, "custom:custom_siliconflow")
                self.assertTrue(is_pers)
                self.assertEqual(get_mode_label("custom:custom_siliconflow"), "硅基流动")
                self.assertTrue(is_route_matching_mode(r_work, "custom:custom_siliconflow"))

                # Test Dec 8 post-GPT preset removes codex completely
                dec08_slots = build_routing_preset("dec08_post_gpt", config_path=cfg_p)
                cfg = get_brain_config(cfg_p)
                cfg["routing_slots"] = dec08_slots
                save_brain_config(cfg, config_path=cfg_p)
                r_dec08 = decide_route("写个脚本处理数据并修复代码bug")
                self.assertEqual(r_dec08.provider, "agy")
                self.assertIn("Neon", r_dec08.model or "")
                for fb in r_dec08.fallbacks:
                    self.assertNotEqual(fb.provider, "codex")

    def test_custom_api_runner_vision_and_turn_memory(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            cfg_p = Path(td) / ".brain_config.json"
            img_p = Path(td) / "chart.png"
            # Minimal 1x1 PNG header bytes
            img_p.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            save_brain_config(
                {
                    "custom_providers": [
                        {
                            "id": "custom_or",
                            "name": "OpenRouter",
                            "enabled": True,
                            "protocol": "openai",
                            "base_url": "https://openrouter.ai/api/v1",
                            "api_key": "sk-or-secret-7777",
                            "models": ["openai/gpt-4.1"],
                            "use_proxy": "proxy",
                        }
                    ]
                },
                config_path=cfg_p,
            )
            runner = CustomApiRunner("custom:custom_or", config_path=cfg_p)
            captured: dict[str, object] = {}

            def _fake_exec(**kwargs: object) -> tuple[str, float]:
                captured.update(kwargs)
                return "图表趋势上升。", 123.0

            route = RouteDecision("custom:custom_or", "openai/gpt-4.1", "medium", "OpenRout·M", "test")
            with mock.patch("app.brain_config.execute_protocol_call_sync", side_effect=_fake_exec):
                reply = asyncio.run(runner.ask("解读这张图", route, [], [], attachments=[img_p]))
            self.assertEqual(reply, "图表趋势上升。")
            self.assertEqual(captured["model"], "openai/gpt-4.1")
            img_parts = captured["image_parts"]
            assert isinstance(img_parts, list)
            self.assertEqual(len(img_parts), 1)
            self.assertEqual(img_parts[0][0], "image/png")
            self.assertTrue(runner.is_alive)


class TestCockpitAuthAndMicroServer(unittest.TestCase):
    def test_auth_pbkdf2_and_bruteforce_lockout(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            auth_p = Path(td) / ".cockpit_auth.json"
            mgr = CockpitAuthManager(auth_p, max_failed_attempts=5, lockout_sec=60.0)
            self.assertFalse(mgr.is_initialized())

            ok, sid, err = mgr.setup_initial_password("Jarvis#2026")
            self.assertTrue(ok, err)
            self.assertTrue(mgr.is_initialized())
            self.assertTrue(mgr.check_session(sid))

            # Cannot re-run setup once initialized
            ok2, _, err2 = mgr.setup_initial_password("AnotherPass")
            self.assertFalse(ok2)
            self.assertIn("已初始化", err2)

            # Plaintext password must NEVER exist in auth file
            raw_auth = auth_p.read_text(encoding="utf-8")
            self.assertNotIn("Jarvis#2026", raw_auth)

            # 5 wrong attempts trigger 429 lockout
            for i in range(4):
                lok, _, _, code = mgr.login(f"wrong-{i}")
                self.assertFalse(lok)
                self.assertEqual(code, 401)
            lok5, _, _, code5 = mgr.login("wrong-5")
            self.assertFalse(lok5)
            self.assertEqual(code5, 429)
            self.assertGreater(mgr.lockout_remaining_sec(), 0)

            # Even correct password rejected while locked out
            lok_valid, _, _, code_locked = mgr.login("Jarvis#2026")
            self.assertFalse(lok_valid)
            self.assertEqual(code_locked, 429)

    def test_reject_non_loopback_bind(self) -> None:
        with self.assertRaises(ValueError):
            CockpitHttpServer(("0.0.0.0", 0), enable_auto_shutdown=False)

    def test_generated_cockpit_js_syntax_and_zero_env_secret_leak(self) -> None:
        import re
        import shutil

        for live in (False, True):
            html_doc = build_cockpit_html(live_server=live)
            m = re.search(r"<script>(.*)</script>", html_doc, re.DOTALL)
            self.assertIsNotNone(m)
            assert m is not None
            node_exe = shutil.which("node")
            if node_exe:
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
                    js_file = Path(td) / "cockpit.js"
                    js_file.write_text(m.group(1), encoding="utf-8")
                    proc = jarvis_proc.run([node_exe, "--check", str(js_file)], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)

            env_map = read_dotenv_map()
            for k, v in env_map.items():
                if any(tok in k.upper() for tok in ("KEY", "SECRET", "TOKEN", "PASSWORD", "AUTH")) and len(v) >= 6:
                    self.assertNotIn(v, html_doc, f"Plaintext env var {k} leaked into HTML!")

        out_file = ROOT_DIR / "dashboard" / "jarvis_cockpit.html"
        if out_file.is_file():
            disk_html = out_file.read_text(encoding="utf-8")
            for k, v in read_dotenv_map().items():
                if any(tok in k.upper() for tok in ("KEY", "SECRET", "TOKEN", "PASSWORD", "AUTH")) and len(v) >= 6:
                    self.assertNotIn(v, disk_html, f"Plaintext env var {k} leaked into static jarvis_cockpit.html!")

    def test_live_http_server_end_to_end_security_and_config_flow(self) -> None:
        # Spin up mock upstream OpenAI-compatible API server on 127.0.0.1
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstreamHandler)
        up_port = upstream.server_port
        up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        up_thread.start()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            td_path = Path(td)
            auth_p = td_path / ".cockpit_auth.json"
            cfg_p = td_path / ".brain_config.json"
            env_p = td_path / ".env"
            top_secret_dom = "sk-dom-ultra-secret-value-556677"
            env_p.write_text(
                f"DOMESTIC_BASE_URL=http://127.0.0.1:{up_port}/v1\n"
                f"DOMESTIC_API_KEY={top_secret_dom}\n"
                "DOMESTIC_MODEL=deepseek-chat\n",
                encoding="utf-8",
            )

            auth_mgr = CockpitAuthManager(auth_p)
            srv = CockpitHttpServer(
                ("127.0.0.1", 0),
                auth_manager=auth_mgr,
                config_path=cfg_p,
                env_path=env_p,
                enable_auto_shutdown=False,
            )
            port = srv.server_port
            base_url = f"http://127.0.0.1:{port}"
            srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            srv_thread.start()

            direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            def _req(
                path: str,
                *,
                method: str = "GET",
                body: dict | None = None,
                cookie: str = "",
                csrf: bool = True,
            ) -> tuple[int, dict | str, str]:
                headers: dict[str, str] = {}
                if csrf:
                    headers["X-Cockpit-Req"] = "1"
                if cookie:
                    headers["Cookie"] = f"{COOKIE_NAME}={cookie}"
                data_bytes = None
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    data_bytes = json.dumps(body).encode("utf-8")
                r = urllib.request.Request(f"{base_url}{path}", data=data_bytes, headers=headers, method=method)
                try:
                    with direct_opener.open(r, timeout=5.0) as resp:
                        raw = resp.read().decode("utf-8")
                        set_ck = resp.headers.get("Set-Cookie") or ""
                        ctype = resp.headers.get("Content-Type") or ""
                        return resp.status, (json.loads(raw) if "json" in ctype else raw), set_ck
                except urllib.error.HTTPError as he:
                    raw = he.read().decode("utf-8")
                    return he.code, json.loads(raw), ""

            try:
                # 1. GET / serves HTML with zero plaintext secrets
                st_root, html_doc, _ = _req("/", csrf=False)
                self.assertEqual(st_root, 200)
                assert isinstance(html_doc, str)
                self.assertIn("中枢配置舱", html_doc)
                self.assertNotIn(top_secret_dom, html_doc)

                # Static HTML generator must also contain zero secrets
                static_html = build_cockpit_html(live_server=False)
                self.assertNotIn(top_secret_dom, static_html)

                # 2. Unauthorized /api/config/state blocked with 401
                st_unauth, _, _ = _req("/api/config/state")
                self.assertEqual(st_unauth, 401)

                # 3. Missing CSRF header blocked with 403
                st_csrf, _, _ = _req("/api/auth/status", csrf=False)
                self.assertEqual(st_csrf, 403)

                # 4. Initial password setup -> sets HttpOnly SameSite=Strict cookie
                st_setup, res_setup, raw_cookie = _req(
                    "/api/auth/setup", method="POST", body={"password": "AdminPass!88"}
                )
                self.assertEqual(st_setup, 200)
                self.assertIn("HttpOnly", raw_cookie)
                self.assertIn("SameSite=Strict", raw_cookie)
                jar = http.cookies.SimpleCookie()
                jar.load(raw_cookie)
                sid = jar[COOKIE_NAME].value

                # 5. GET /api/config/state returns masked key only (zero plaintext!)
                st_state, res_state, _ = _req("/api/config/state", cookie=sid)
                self.assertEqual(st_state, 200)
                assert isinstance(res_state, dict)
                raw_state_json = json.dumps(res_state, ensure_ascii=False)
                self.assertNotIn(top_secret_dom, raw_state_json)
                self.assertIn("sk-****6677", raw_state_json)

                # 6. Test BEFORE saving (unsaved draft against local mock upstream)
                upstream_secret = "sk-mock-upstream-secret-9876"
                st_test1, res_test1, _ = _req(
                    "/api/config/provider/test",
                    method="POST",
                    cookie=sid,
                    body={
                        "provider_id": "draft",
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{up_port}/v1",
                        "api_key": upstream_secret,
                        "model": "deepseek-ai/DeepSeek-V3",
                        "use_proxy": "direct",
                    },
                )
                self.assertEqual(st_test1, 200)
                assert isinstance(res_test1, dict)
                self.assertTrue(res_test1["ok"], res_test1)
                self.assertEqual(res_test1["reply_preview"], "OK")

                # 7. Auto-fetch /models
                st_mdl, res_mdl, _ = _req(
                    "/api/config/provider/models",
                    method="POST",
                    cookie=sid,
                    body={
                        "provider_id": "draft",
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{up_port}/v1",
                        "api_key": upstream_secret,
                        "use_proxy": "direct",
                    },
                )
                self.assertEqual(st_mdl, 200)
                assert isinstance(res_mdl, dict)
                self.assertTrue(res_mdl["ok"])
                self.assertIn("deepseek-ai/DeepSeek-V3", res_mdl["models"])

                # 8. Save custom provider, verify GET state masks upstream_secret, and test again with __KEEP__
                st_save, res_save, _ = _req(
                    "/api/config/provider/save",
                    method="POST",
                    cookie=sid,
                    body={
                        "action": "upsert_custom",
                        "id": "custom_mock_sf",
                        "name": "测试硅基",
                        "protocol": "openai",
                        "base_url": f"http://127.0.0.1:{up_port}/v1",
                        "api_key": upstream_secret,
                        "models": res_mdl["models"],
                        "use_proxy": "direct",
                    },
                )
                self.assertEqual(st_save, 200)
                self.assertNotIn(upstream_secret, json.dumps(res_save))

                st_test_saved, res_test_saved, _ = _req(
                    "/api/config/provider/test",
                    method="POST",
                    cookie=sid,
                    body={"provider_id": "custom_mock_sf"},
                )
                self.assertEqual(st_test_saved, 200)
                assert isinstance(res_test_saved, dict)
                self.assertTrue(res_test_saved["ok"])

                # 9. Save routing preset & logout -> 401 again
                st_rt, res_rt, _ = _req(
                    "/api/config/routing/save",
                    method="POST",
                    cookie=sid,
                    body={"preset": "dec08_post_gpt"},
                )
                self.assertEqual(st_rt, 200)
                assert isinstance(res_rt, dict)
                self.assertTrue(res_rt["ok"])

                _req("/api/auth/logout", method="POST", cookie=sid, body={})
                st_after_logout, _, _ = _req("/api/config/state", cookie=sid)
                self.assertEqual(st_after_logout, 401)
            finally:
                srv.shutdown()
                srv.server_close()
                upstream.shutdown()
                upstream.server_close()


if __name__ == "__main__":
    unittest.main()
