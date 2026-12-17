"""Regression coverage for the Windows onboarding HUD and Cockpit integration."""

import io
import os
import re
import tempfile
import tkinter as tk
import tomllib
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from app.hud_orb import _HudOrbAnimation
from app.hud_theme import HUD_THEMES
from app.hud_widgets import ChatBubble, _HudChatWidgets, hud_text
from core import updater
from core.paths import ROOT_DIR
from scripts import cockpit_identity_api, cockpit_server


class HudOnboardingTests(unittest.TestCase):
    def test_dormant_orb_draws_without_scheduling_and_wakes_for_activity(self):
        orb = _HudOrbAnimation()
        orb._visible = True
        orb._orb_dormant = False
        orb._anim_job = "idle-frame"
        orb._orb_overlay = None
        orb._busy, orb._brain_lit = False, False
        orb.voice = SimpleNamespace(listening=False)
        orb.root = Mock()
        orb.root.after.return_value = "active-frame"
        orb._sphere = Mock()
        orb._draw_neural_orb = Mock()
        orb._orb_tightness, orb._voice_blend = 1.0, 0.0
        orb._angle_x, orb._angle_y, orb._pulse_phase = 0.0, 0.0, 0.0
        orb._last_interact_mono, orb._frame_count = 0.0, 0

        orb._sync_orb_activity()
        orb.root.after_cancel.assert_called_once_with("idle-frame")
        orb._draw_neural_orb.assert_called_once()
        self.assertIsNone(orb._anim_job)
        orb._start_anim()
        orb.root.after.assert_not_called()
        orb._sphere.step_all.assert_not_called()

        orb.voice.listening = True
        orb._sync_orb_activity()
        self.assertEqual(orb._anim_job, "active-frame")
        orb._sphere.step_all.assert_called_once()
        orb.voice.listening = False
        orb._sync_orb_activity()
        self.assertIsNone(orb._anim_job)
        orb._brain_lit = True
        orb._sync_orb_activity()
        self.assertEqual(orb._anim_job, "active-frame")

    def test_hud_watches_the_real_memory_paths_and_updates_readiness(self):
        with tempfile.TemporaryDirectory() as td:
            data = Path(td)
            (data / "memory").mkdir()
            hud = _HudChatWidgets()
            hud._ui_lang, hud._startup_mode = "zh-CN", "welcome"
            hud._brain_lit = hud._busy = False
            hud._bubbles = [ChatBubble("jarvis", hud_text("welcome", "zh-CN"), "")]
            hud._peer_bridge = Mock()
            for method in ("_refresh_peer_profile", "_render_bubbles", "_render_startup_actions",
                           "_sync_orb_activity", "_draw_status_badge"):
                setattr(hud, method, Mock())
            with patch("app.hud_widgets.get_data_dir", return_value=data), \
                 patch("app.hud_widgets.load_dotenv") as reload_env, \
                 patch.object(hud, "_is_brain_lit", side_effect=[False, True]):
                hud._reload_hud_config()
                hud._reload_hud_config()
                reload_env.assert_called_once()
                (data / "memory" / ".peer_settings.json").write_text("{}", encoding="utf-8")
                hud._reload_hud_config()

            self.assertEqual(hud._startup_mode, "starters")
            self.assertEqual(hud._status_text, "AUTO · 已配置")
            self.assertEqual(hud._bubbles, [])
            self.assertEqual(hud._peer_bridge.notify_settings_changed.call_count, 2)
            hud._sync_orb_activity.assert_called_once()

    def test_scrollbar_drag_and_track_jump_with_minimum_thumb(self):
        hud = _HudChatWidgets()
        hud.THEME = HUD_THEMES["standard"]
        hud.chat_canvas, hud.chat_scroll_canvas = Mock(), Mock()
        hud.chat_scroll_canvas.winfo_height.return_value = 216
        hud._on_chat_yscroll("0.36", "0.46")
        hud.chat_scroll_canvas.configure.assert_called_once_with(cursor="hand2")
        hud._press_chat_scrollbar(SimpleNamespace(y=90))
        hud.chat_canvas.yview_moveto.assert_not_called()
        hud._drag_chat_scrollbar(SimpleNamespace(y=112))
        self.assertAlmostEqual(hud.chat_canvas.yview_moveto.call_args.args[0], 0.4725)
        hud._release_chat_scrollbar(None)
        hud._press_chat_scrollbar(SimpleNamespace(y=180))
        self.assertAlmostEqual(hud.chat_canvas.yview_moveto.call_args.args[0], 0.9 * 160 / 176)
        hud._drag_chat_scrollbar(SimpleNamespace(y=400))
        self.assertAlmostEqual(hud.chat_canvas.yview_moveto.call_args.args[0], 0.9)
        hud._on_chat_yscroll("0", "1")
        hud.chat_scroll_canvas.configure.assert_called_with(cursor="")

    def test_bubble_text_focus_selection_and_copy_are_read_only(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.addCleanup(root.destroy)
        root.geometry("450x280+32000+32000")
        hud = _HudChatWidgets()
        hud.root = root
        hud.THEME = HUD_THEMES["standard"]
        hud._ui_lang, hud._visible = "en", True
        hud._bubbles = [ChatBubble("jarvis", "Selectable reply", "")]
        hud._bubble_widgets = []
        hud._bubble_relayout_job = None
        hud._rendering_bubbles = False
        hud.chat_canvas = tk.Canvas(root)
        hud.chat_scroll_canvas = tk.Canvas(root, width=12)
        hud.chat_canvas.pack(fill="both", expand=True)
        root.update()
        hud._render_bubbles()

        widget = next(w for w in hud._bubble_widgets if isinstance(w, tk.Text))
        self.assertEqual(str(widget.cget("state")), "normal")
        widget.focus_force()
        root.update()
        for keysym in ("x", "BackSpace", "Delete"):
            widget.event_generate("<KeyPress>", keysym=keysym)
        widget.event_generate("<Control-a>")
        self.assertEqual(widget.get("sel.first", "sel.last"), "Selectable reply")
        widget.event_generate("<Control-c>")
        self.assertEqual(root.clipboard_get(), "Selectable reply")
        widget.event_generate("<<Paste>>")
        widget.event_generate("<<Cut>>")
        self.assertEqual(widget.get("1.0", "end-1c"), "Selectable reply")


class CockpitOnboardingTests(unittest.TestCase):
    def test_identity_form_saves_before_either_pair_request(self):
        source = (ROOT_DIR / "scripts/cockpit_assets/cockpit_identity.js").read_text(encoding="utf-8")
        self.assertIn('type="text" name="relay_url" placeholder=', source)
        self.assertIn("action: 'save_profile'", source)
        for endpoint in ("pair/create", "pair/claim"):
            self.assertRegex(source, rf"await saveProfile\(\);\s+const \w+ = await identityRequest\('{endpoint}'")
        self.assertIn('form[data-peer-profile]', source)

    def test_saving_bridge_launches_hidden_hud_when_disconnected(self):
        with tempfile.TemporaryDirectory() as td, \
             patch.object(cockpit_identity_api, "sys", SimpleNamespace(modules={})), \
             patch.dict(os.environ, {"JARVIS_DISABLE_AUTO_HUD_SPAWN": "0", "JARVIS_TEST_MODE": "0"}), \
             patch.object(cockpit_identity_api, "get_identity_data_dir", return_value=Path(td)), \
             patch.object(cockpit_identity_api, "notify_hud_identity_changed", return_value=False), \
             patch("jarvis_ctl.spawn_detached_hud") as spawn:
            result = cockpit_identity_api._save_identity({
                "agent_name": "Nova", "user_title": "Captain", "tenant_bridge_enabled": True,
                "relay_url": "203.0.113.10:18443",
            }, Path(td), Path(td) / ".env")
            spawn.assert_called_once_with(hidden=True)
            self.assertEqual(result["state"]["owner_title"], "Captain")
            self.assertEqual(result["state"]["relay_url"], "http://203.0.113.10:18443")

    def test_live_overview_wakes_stage_and_dormant_stage_draws_once(self):
        folder = ROOT_DIR / "scripts/cockpit_assets"
        stage = (folder / "cockpit_stage.js").read_text(encoding="utf-8")
        config = (folder / "cockpit_config.js").read_text(encoding="utf-8")
        self.assertIn("if (!document.hidden && !stageFrameDrawn) drawStage(false);", stage)
        self.assertIn("cancelAnimationFrame(animReq);", stage)
        self.assertIn("window.syncStageAnimation?.();", config)

    def test_subscription_copy_and_network_vocabulary(self):
        discouraged = re.compile("|".join(("v" + "pn", "\u68af\u5b50", "\u7ffb\u5899")), re.I)
        for lang in ("zh-CN", "en"):
            path = ROOT_DIR / "locales" / lang / "ui.toml"
            text = path.read_text(encoding="utf-8")
            accounts = tomllib.loads(text)["cockpit"]["accounts"]
            hint = accounts["subscription_hint"]
            for term in ("Google AI Pro", "Antigravity", "agy"):
                self.assertIn(term, hint)
            self.assertIn("额度" if lang == "zh-CN" else "quota", hint)
            self.assertNotRegex(text, discouraged)

    def test_update_rebuilds_from_new_engine_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as zip_out:
                zip_out.writestr("release/scripts/build_cockpit.py", "print('new')\n")
                zip_out.writestr("release/app/example.py", "VALUE = 'new'\n")
            with patch.object(updater, "verify_release_manifest", return_value={"status": "unknown"}), \
                 patch.object(updater, "find_python_cli", return_value="test-python"), \
                 patch.object(updater.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as process:
                result = updater.apply_update(root, archive_bytes=archive.getvalue(), restart_hud=False)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["status"], "updated")
            self.assertTrue(result["cockpit_rebuilt"])
            self.assertEqual(process.call_args.args[0], ["test-python", str(root / "scripts/build_cockpit.py")])
            self.assertEqual(process.call_args.kwargs["cwd"], root)
            self.assertEqual((root / "app/example.py").read_text(encoding="utf-8"), "VALUE = 'new'\n")

    def test_replacement_starts_after_standalone_server_closes_socket(self):
        server = Mock(server_port=48000)
        server.restart_requested = True
        lifecycle = Mock()
        lifecycle.attach_mock(server.serve_forever, "serve")
        lifecycle.attach_mock(server.server_close, "close")
        with patch.object(cockpit_server, "CockpitHttpServer", return_value=server), \
             patch.object(cockpit_server, "is_cockpit_server_alive", return_value=False), \
             patch.object(cockpit_server, "_spawn_updated_cockpit", lifecycle.replace), \
             patch("scripts.build_cockpit.build_cockpit"), \
             patch.object(cockpit_server.sys, "argv", ["cockpit_server.py", "--serve-only", "--port", "48000"]):
            self.assertEqual(cockpit_server.main(), 0)
        self.assertEqual(lifecycle.mock_calls, [call.serve(poll_interval=0.5), call.close(), call.replace(48000)])

    def test_ensure_mobile_token_never_mutates_root_env_under_isolated_instance(self):
        from app import brain_config, mobile_gateway

        with tempfile.TemporaryDirectory() as td:
            root_env = Path(td) / "root.env"
            inst_dir = Path(td) / "instance"
            inst_dir.mkdir()
            root_env.write_text("JARVIS_MOBILE_TOKEN=keep-root-token\n", encoding="utf-8")
            with patch.dict(os.environ, {"JARVIS_TEST_MODE": "0", "JARVIS_DATA_DIR": str(inst_dir)}, clear=False), \
                 patch.object(mobile_gateway, "load_dotenv"):
                os.environ.pop("JARVIS_ENV_FILE", None)
                os.environ.pop("JARVIS_MOBILE_TOKEN", None)
                tok = mobile_gateway.ensure_mobile_token()
            self.assertTrue(tok)
            self.assertEqual(root_env.read_text(encoding="utf-8"), "JARVIS_MOBILE_TOKEN=keep-root-token\n")
            self.assertIn(f"JARVIS_MOBILE_TOKEN={tok}", (inst_dir / ".env").read_text(encoding="utf-8"))

    def test_read_dotenv_map_merges_instance_env_on_public_layout(self):
        from app import brain_config

        with tempfile.TemporaryDirectory() as td:
            fake_root = Path(td)
            inst = fake_root / "instance"
            inst.mkdir()
            (fake_root / ".env").write_text("DOMESTIC_API_KEY=\nFOO=from_root\n", encoding="utf-8")
            (inst / ".env").write_text("DOMESTIC_API_KEY=sk-from-skill-tree\n", encoding="utf-8")
            with patch.object(brain_config, "ROOT_DIR", fake_root), \
                 patch.object(brain_config, "ENV_FILE", fake_root / ".env"), \
                 patch.object(brain_config, "get_data_dir", return_value=inst), \
                 patch.dict(os.environ, {}, clear=False):
                os.environ.pop("JARVIS_ENV_FILE", None)
                merged = brain_config.read_dotenv_map(fake_root / ".env")
            self.assertEqual(merged["DOMESTIC_API_KEY"], "sk-from-skill-tree")
            self.assertEqual(merged["FOO"], "from_root")

    def test_codex_oauth_suppresses_ie_captures_auth_url_and_supports_cancel(self):
        from scripts import cockpit_cli_bootstrap as boot

        stream = io.BytesIO(
            b"Starting local login server on http://localhost:1455.\n"
            b"https://auth.openai.com/oauth/authorize?client_id=test&redirect_uri=http%3A%2F%2F127.0.0.1%3A1455\n"
        )
        fake_proc = SimpleNamespace(pid=99999, returncode=0, stdout=stream, wait=Mock(return_value=0), kill=Mock())
        captured_urls: list[str] = []
        captured_env: dict[str, str] = {}

        def fake_popen(args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return fake_proc

        with patch.object(boot, "open_modern_browser", return_value=True) as open_mod:
            st, _ = boot.run_codex_oauth_login(fake_popen, ["codex.cmd"], {"PATH": "x"}, on_url=captured_urls.append)

        self.assertEqual(st, "done")
        self.assertEqual(captured_env.get("BROWSER"), "none")
        self.assertEqual(len(captured_urls), 1)
        self.assertTrue(captured_urls[0].startswith("https://auth.openai.com/oauth/authorize"))
        open_mod.assert_called_once_with(captured_urls[0])

        with patch.object(cockpit_server, "cancel_oauth_proc", return_value=True) as cancel_mock:
            cockpit_server._set_oauth_flow("codex", "running", "waiting", auth_url=captured_urls[0])
            res = cockpit_server.launch_oauth_terminal("cancel_codex")
        self.assertEqual(res["status"], "idle")
        cancel_mock.assert_called_once_with("codex")
        self.assertEqual(cockpit_server.get_oauth_flows_snapshot()["codex"]["status"], "idle")
