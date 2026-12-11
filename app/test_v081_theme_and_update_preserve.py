"""Regression tests for theme isolation and release update preservation."""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.hud_theme import HUD_THEMES, _HudTheme
from app.hud_widgets import _HudChatWidgets
from app.self_evolve_bridge import EvolutionBridge
from app.tools import execute_structured_tool, get_api_tool_schemas
from core import proc as jarvis_proc
from core import release_integrity as release, updater
from core.paths import ROOT_DIR
from core.user_theme import RESET_FILENAME, THEME_FILENAME, build_theme_from_spec
from scripts.build_cockpit import build_cockpit
from scripts.export_public_repo import _skip

HUD = "app/hud_theme.py"
CSS = "scripts/cockpit_assets/cockpit_base.css"
ENGINE = "app/local_example.py"
TAG = "refs/tags/jarvis-release-base"
BASE = "LOCAL = 1\n\n# First separator\n\n# Second separator\n\nUPSTREAM = 1\n"


class ThemeAndUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp / "installed"
        self.data = self.root / "instance"
        self.theme = self.data / THEME_FILENAME
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_ENV_FILE": "", "JARVIS_DATA_DIR": str(self.data),
        }))
        self.key = Ed25519PrivateKey.generate()
        self.public = self.key.public_key().public_bytes_raw().hex()
        self.enterContext(mock.patch.object(
            updater, "verify_release_manifest",
            side_effect=lambda root: release.verify_release_manifest(root, pubkey_hex=self.public),
        ))

    def write(self, root, rel, text):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def sign(self, root):
        secret = self.key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption(),
        )
        return release.sign_release_manifest(root, version="0.8.1-test", private_key_bytes=secret)

    def update(self, files):
        incoming = self.temp / f"release_{len(list(self.temp.glob('release_*')))}"
        for rel, content in files.items():
            self.write(incoming, rel, content)
        self.sign(incoming)
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            for path in incoming.rglob("*"):
                if path.is_file():
                    archive.write(path, "release/" + path.relative_to(incoming).as_posix())
            archive.writestr("release/instance/custom_theme.json", '{"reset": true}')
        result = updater.apply_update(self.root, archive_bytes=raw.getvalue(), restart_hud=False)
        self.assertTrue(result["ok"], result)
        return result, incoming

    def engine_palettes(self):
        files = {rel: (ROOT_DIR / rel).read_text(encoding="utf-8") for rel in (HUD, CSS)}
        for rel, source in files.items():
            self.write(self.root, rel, source)
        return files

    def backup(self, name, files, mtime):
        backup = self.root / "build" / ("backup_" + name)
        for rel, source in files.items():
            self.write(backup, rel, source)
        os.utime(backup, (mtime, mtime))

    def theme_value(self):
        return json.loads(self.theme.read_text(encoding="utf-8"))

    def assert_rendered(self, hex_color):
        hud = _HudTheme()
        hud._select_theme("standard")
        self.assertEqual(hud.THEME["primary"].upper(), hex_color)
        self.assertIsInstance(hud.THEME["orb_depth"], tuple)
        self.assertEqual(len(hud.THEME["orb_depth"]), 7)
        hud._select_theme("sovereign")
        self.assertEqual(hud.THEME, HUD_THEMES["sovereign"])
        page = build_cockpit(data_dir=self.data).read_text(encoding="utf-8")
        self.assertRegex(page, rf'(?i):root\[data-theme="standard"\]\s*\{{[^}}]*--pri:\s*{hex_color};')

    def test_already_updated_install_recovers_newest_custom_backup(self):
        originals = self.engine_palettes()
        self.sign(self.root)
        hud = originals[HUD].replace('"primary": "#7DD3FC"', '"primary": "#FF75B5"', 1)
        css = originals[CSS].replace("--pri: #7dd3fc", "--pri: #ff75b5", 1)
        self.backup("20261207T082000", {HUD: hud, CSS: css}, 50)
        self.backup("20261207T090000", {HUD: hud.replace("#FF75B5", "#FFAAAA")}, 40)
        self.backup("20261207T092000", originals, 60)
        self.assertFalse(self.theme.exists())
        self.update(originals)
        self.assertEqual(self.theme_value()["hud"]["primary"], "#FF75B5")
        self.assertEqual(self.theme_value()["cockpit"]["--pri"], "#ff75b5")
        self.assert_rendered("#FF75B5")

    def test_update_rescues_palette_only_from_signed_zip_install_without_git(self):
        originals = self.engine_palettes()
        self.sign(self.root)
        self.write(self.root, HUD, originals[HUD].replace('"primary": "#7DD3FC"', '"primary": "#FF69B4"', 1))
        next_hud = originals[HUD] + "\n# Official code change.\n"
        result, _ = self.update({**originals, HUD: next_hud})
        self.assertEqual(result["conflict_backups"], [])
        self.assertEqual(self.theme_value()["hud"]["primary"], "#FF69B4")
        self.assertEqual((self.root / HUD).read_text(encoding="utf-8"), next_hud)

    def test_build_alone_rescues_a_single_surface_and_fills_its_companion(self):
        originals = self.engine_palettes()
        self.backup("20261207T082000", {
            CSS: originals[CSS].replace("--pri: #7dd3fc", "--pri: #ff69b4", 1),
        }, 50)
        page = build_cockpit(data_dir=self.data).read_text(encoding="utf-8")
        self.assertIn("--pri: #ff69b4;", page)
        self.assertEqual(self.theme_value()["hud"]["primary"], "#FF69B4")
        self.assert_rendered("#FF69B4")

    def test_tool_and_desktop_or_wechat_wish_persist_then_reset(self):
        originals = self.engine_palettes()
        self.sign(self.root)
        self.backup("20261207T082000", {
            HUD: originals[HUD].replace('"primary": "#7DD3FC"', '"primary": "#FF77BB"', 1),
        }, 50)
        schemas = get_api_tool_schemas(user_text="请把桌面端的配色切到紫色", data_dir=self.data)
        self.assertIn("theme_customize", {item["function"]["name"] for item in schemas})
        result = execute_structured_tool("theme_customize", {"color": "#AB72EF"}, data_dir=self.data)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.theme_value()["hud"]["primary"], "#AB72EF")
        editor = mock.AsyncMock()
        bridge = EvolutionBridge(editor, repo_root=self.root)
        desktop = SimpleNamespace(name="desktop", pending_evolution=None)
        mobile = SimpleNamespace(name="mobile", pending_evolution=None)
        reply = asyncio.run(bridge.handle(desktop, "给我把主题改成粉色系的，桌面端、总览舱等等"))
        self.assertIn("#FF69B4", reply)
        self.update(originals)
        self.assert_rendered("#FF69B4")
        self.assertIn("已恢复", asyncio.run(bridge.handle(mobile, "恢复默认主题")))
        self.assertFalse(self.theme.exists())
        marker = self.data / RESET_FILENAME
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), {"reset": True})
        self.update(originals)
        self.assert_rendered("#7DD3FC")
        self.assertFalse(self.theme.exists())
        editor.assert_not_called()

    def test_structural_theme_wish_uses_evolution(self):
        bridge = EvolutionBridge(mock.AsyncMock(), repo_root=self.root)
        session = SimpleNamespace(name="desktop", pending_evolution=None)
        request = "给我把主题改成粉色系的，并调整聊天窗布局和字体"
        with mock.patch.object(bridge, "_draft", new_callable=mock.AsyncMock) as draft:
            asyncio.run(bridge.handle(session, request))
        draft.assert_awaited_once_with(session, request.replace("，", ","))
        with mock.patch.object(bridge, "_draft", new_callable=mock.AsyncMock) as draft:
            asyncio.run(bridge.handle(session, "把总览舱布局改成双栏"))
        draft.assert_awaited_once_with(session, "把总览舱布局改成双栏")
        self.assertFalse(self.theme.exists())

    def test_hud_configuration_watcher_rethemes_on_file_changes(self):
        watcher = SimpleNamespace(
            _theme_name="standard", _brain_lit=False, _is_brain_lit=lambda: False,
            _refresh_peer_profile=mock.Mock(), _retheme=mock.Mock(),
        )
        with mock.patch("app.hud_widgets.load_dotenv"):
            _HudChatWidgets._reload_hud_config(watcher)
            self.write(self.data, THEME_FILENAME, json.dumps(build_theme_from_spec("pink")))
            _HudChatWidgets._reload_hud_config(watcher)
            _HudChatWidgets._reload_hud_config(watcher)
        watcher._retheme.assert_called_once_with("standard")

    def test_instance_theme_is_excluded_from_exports_and_release_inventory(self):
        for rel in (THEME_FILENAME, f"instance/{THEME_FILENAME}", f"app/{THEME_FILENAME}",
                    f"scripts/{RESET_FILENAME}"):
            self.write(self.root, rel, "{}")
            self.assertTrue(_skip(rel))
        self.write(self.root, ENGINE, BASE)
        self.assertEqual(set(self.sign(self.root)["files"]), {ENGINE})

    def git(self, *args):
        return jarvis_proc.run(
            [self.git_exe, "-c", "core.autocrlf=false", "-c", "user.name=Test",
             "-c", "user.email=test@example.com", *args],
            cwd=self.root, capture_output=True, check=True, timeout=15,
        ).stdout

    def initialize_git(self, files):
        self.git_exe = shutil.which("git")
        if not self.git_exe:
            self.skipTest("Git CLI required")
        for rel, content in files.items():
            self.write(self.root, rel, content)
        self.sign(self.root)
        self.git("init", "-b", "main", "--template=")
        self.git("add", "--all")
        self.git("commit", "-m", "Official initial release")
        self.git("tag", "jarvis-golden-init")

    def test_update_merges_customization_and_uses_exact_official_tree_next_time(self):
        self.initialize_git({ENGINE: BASE})
        modified = BASE.replace("LOCAL = 1", "LOCAL = 9")
        local_path = self.write(self.root, ENGINE, modified)
        self.git("add", ENGINE)
        self.git("commit", "-m", "Self-evolve customization")
        head = self.git("rev-parse", "HEAD")
        index_tree = self.git("write-tree")
        for version in (2, 3):
            upstream = BASE.replace("UPSTREAM = 1", f"UPSTREAM = {version}")
            result, incoming = self.update({ENGINE: upstream})
            self.assertEqual(result["preserved_files"], [ENGINE])
            self.assertEqual(result["conflict_backups"], [])
            self.assertEqual(local_path.read_text(encoding="utf-8"), upstream.replace("LOCAL = 1", "LOCAL = 9"))
            official = {ENGINE, release.MANIFEST_FILENAME, release.SIG_FILENAME, release.SIG_ALIAS_FILENAME}
            self.assertEqual(set(self.git("ls-tree", "-r", "--name-only", TAG).decode("utf-8").splitlines()), official)
            for rel in official:
                self.assertEqual(self.git("show", f"{TAG}:{rel}"), (incoming / rel).read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("write-tree"), index_tree)

    def test_conflict_and_python_ast_failure_fall_back_to_official_with_backups(self):
        another = "app/ast_example.py"
        self.initialize_git({ENGINE: BASE, another: BASE})
        edits = {ENGINE: BASE.replace("UPSTREAM = 1", "UPSTREAM = 9"),
                 another: BASE.replace("LOCAL = 1", "LOCAL = eval('9')")}
        for rel, modified in edits.items():
            self.write(self.root, rel, modified)
        upstream = BASE.replace("UPSTREAM = 1", "UPSTREAM = 2")
        result, _ = self.update({ENGINE: upstream, another: upstream})
        self.assertEqual(result["preserved_files"], [])
        self.assertEqual(set(result["conflict_backups"]), set(edits))
        backups = list((self.root / "build").glob("preserved_local_*"))
        self.assertEqual(len(backups), 1)
        for rel, modified in edits.items():
            self.assertEqual((self.root / rel).read_text(encoding="utf-8"), upstream)
            self.assertEqual((backups[0] / rel).read_text(encoding="utf-8"), modified)

    def test_update_rescues_palette_and_preserves_structural_css_changes(self):
        originals = self.engine_palettes()
        self.initialize_git(originals)
        local_hud = originals[HUD].replace('"primary": "#7DD3FC"', '"primary": "#FF69B4"', 1)
        pink_css = originals[CSS].replace("--pri: #7dd3fc", "--pri: #ff69b4", 1)
        local_css = pink_css.replace("height: 58px; padding:", "height: 62px; padding:", 1)
        self.write(self.root, HUD, local_hud)
        self.write(self.root, CSS, local_css)
        official_css = originals[CSS] + "\n.updated-class { display: block; }\n"
        result, _ = self.update({**originals, CSS: official_css})
        self.assertEqual(result["preserved_files"], [CSS])
        self.assertEqual(result["conflict_backups"], [])
        self.assertEqual(self.theme_value()["hud"]["primary"], "#FF69B4")
        installed = (self.root / CSS).read_text(encoding="utf-8")
        self.assertIn("height: 62px; padding:", installed)
        self.assertIn(".updated-class", installed)
        self.assertIn("--pri: #7dd3fc", installed)
        self.assertEqual((self.root / HUD).read_text(encoding="utf-8"), originals[HUD])

    def test_radar_sovereign_only_and_zip_update_check_bubble(self):
        from scripts.build_cockpit import build_cockpit_html

        self.write(self.root, "app/main.py", "x = 1\n")
        self.sign(self.root)
        (self.data / ".env").parent.mkdir(parents=True, exist_ok=True)
        (self.data / ".env").write_text("", encoding="utf-8")
        std_html = build_cockpit_html(live_server=True, theme="standard", data_dir=self.data,
                                      env_path=self.data / ".env", config_path=self.data / "brain.json")
        sov_html = build_cockpit_html(live_server=True, theme="sovereign", data_dir=self.data,
                                      env_path=self.data / ".env", config_path=self.data / "brain.json")
        self.assertRegex(std_html, r'id="radarBellBtn"[^>]* hidden>')
        self.assertNotRegex(sov_html, r'id="radarBellBtn"[^>]* hidden>')
        self.assertIn("autoCheckCockpitUpdate", std_html)
        self.assertIn("updateToastBubble", std_html)

        commit_payload = json.dumps({
            "sha": "a" * 40,
            "commit": {"committer": {"date": "2026-12-07T14:00:00Z"}, "message": "fix(v0.8.2): auto update bubble"},
        }).encode("utf-8")
        same_manifest = (self.root / release.MANIFEST_FILENAME).read_bytes()
        with mock.patch.object(updater, "_download", side_effect=[commit_payload, same_manifest]):
            up_same = updater.check_for_updates(self.root)
        self.assertTrue(up_same["ok"])
        self.assertFalse(up_same["update_available"])

        newer_manifest = json.dumps({"version": "0.8.2-beta", "files": {"app/other.py": "1" * 64}}).encode("utf-8")
        with mock.patch.object(updater, "_download", side_effect=[commit_payload, newer_manifest]):
            up_new = updater.check_for_updates(self.root)
        self.assertTrue(up_new["update_available"])
        self.assertEqual(up_new["remote_version"], "0.8.2-beta")


if __name__ == "__main__":
    unittest.main()
