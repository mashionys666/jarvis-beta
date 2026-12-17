"""Personal palettes must stay isolated from identity, shipped colors and each other."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.hud_theme import HUD_THEMES, _HudTheme
from app.self_evolve_bridge import EvolutionBridge
from app.tools import execute_structured_tool, get_api_tool_schemas
from core.user_theme import (
    RESET_FILENAME, THEME_FILENAME, get_custom_hud_overrides, render_custom_cockpit_css,
    set_custom_theme,
)


class PersonalThemeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "instance"
        self.data.mkdir()
        self.path = self.data / THEME_FILENAME
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data),
            "JARVIS_ENV_FILE": str(self.data / ".env"), "JARVIS_CONFIG_TOML": str(self.data / "config.toml"),
            "JARVIS_DISABLED_TOOLS": "",
        }))
        self.creator = self.enterContext(mock.patch("core.theme.is_creator_active", return_value=False))
        self.rebuild = self.enterContext(mock.patch("scripts.build_cockpit.build_cockpit"))
        self.editor = mock.AsyncMock()
        self.bridge = EvolutionBridge(self.editor, repo_root=self.root)

    def request(self, text):
        session = SimpleNamespace(name="desktop", pending_evolution=None)
        return asyncio.run(self.bridge.handle(session, text))

    def test_one_turn_palette_changes_live_theme_only_and_survives_a_fresh_hud(self):
        set_custom_theme("pink", self.data)
        self.creator.return_value = True
        reply = self.request("请把主题改成金色搭配 #70cbe6 渐变")
        self.assertIn("#70CBE6", reply)
        self.rebuild.assert_called_once_with(data_dir=self.data)
        self.editor.assert_not_called()
        hud = _HudTheme()
        hud._select_theme("sovereign")
        self.assertEqual((hud.THEME["primary"], hud.THEME["accent"]), ("#F7C95C", "#70CBE6"))
        hud._select_theme("standard")
        self.assertEqual(hud.THEME["primary"], "#FF69B4")
        rendered = render_custom_cockpit_css(self.data)
        standard, creator = rendered.split(':root[data-theme="sovereign"]')
        self.assertIn("--pri: #FF69B4;", standard)
        self.assertNotIn("#70CBE6", standard)
        self.assertIn("--acc: #70CBE6;", creator)
        self.assertIn("--c-g1: 112,203,230;", creator)

        self.assertIn("#7DD3FC", self.request("把主题换成深空蓝"))
        self.assertIn("已恢复", self.request("reset the theme"))
        hud._select_theme("sovereign")
        self.assertEqual(hud.THEME, HUD_THEMES["sovereign"])
        self.assertNotIn("sovereign", render_custom_cockpit_css(self.data))
        self.assertEqual(get_custom_hud_overrides(self.data)["primary"], "#FF69B4")

    def test_creator_first_preserves_legacy_standard_and_respects_reset_marker(self):
        backup = self.root / "build/backup_1/app/hud_theme.py"
        backup.parent.mkdir(parents=True)
        backup.write_text('HUD_THEMES = {"standard": {"primary": "#CA75C1"}}', encoding="utf-8")
        set_custom_theme("gold", self.data, theme_name="sovereign", accent="#72DECA")
        self.assertEqual(get_custom_hud_overrides(self.data)["primary"], "#CA75C1")
        set_custom_theme("default", self.data)
        self.assertEqual(get_custom_hud_overrides(self.data, theme_name="sovereign")["accent"], "#72DECA")
        set_custom_theme("reset", self.data, theme_name="sovereign")
        self.assertFalse(self.path.exists())
        self.assertTrue((self.data / RESET_FILENAME).exists())
        self.assertEqual(get_custom_hud_overrides(self.data)["primary"], "#7DD3FC")

    def test_unresolved_color_mix_goes_to_model_not_source_editor(self):
        text = "帮我把主题换成像黄昏海面的渐变配色"
        self.assertIsNone(self.request(text))
        self.editor.assert_not_called()
        self.assertFalse(self.path.exists())
        tools = get_api_tool_schemas(data_dir=self.data, user_text=text)
        tool = next(item["function"] for item in tools if item["function"]["name"] == "theme_customize")
        self.assertIn("accent", tool["parameters"]["properties"])
        args = {"color": "#F0C975", "accent": "#82CACC"}
        result = execute_structured_tool("theme_customize", args, data_dir=self.data)
        self.assertTrue(result["ok"], result)
        self.assertIn("#82CACC", result["output"])
        self.assertEqual(get_custom_hud_overrides(self.data, theme_name="sovereign"), {})

    def test_shortcuts_and_model_share_security_checks(self):
        with mock.patch.dict(os.environ, {"JARVIS_DISABLED_TOOLS": "theme_customize"}):
            self.assertIn("不可用", self.request("set theme to gold with purple accents"))
        for args in ({"accent": "#AABBCC"}, {"color": "#77BBAA", "preset": "pink"},
                     {"action": "reset", "accent": "#AA77BB"}, {"preset": "default", "accent": "#AA77BB"},
                     {"preset": "gold", "theme_name": "sovereign"}, {"preset": "gold", "accent": "url(x)"}):
            result = execute_structured_tool("theme_customize", args, data_dir=self.data)
            self.assertFalse(result["ok"], args)
        self.assertFalse(self.path.exists())
        self.assertFalse((self.data / RESET_FILENAME).exists())
        self.rebuild.assert_not_called()

    def test_damaged_creator_data_does_not_inject_styles_or_trigger_identity(self):
        from scripts.cockpit_inbox_api import build_public_overview_payload

        self.path.write_text(json.dumps({
            "sovereign": {
                "hud": {"primary": "red", "orb_depth": ["#123456"], "token": "#778899"},
                "cockpit": {"--pri": "#12345", "--acc": "#123456;}</style>", "--c-g1": "450,22,33"},
            },
        }), encoding="utf-8")
        self.assertEqual(render_custom_cockpit_css(self.data), "")
        self.assertEqual(get_custom_hud_overrides(self.data, theme_name="sovereign"), {})
        snapshot = build_public_overview_payload(data_dir=self.data, activity_only=True)
        self.assertEqual(snapshot, {"recent_tool_calls": [], "user_theme_css": ""})
        self.creator.assert_not_called()

    def test_open_cockpit_gets_filtered_colors_and_cached_html_expires_on_reset(self):
        from scripts.cockpit_inbox_api import build_public_overview_payload
        from scripts.cockpit_server import CockpitHttpServer

        server = SimpleNamespace(
            effective_data_dir=self.data, config_path=self.data / "config.json", env_path=self.data / ".env",
            _html_lock=threading.Lock(), _html_cache=None,
        )
        with mock.patch("scripts.build_cockpit.build_cockpit_html", side_effect=["base", "mixed", "reset"]):
            self.assertEqual(CockpitHttpServer.build_live_html(server, "en"), "base")
            self.assertEqual(CockpitHttpServer.build_live_html(server, "en"), "base")
            set_custom_theme("gold", self.data, accent="#B087F9", theme_name="sovereign")
            self.assertEqual(CockpitHttpServer.build_live_html(server, "en"), "mixed")
            snapshot = build_public_overview_payload(data_dir=self.data, activity_only=True)
            self.assertIn("--acc: #B087F9;", snapshot["user_theme_css"])
            self.assertNotIn("theme", snapshot)
            set_custom_theme("reset", self.data, theme_name="sovereign")
            self.assertEqual(CockpitHttpServer.build_live_html(server, "en"), "reset")
        with mock.patch("core.user_theme.rescue_legacy_theme") as rescue:
            snapshot = build_public_overview_payload(data_dir=self.data, activity_only=True)
            self.assertEqual(snapshot["user_theme_css"], "")
            rescue.assert_not_called()
