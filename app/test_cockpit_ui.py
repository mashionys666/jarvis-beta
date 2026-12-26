"""Unit & integration tests for 3D Star-Core Cockpit, Real Slot Sync, Hidden 7-Click 2FA, Silent OAuth & Window Shell."""

from __future__ import annotations

import http.cookies
import json
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import cockpit_window  # noqa: E402
from app.brain_config import resolve_effective_slots_summary  # noqa: E402
from core import proc as jarvis_proc
from core import lineage  # noqa: E402
from core.cockpit_overview import public_slots_overview  # noqa: E402
from scripts import cockpit_server  # noqa: E402
from scripts.build_cockpit import build_cockpit, build_cockpit_html  # noqa: E402
from scripts.cockpit_server import COOKIE_NAME, CockpitAuthManager, CockpitHttpServer  # noqa: E402

BANNED_BUZZWORDS: tuple[str, ...] = (
    "SQLite FTS5",
    "SQLite",
    "FTS5",
    "WAL 无锁并发",
    "无锁并发",
    "单向控制二极管",
    "NEURAL CORE · 68 MODULES",
    "NEURAL CORE",
    "AST 模块",
    "PBKDF2",
    "AppContainer",
    "Evaluator-Optimizer",
    "盲审防幻觉",
    "盲审",
    "防幻觉",
    "出口 DLP",
    "API 水闸",
    "水闸",
    "冷启动预算",
    "/245 行",
    "双脑交响",
    "mtime",
    "打开全息总览.vbs",
    "熔断",
    "沙箱",
    "已全闭环上线",
)

BANNED_CHUUNI_TERMS: tuple[str, ...] = (
    "创世血脉",
    "原初血脉",
    "生父",
    "认主",
)


class _MockApiHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or "0")
        body_obj = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        resp = {
            "id": "chatcmpl-ui-test",
            "model": body_obj.get("model", "mock-v1"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
        }
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class TestCockpitStarCoreRealSlotsAndHidden2FA(unittest.TestCase):
    def test_3d_star_core_real_slots_no_buzzwords_and_hidden_7click_2fa(self) -> None:
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config_path, env_path = data / "routing.json", data / "connections.txt"
        model = "Claude Sonnet 5.5 (High)"
        config_path.write_text(json.dumps({
            "active_preset": "custom",
            "routing_slots": {"fast": {"primary": {"provider_id": "agy", "model": model, "effort": "low"}}},
        }), encoding="utf-8")
        secret = "test-cockpit-secret-998877"
        env_path.write_text(f"DOMESTIC_API_KEY={secret}\n", encoding="utf-8")
        rendering = dict(data_dir=data, config_path=config_path, env_path=env_path)
        self.enterContext(mock.patch("scripts.build_cockpit.OUT_HTML", data / "cockpit.html"))
        with mock.patch("scripts.build_cockpit.build_cockpit_html",
                        side_effect=lambda **kw: build_cockpit_html(**kw, **rendering)):
            out_path = build_cockpit()
        self.assertEqual(out_path, data / "cockpit.html")
        self.assertTrue(out_path.is_file())

        disk_html = out_path.read_text(encoding="utf-8")
        live_html = build_cockpit_html(live_server=True, **rendering)
        expected_overview = public_slots_overview(resolve_effective_slots_summary(
            config_path=config_path, env_path=env_path))

        for label, doc in (("disk_static", disk_html), ("live_server", live_html)):
            # 1. Zero boastful buzzwords and zero chuunibyou terms anywhere in HTML
            for term in (*BANNED_BUZZWORDS, *BANNED_CHUUNI_TERMS):
                self.assertNotIn(term, doc, f"Banned term {term!r} found in {label} HTML!")

            # 2. Verify the core, link canvas and the four interactive drawers
            self.assertIn('<canvas id="coreCanvas"></canvas>', doc)
            self.assertIn('<canvas id="linkCanvas"></canvas>', doc)
            self.assertIn('<aside class="drawer" id="drawer"', doc)
            self.assertIn('class="core-hotspot"', doc)
            for node_id in ("brain", "agenda", "links", "kit"):
                self.assertIn(f'data-node="{node_id}" onclick="openDrawer(\'{node_id}\', this)"', doc)

            # 3. Verify invisible 7-click easter egg on top-left J.A.R.V.I.S. & zero visible 2FA card on main stage
            self.assertIn('<span class="brand-title" id="brandTitle">J.A.R.V.I.S.</span>', doc)
            self.assertNotIn('id="brandTitle" title=', doc)
            self.assertIn("cursor: default; user-select: none;", doc)
            self.assertIn("brandClickTimes.length >= 7", doc)
            self.assertIn("openDevVerifyModal", doc)
            # Main HTML markup before <script> must NOT contain visible 2FA card text
            markup_before_script = doc.split("<script>", 1)[0]
            self.assertNotIn("2FA", markup_before_script)
            self.assertNotIn("动态口令验证器", markup_before_script)

            # 4. Both renderings must reflect the public projection of the configured routes.
            m_data = re.search(r"const DATA = (\{.*?\});\s*\n", doc)
            self.assertIsNotNone(m_data, f"DATA payload missing in {label} HTML")
            assert m_data is not None
            baked_data = json.loads(m_data.group(1).replace("<\\/", "</"))
            baked_slots = baked_data["overview"]["slots"]
            self.assertEqual(len(baked_slots), 6)
            self.assertEqual(baked_slots, expected_overview["slots"])

            primary = next(s["primary"] for s in baked_slots if s["slot"] == "fast")
            self.assertEqual(primary["model"], model)
            self.assertEqual(primary["short_tag"], "Sonnet·H")
            self.assertNotIn("effort", primary)

            # 5. Check JS syntax validity via node --check
            m_js = re.search(r"<script>(.*)</script>", doc, re.DOTALL)
            self.assertIsNotNone(m_js)
            assert m_js is not None
            node_exe = shutil.which("node")
            if node_exe:
                with tempfile.TemporaryDirectory() as td:
                    js_p = Path(td) / "ui_check.js"
                    js_p.write_text(m_js.group(1), encoding="utf-8")
                    proc = jarvis_proc.run([node_exe, "--check", str(js_p)], capture_output=True, text=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)

            self.assertNotIn(secret, doc, f"Provider secret leaked into {label} HTML")

    def test_cockpit_server_overview_2fa_and_model_routing_end_to_end(self) -> None:
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _MockApiHandler)
        up_port = upstream.server_port
        threading.Thread(target=upstream.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            auth_p = td_path / ".cockpit_auth.json"
            cfg_p = td_path / ".brain_config.json"
            env_p = td_path / ".env"
            seal_p = td_path / ".lineage_seal.bin"

            env_p.write_text(
                f"DOMESTIC_BASE_URL=http://127.0.0.1:{up_port}/v1\n"
                "DOMESTIC_API_KEY=sk-dom-test-key-998877\n"
                "DOMESTIC_MODEL=deepseek-chat\n",
                encoding="utf-8",
            )

            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
            import hashlib as _hl

            ui_root_priv = Ed25519PrivateKey.generate()
            ui_pub = ui_root_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            ui_pub_hex = ui_pub.hex()
            ui_commit = _hl.blake2b(ui_pub, key=lineage._GENESIS_COMMITMENT_KEY, digest_size=32).hexdigest()

            lineage.revoke_creator_session()
            with (
                mock.patch.object(lineage, "DEFAULT_SEAL_PATH", seal_p),
                mock.patch.object(lineage, "GENESIS_ROOT_PUBKEY_HEX", ui_pub_hex),
                mock.patch.object(lineage, "_GENESIS_EXPECTED_COMMITMENT_HEX", ui_commit),
                mock.patch.object(cockpit_server, "append_blackbox"),
                mock.patch.object(cockpit_server, "maybe_trigger_background_radar_check"),
                mock.patch("scripts.cockpit_inbox_api.get_cached_agy_quota", return_value=None),
            ):
                srv = CockpitHttpServer(
                    ("127.0.0.1", 0),
                    auth_manager=CockpitAuthManager(auth_p),
                    config_path=cfg_p,
                    env_path=env_p,
                    enable_auto_shutdown=False,
                )
                port = srv.server_port
                base_url = f"http://127.0.0.1:{port}"
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def _req(
                    path: str,
                    *,
                    method: str = "GET",
                    body: dict | None = None,
                    cookie: str = "",
                    csrf: bool = True,
                ) -> tuple[int, dict | bytes, str]:
                    headers: dict[str, str] = {}
                    if csrf:
                        headers["X-Cockpit-Req"] = "1"
                    if cookie:
                        headers["Cookie"] = f"{COOKIE_NAME}={cookie}"
                    data_bytes = None
                    if body is not None:
                        headers["Content-Type"] = "application/json"
                        data_bytes = json.dumps(body).encode("utf-8")
                    req = urllib.request.Request(f"{base_url}{path}", data=data_bytes, headers=headers, method=method)
                    try:
                        with opener.open(req, timeout=5.0) as resp:
                            raw = resp.read()
                            ck = resp.headers.get("Set-Cookie") or ""
                            ctype = resp.headers.get("Content-Type") or ""
                            if "json" in ctype:
                                return resp.status, json.loads(raw.decode("utf-8")), ck
                            return resp.status, raw, ck
                    except urllib.error.HTTPError as he:
                        raw_err = he.read().decode("utf-8")
                        return he.code, json.loads(raw_err), ""

                try:
                    # 0. Unauthenticated GET /api/overview returns live 6-slot summary with zero secrets
                    st_ov0, ov0, _ = _req("/api/overview")
                    self.assertEqual(st_ov0, 200)
                    assert isinstance(ov0, dict)
                    self.assertTrue(ov0["ok"])
                    self.assertEqual(len(ov0["overview"]["slots"]), 6)
                    self.assertNotIn("sk-dom-test-key-998877", json.dumps(ov0))
                    self.assertNotIn("****", json.dumps(ov0))

                    # Favicon serves valid icon or 204
                    st_ico, ico_raw, _ = _req("/favicon.ico", csrf=False)
                    self.assertIn(st_ico, (200, 204))
                    if st_ico == 200:
                        self.assertGreater(len(ico_raw), 100)

                    # 1. All /api/lineage/* endpoints strictly require unlocked session (401)
                    self.assertEqual(_req("/api/lineage/status")[0], 401)
                    self.assertEqual(_req("/api/lineage/enroll", method="POST", body={"current_code": ""})[0], 401)
                    self.assertEqual(_req("/api/lineage/confirm", method="POST", body={"code": "123456"})[0], 401)
                    self.assertEqual(_req("/api/lineage/verify", method="POST", body={"code": "123456"})[0], 401)

                    # 2. Setup password & obtain session cookie
                    st_setup, _, raw_ck = _req("/api/auth/setup", method="POST", body={"password": "CleanUI#2026"})
                    self.assertEqual(st_setup, 200)
                    jar = http.cookies.SimpleCookie()
                    jar.load(raw_ck)
                    sid = jar[COOKIE_NAME].value

                    # The browser may open a native viewer but never receives any log content.
                    with mock.patch("core.ipc_bus.IpcBusClient.call", return_value={"ok": True, "secret": "hidden"}) as call:
                        path = "/api/hud/blackbox"
                        self.assertEqual(_req(path, method="POST", body={})[0], 401)
                        self.assertEqual(_req(path, method="POST", body={}, cookie=sid, csrf=False)[0], 403)
                        call.assert_not_called()
                        self.assertEqual(_req(path, method="POST", body={"path": "../"}, cookie=sid)[0], 400)
                        call.assert_not_called()
                        self.assertEqual(_req(path, method="POST", body={}, cookie=sid)[:2], (200, {"ok": True}))
                        call.assert_called_once_with("hud.blackbox", {}, timeout=0.8)
                        call.side_effect = OSError("private")
                        self.assertEqual(_req(path, method="POST", body={}, cookie=sid)[:2], (503, {"ok": False}))

                    # 3. Initial GET /api/lineage/status -> unbound + requires_root_seal + enroll_challenge
                    st_ls0, ls0, _ = _req("/api/lineage/status", cookie=sid)
                    self.assertEqual(st_ls0, 200)
                    assert isinstance(ls0, dict)
                    self.assertTrue(ls0["ok"])
                    self.assertFalse(ls0["enrolled"])
                    self.assertFalse(ls0["totp_bound"])
                    self.assertTrue(ls0["requires_root_seal"])
                    self.assertTrue(len(ls0["enroll_challenge"]) >= 32)
                    self.assertEqual(ls0["status_label"], "未绑定动态口令验证器")
                    self.assertIn("memory_tree", ls0)

                    # 4a. Unauthenticated TOFU grab on another machine WITHOUT root signature -> 100% REJECTED (400)!
                    st_tofu, res_tofu, _ = _req(
                        "/api/lineage/enroll",
                        method="POST",
                        cookie=sid,
                        body={"current_code": "", "auth_seal": ""},
                    )
                    self.assertEqual(st_tofu, 400)
                    assert isinstance(res_tofu, dict)
                    self.assertFalse(res_tofu["ok"])
                    self.assertTrue(res_tofu.get("requires_root_seal"))

                    # 4b. POST /api/lineage/enroll WITH valid Ed25519 root-signed challenge -> returns SVG QR & secret
                    valid_root_seal = lineage.sign_genesis_seal(ui_root_priv, challenge=ls0["enroll_challenge"])
                    st_enr, enr, _ = _req(
                        "/api/lineage/enroll",
                        method="POST",
                        cookie=sid,
                        body={"auth_seal": valid_root_seal},
                    )
                    self.assertEqual(st_enr, 200)
                    assert isinstance(enr, dict)
                    self.assertTrue(enr["ok"])
                    self.assertIn("<svg", enr["qr_svg"])
                    self.assertTrue(len(enr["secret_b32"]) >= 16)
                    secret_b32 = enr["secret_b32"]

                    # 5. Wrong 6-digit code fails confirm; valid TOTP code confirms & seals
                    st_bad, res_bad, _ = _req("/api/lineage/confirm", method="POST", cookie=sid, body={"code": "000000"})
                    if lineage.compute_totp_code(secret_b32) != "000000":
                        self.assertEqual(st_bad, 400)
                        assert isinstance(res_bad, dict)
                        self.assertFalse(res_bad["ok"])

                    now_ts = 1_760_000_000.0
                    valid_code = lineage.compute_totp_code(secret_b32, timestamp=now_ts)
                    with mock.patch("core.lineage.time.time", return_value=now_ts):
                        st_cfm, res_cfm, _ = _req(
                            "/api/lineage/confirm", method="POST", cookie=sid, body={"code": valid_code}
                        )
                    self.assertEqual(st_cfm, 200)
                    assert isinstance(res_cfm, dict)
                    self.assertTrue(res_cfm["ok"])
                    self.assertTrue(res_cfm["enrolled"])

                    # 6. GET /api/lineage/status now reflects bound & verified low-key label
                    st_ls1, ls1, _ = _req("/api/lineage/status", cookie=sid)
                    self.assertEqual(st_ls1, 200)
                    assert isinstance(ls1, dict)
                    self.assertTrue(ls1["enrolled"])
                    self.assertTrue(ls1["verified"])
                    self.assertEqual(ls1["status_label"], "已绑定动态口令验证器 · 当前会话已校验")

                    # 7. Revoke memory session -> shows "已绑定动态口令验证器", then verify via POST /api/lineage/verify
                    lineage.revoke_creator_session()
                    st_ls_bound, ls_bound, _ = _req("/api/lineage/status", cookie=sid)
                    self.assertEqual(st_ls_bound, 200)
                    assert isinstance(ls_bound, dict)
                    self.assertEqual(ls_bound["status_label"], "已绑定动态口令验证器")

                    next_ts = now_ts + 30.0
                    verify_code = lineage.compute_totp_code(secret_b32, timestamp=next_ts)
                    with mock.patch("core.lineage.time.time", return_value=next_ts):
                        st_ver, res_ver, _ = _req(
                            "/api/lineage/verify", method="POST", cookie=sid, body={"code": verify_code}
                        )
                    self.assertEqual(st_ver, 200)
                    assert isinstance(res_ver, dict)
                    self.assertTrue(res_ver["ok"])
                    self.assertTrue(res_ver["verified"])

                    # 8. Re-enroll without current_code is blocked; with valid next-window code succeeds
                    st_re_block, res_re_block, _ = _req(
                        "/api/lineage/enroll", method="POST", cookie=sid, body={"current_code": ""}
                    )
                    self.assertEqual(st_re_block, 400)
                    assert isinstance(res_re_block, dict)
                    self.assertFalse(res_re_block["ok"])

                    rebind_ts = now_ts + 60.0
                    rebind_code = lineage.compute_totp_code(secret_b32, timestamp=rebind_ts)
                    with mock.patch("core.lineage.time.time", return_value=rebind_ts):
                        st_re_ok, res_re_ok, _ = _req(
                            "/api/lineage/enroll", method="POST", cookie=sid, body={"current_code": rebind_code}
                        )
                    self.assertEqual(st_re_ok, 200)
                    assert isinstance(res_re_ok, dict)
                    self.assertTrue(res_re_ok["ok"])
                    self.assertIn("<svg", res_re_ok["qr_svg"])

                    # 9. Verify Config Center APIs & live overview synchronization after custom routing save
                    st_state, res_state, _ = _req("/api/config/state", cookie=sid)
                    self.assertEqual(st_state, 200)
                    assert isinstance(res_state, dict)
                    self.assertIn("memory_tree", res_state["state"])
                    self.assertIn("overview", res_state["state"])

                    st_save_cp, _, _ = _req(
                        "/api/config/provider/save",
                        method="POST",
                        cookie=sid,
                        body={
                            "action": "upsert_custom",
                            "id": "custom_ui_test",
                            "name": "测试渠道",
                            "protocol": "openai",
                            "base_url": f"http://127.0.0.1:{up_port}/v1",
                            "api_key": "sk-test-custom-12345678",
                            "models": ["mock-v1"],
                            "use_proxy": "direct",
                        },
                    )
                    self.assertEqual(st_save_cp, 200)

                    st_ping_cp, res_ping_cp, _ = _req(
                        "/api/config/provider/test",
                        method="POST",
                        cookie=sid,
                        body={"provider_id": "custom_ui_test"},
                    )
                    self.assertEqual(st_ping_cp, 200)
                    assert isinstance(res_ping_cp, dict)
                    self.assertTrue(res_ping_cp["ok"], res_ping_cp)

                    # Save custom slot with deliberately mismatched effort ("low") for "Claude Sonnet 5.5 (High)"
                    st_rt, res_rt, _ = _req(
                        "/api/config/routing/save",
                        method="POST",
                        cookie=sid,
                        body={
                            "active_preset": "custom",
                            "routing_slots": {
                                "fast": {
                                    "primary": {
                                        "provider_id": "agy",
                                        "model": "Claude Sonnet 5.5 (High)",
                                        "effort": "low",
                                    }
                                }
                            },
                        },
                    )
                    self.assertEqual(st_rt, 200)
                    assert isinstance(res_rt, dict)
                    self.assertTrue(res_rt["ok"])
                    # The authenticated state carries the normalized effort, the public overview its label.
                    saved_primary = res_rt["state"]["routing_slots"]["fast"]["primary"]
                    self.assertEqual(saved_primary["effort"], "high")
                    st_ov1, ov1, _ = _req("/api/overview")
                    self.assertEqual(st_ov1, 200)
                    assert isinstance(ov1, dict)
                    fast_slot = next(s for s in ov1["overview"]["slots"] if s["slot"] == "fast")
                    self.assertEqual(fast_slot["primary"]["model"], "Claude Sonnet 5.5 (High)")
                    self.assertNotIn("effort", fast_slot["primary"])
                    self.assertEqual(fast_slot["primary"]["short_tag"], "Sonnet·H")
                finally:
                    lineage.revoke_creator_session()
                    srv.shutdown()
                    srv.server_close()
                    upstream.shutdown()
                    upstream.server_close()

    def test_silent_oauth_no_ps1_popup_and_cockpit_window_modes(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate.return_value = (b"Login successful", b"")

        with (
            mock.patch.object(cockpit_server, "_find_codex_cmd", return_value=["node.exe", "codex.js"]),
            mock.patch.object(cockpit_server.subprocess, "Popen", return_value=fake_proc) as mock_popen,
        ):
            res = cockpit_server.launch_oauth_terminal("codex")
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "running")
            time.sleep(0.1)
            self.assertTrue(mock_popen.called)
            called_args = mock_popen.call_args[0][0]
            called_kwargs = mock_popen.call_args[1]
            self.assertEqual(called_args, ["node.exe", "codex.js", "login"])
            self.assertNotIn("powershell", " ".join(called_args).lower())
            if sys.platform == "win32":
                self.assertEqual(called_kwargs.get("creationflags"), cockpit_server.CREATE_NO_WINDOW)
            flows = cockpit_server.get_oauth_flows_snapshot()
            self.assertEqual(flows["codex"]["status"], "done")

        with (
            mock.patch.object(cockpit_window.sys, "platform", "win32"),
            mock.patch("app.cockpit_native.launch", return_value={"ok": True, "mode": "webview2"}) as native,
            mock.patch.object(cockpit_window, "get_agent_display_name", return_value="Test"),
        ):
            w_res = cockpit_window.open_cockpit(port=47295, ensure_server=False)
            self.assertTrue(w_res["ok"])
            self.assertEqual(w_res["mode"], "webview2")
            self.assertEqual(w_res["url"], "http://127.0.0.1:47295")
            native.assert_called_once_with(47295, "Test 后台", 1320, 860, connect=False)

        with (
            mock.patch.object(cockpit_window, "find_chromium_browser", return_value=r"C:\Edge\msedge.exe"),
            mock.patch.object(cockpit_window.jarvis_proc, "popen") as mock_app_popen,
        ):
            a_res = cockpit_window.open_cockpit(port=47295, ensure_server=False, prefer_webview=False)
            self.assertTrue(a_res["ok"])
            self.assertEqual(a_res["mode"], "app_window")
            app_cmd = mock_app_popen.call_args[0][0]
            self.assertIn("--app=http://127.0.0.1:47295", app_cmd)
            self.assertTrue(any(arg.startswith("--window-size=") for arg in app_cmd))
            self.assertTrue(any(arg.startswith("--user-data-dir=") for arg in app_cmd))


if __name__ == "__main__":
    unittest.main()
