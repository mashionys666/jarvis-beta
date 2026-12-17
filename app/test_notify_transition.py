"""Offline transition checks for private pushes, settings reload and alarm visibility."""

import http.cookiejar
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

from app import hud_orb_mode as orb
from core import arch_graph, bg_tasks, settings, skill_nodes, skill_registry
from core.wecom_recipient import recipient_error
from scripts import cockpit_server


class Isolated(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.env = self.folder / ".env"
        env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "WINDIR", "COMSPEC") if k in os.environ}
        env.update(JARVIS_DATA_DIR=str(self.folder), JARVIS_ENV_FILE=str(self.env), JARVIS_LANG="en",
                   JARVIS_TEST_MODE="1", JARVIS_DISABLE_CLI_DETECT="1", JARVIS_IDENTITY_ANCHOR_PATH="off")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(settings, "_INITIAL_EXTERNAL_ENV", set(env)))
        for name in ("_DOTENV_MTIMES", "_DOTENV_FILE_IDS", "_DOTENV_VALUES", "_DOTENV_MANAGED_KEYS"):
            self.enterContext(patch.object(settings, name, {}))
        self.enterContext(patch.object(skill_nodes, "detect_cli_brains", return_value={"agy": False, "codex": False}))


class WeComTransition(Isolated):
    def setUp(self):
        super().setUp()
        self.env.write_text("# preserved\nWECOM_CORP_ID=demo\nWECOM_AGENT_ID=101\nWECOM_SECRET=demo_secret\n"
                            "WECOM_ALLOW_USER=private_member\nWECOM_TO_USER=@all\n", encoding="utf-8")
        self.http = self.enterContext(patch.object(skill_nodes, "_http", return_value=(
            200, {"errcode": 0, "access_token": "test-only"})))

    def test_rejects_multiple_or_other_recipients_without_rewriting_anything(self):
        original = self.env.read_bytes()
        for user in ("", "@all", "@ALL", "private_member|other", "second", "x\nY=1", "x" * 129):
            self.assertTrue(recipient_error(user, "private_member"))
            result = skill_registry.save_skill_config("notify.push", {"WECOM_TO_USER": user, "WECOM_SECRET": "other"})
            self.assertFalse(result["ok"])
            self.assertEqual(self.env.read_bytes(), original)
        for user in ("a|b", "a,b", "a;b", "a b", "@All"):
            self.assertTrue(recipient_error(user))
        self.assertFalse(recipient_error("private_member"))
        self.http.assert_not_called()

    def test_legacy_config_guides_in_place_and_reload_uses_the_same_recipient(self):
        self.env.write_text(self.env.read_text(encoding="utf-8") + "WECOM_TO_USER=@all\n", encoding="utf-8")
        original = self.env.read_bytes()
        for sid in ("notify.push", "wechat.duplex"):
            detail = skill_registry.get_skill_detail(sid, "zh-CN")
            self.assertIn("UserID", detail["summary"])
            self.assertIn("WECOM_TO_USER", {f["key"] for f in detail["fields"]})
        self.assertFalse(skill_registry.is_skill_lit("notify.push"))
        self.assertFalse(skill_registry.probe_skill("notify.push", "en")["ok"])
        self.http.assert_not_called()
        self.assertEqual(original, self.env.read_bytes())
        result = arch_graph.save_skill_config_safe("notify.push", {"WECOM_TO_USER": "private_member"})
        self.assertTrue(result["ok"])
        self.assertNotIn("private_member", json.dumps(result))
        self.assertNotIn("@all", self.env.read_text(encoding="utf-8"))
        self.assertIn("# preserved", self.env.read_text(encoding="utf-8"))
        settings.load_dotenv()
        self.assertEqual(os.environ.get("WECOM_TO_USER"), "private_member")
        self.assertTrue(skill_registry.probe_skill("notify.push", "en")["ok"])
        self.http.assert_called_once()
        self.assertIn("/cgi-bin/gettoken?", self.http.call_args.args[0])
        self.assertFalse(self.http.call_args.kwargs["allow_redirects"])

    def test_no_http_secrets_and_no_automatic_proxy_change(self):
        text = self.env.read_text(encoding="utf-8").replace("@all", "private_member")
        self.env.write_text(text + "WECOM_PROXY_URL=http://relay.invalid\n", encoding="utf-8")
        original = self.env.read_bytes()
        result = skill_registry.probe_skill("notify.push", "en")
        self.assertFalse(result["ok"])
        self.assertIn("HTTPS", result["message"])
        self.assertEqual(self.env.read_bytes(), original)
        self.http.assert_not_called()

    def test_other_channels_survive_legacy_wecom_and_empty_defaults(self):
        self.env.write_text("WECOM_TO_USER=@all\n", encoding="utf-8")
        self.assertEqual(skill_registry.get_skill_detail("notify.push", "en")["state"], "DORMANT")
        self.env.write_text("WECOM_TO_USER=@all\nWECOM_CORP_ID=demo\n", encoding="utf-8")
        result = skill_registry.save_skill_config("notify.push", {"PUSHPLUS_TOKEN": "x" * 24})
        self.assertTrue(result["lit"])
        self.assertIn("UserID", result["skill"]["summary"])
        self.http.assert_not_called()

    def test_stale_startup_override_does_not_pretend_to_save(self):
        original = self.env.read_bytes()
        with patch.dict(os.environ, WECOM_TO_USER="@all"), patch.object(
            settings, "_INITIAL_EXTERNAL_ENV", settings._INITIAL_EXTERNAL_ENV | {"WECOM_TO_USER"}
        ):
            result = skill_registry.save_skill_config("notify.push", {"WECOM_TO_USER": "private_member"})
        self.assertFalse(result["ok"])
        self.assertEqual(self.env.read_bytes(), original)

    def test_probe_rejects_invalid_edit_before_testing_old_config_then_reloads_hud(self):
        # Non-default profile exercises the portable configuration path and dashboard API.
        self.enterContext(patch.object(arch_graph, "_is_default_env", return_value=False))
        self.enterContext(patch.object(cockpit_server, "maybe_trigger_background_radar_check"))
        self.enterContext(patch.object(cockpit_server, "append_blackbox"))
        self.enterContext(patch.object(cockpit_server, "_refresh_static_cockpit_html_safe"))
        reload_hud = self.enterContext(patch.object(cockpit_server, "notify_hud_identity_changed"))
        tcp = self.enterContext(patch.object(arch_graph, "_tcp_check", return_value=(True, "ok")))
        server = self.enterContext(cockpit_server.CockpitHttpServer(
            ("127.0.0.1", 0), auth_manager=cockpit_server.CockpitAuthManager(self.folder / "auth.json"),
            config_path=self.folder / "config.json", env_path=self.env, enable_auto_shutdown=False))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                           urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def post(path, body):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/" + path,
                                         data=json.dumps(body).encode(),
                                         headers={"X-Cockpit-Req": "1", "Content-Type": "application/json"})
            try:
                response = opener.open(req, timeout=8)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                return response.code, json.load(response)

        self.assertEqual(post("auth/setup", {"password": "demo-pass-001"})[0], 200)
        request = {"skill_id": "notify.push", "values": {"WECOM_TO_USER": "@all"}}
        self.assertEqual(post("skills/probe", request)[0], 400)
        tcp.assert_not_called()
        reload_hud.assert_not_called()
        request["values"].update(WECOM_TO_USER="private_member", WECOM_PROXY_URL="https://relay.invalid")
        status, result = post("skills/probe", request)
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertNotIn("private_member", json.dumps(result))
        self.assertNotIn("relay.invalid", json.dumps(result))
        self.assertIn("WECOM_TO_USER=private_member", self.env.read_text(encoding="utf-8"))
        reload_hud.assert_called_once_with(self.folder, action="RELOAD_CONFIG")
        self.assertEqual(tcp.call_args.args[0], "relay.invalid")


class AlarmVisibility(Isolated):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("app.hud_alerts.get_agent_display_name", return_value="Assistant"))
        self.fullscreen = self.enterContext(patch.object(orb.win32, "fullscreen_busy", return_value=False))
        self.hud = Mock(_ui_lang="en", _visible=False, _minimizing=False)
        self.hud._peer_tooltip.return_value = "Ready"
        self.mode = orb.HudOrbMode(self.hud)
        self.mode._transition.state = "orb"
        self.mode.status_voice.enabled = True
        bg_tasks.enqueue_bg_notification("private detail", notification_id="alarm:demo:1")
        bg_tasks.enqueue_bg_notification("other text", notification_id="routine:1")

    def test_orb_shows_anonymous_alarm_once_without_draining_the_outbox(self):
        self.assertFalse(self.mode.suspended)
        self.mode._poll_background(100)
        self.mode._poll_background(101)
        self.assertEqual(self.mode._display_unread, 1)
        self.hud._tray.notify.assert_called_once()
        body = self.hud._tray.notify.call_args.args[1]
        self.assertIn("reminder", body)
        self.assertNotIn("private detail", body)
        self.assertEqual(len(bg_tasks.drain_bg_notifications()), 2)

    def test_fullscreen_and_dnd_hold_badge_and_never_replay_a_toast(self):
        self.fullscreen.return_value = True
        self.mode._poll_background(100)
        self.assertEqual(self.mode._display_unread, 0)
        self.fullscreen.return_value = False
        self.mode.dnd = True
        bg_tasks.enqueue_bg_notification("second detail", notification_id="alarm:demo:2")
        self.mode._poll_background(101)
        self.assertEqual(self.mode._display_unread, 0)
        self.mode.dnd = False
        self.mode._sync_alert_visibility(animate=False)
        self.mode._poll_background(102)
        self.assertEqual(self.mode._display_unread, 2)
        self.hud._tray.notify.assert_not_called()

    def test_alerts_off_still_leaves_the_reminder_for_chat(self):
        self.mode.status_voice.enabled = False
        self.mode._poll_background(100)
        self.assertEqual(self.mode._display_unread, 0)
        self.hud._tray.notify.assert_not_called()
        self.assertEqual(bg_tasks.drain_bg_notifications()[0]["text"], "private detail")
