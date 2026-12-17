"""Regression coverage for the v0.8.5 launchers and Cockpit setup guides."""

import ast
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from app import brain_config, policy, runners
from core import proc as jarvis_proc
from core.bootstrap import save_icebreaker_answers
from core.identity import get_agent_profile
from core.paths import ROOT_DIR
from core.skill_guides import MAX_GUIDE_IMAGE_BYTES, get_all_skill_guides, get_skill_guide, resolve_guide_image_path
from core.skill_nodes import SKILL_NODES
from scripts import cockpit_inbox_api, cockpit_server, export_public_repo

_BANNED = re.compile(
    r"SQLite|FTS5|冷启动预算|/245 行|熔断|沙箱|认主|认父|生父|创世血脉|胶囊|Capsules|[V]PN|梯[子]|翻[墙]|2FA|动态口令验证器",
    re.IGNORECASE,
)
_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c02"
    "0000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082"
)


class ZeroFlashTests(unittest.TestCase):
    def test_subprocess_flags_in_windows_launch_paths(self):
        expected = {
            "app/tools.py", "core/updater.py", "scripts/remind_ctl.py", "scripts/cockpit_lifecycle.py",
            "scripts/cockpit_cli_bootstrap.py", "scripts/export_public_repo.py",
        }
        covered = set()
        for package in ("app", "core", "scripts"):
            for path in (ROOT_DIR / package).rglob("*.py"):
                rel = path.relative_to(ROOT_DIR).as_posix()
                if rel not in expected:
                    continue
                covered.add(rel)
                tree = ast.parse(path.read_text(encoding="utf-8"))
                calls = [
                    call for call in ast.walk(tree)
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and isinstance(call.func.value, ast.Name) and call.func.value.id in {"jarvis_proc", "subprocess"}
                    and call.func.attr in {"run", "popen", "Popen"}
                ]
                if rel == "scripts/remind_ctl.py":
                    # Handoff now runs in-process. Reintroducing an external copy bypasses the signed route.
                    self.assertFalse(calls, rel)
                    self.assertTrue(any(isinstance(call, ast.Call) and ast.unparse(call.func) == "tick_primary_state_sync"
                                        for call in ast.walk(tree)), rel)
                    continue
                self.assertTrue(calls, rel)
                for call in calls:
                    with self.subTest(file=rel, line=call.lineno):
                        self.assertTrue(call.func.value.id == "jarvis_proc" or any(
                            kw.arg == "creationflags"
                            or (kw.arg is None and isinstance(kw.value, ast.Call)
                                and ast.unparse(kw.value.func).endswith("win_subprocess_kwargs"))
                            for kw in call.keywords
                        ))
                        if rel == "scripts/cockpit_lifecycle.py":
                            self.assertNotIn("DETACHED_PROCESS", ast.unparse(call))
        self.assertEqual(covered, expected)

    def test_installer_preserves_headless_and_hands_off_interactive(self):
        from core.paths import LAUNCHER

        launcher = (ROOT_DIR / LAUNCHER).read_text(encoding="utf-8")
        self.assertIn("WScript.ScriptFullName", launcher)
        self.assertIn(r"launchers\launch.vbs", launcher)
        self.assertIn(LAUNCHER, export_public_repo.INCLUDE_FILES)
        bootstrap = (ROOT_DIR / "launchers/bootstrap.py").read_text(encoding="utf-8")
        self.assertIn("JARVIS_BOOTSTRAP_HEADLESS", bootstrap)
        self.assertIn("tk.Tk()", bootstrap)

    def test_codex_exec_uses_windows_feature_overrides(self):
        flags = ["-c", "features.shell_snapshot=false", "-c", "features.shell_snapshot_v2=false",
                 "-c", "features.unified_exec_tty=false"]
        persona = SimpleNamespace(text="Test persona")
        with patch.object(policy, "os", SimpleNamespace(name="nt")), patch.object(runners, "compile_persona", return_value=persona):
            self.assertEqual(runners._codex_persona_args("codex")[-len(flags):], flags)
        with patch.object(policy, "os", SimpleNamespace(name="posix")):
            self.assertEqual(policy.codex_windows_exec_args(), [])
        tree = ast.parse((ROOT_DIR / "app/policy.py").read_text(encoding="utf-8"))
        target = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_ephemeral_codex")
        self.assertIn("*codex_windows_exec_args()", ast.unparse(target))

    def test_codex_prefers_real_node_entry_point(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shim, node = root / "codex.cmd", root / "node.exe"
            js = root / "node_modules/@openai/codex/bin/codex.js"
            js.parent.mkdir(parents=True)
            for file in (shim, node, js):
                file.touch()
            with (
                patch.object(brain_config, "refresh_windows_path_env", return_value={"PATH": temp}),
                patch.object(brain_config, "find_managed_codex_cmd", return_value=None),
                patch.object(brain_config.shutil, "which", return_value=str(shim)),
                patch.object(brain_config, "find_node_exe", return_value=str(node)) as find_node,
            ):
                self.assertEqual(brain_config._find_codex_cmd(root), [str(node), str(js)])
                find_node.assert_called_once_with(data_dir=root)
                find_node.return_value = str(root / "missing-node.exe")
                self.assertEqual(brain_config._find_codex_cmd(root), [str(shim)])
                find_node.reset_mock()
                with patch.object(brain_config.shutil, "which", return_value="codex.cmd"):
                    self.assertEqual(brain_config._find_codex_cmd(root), ["codex.cmd"])
                find_node.assert_not_called()

    def test_chinese_presets_and_custom_title(self):
        with (ROOT_DIR / "locales/zh-CN/ui.toml").open("rb") as source:
            locale = tomllib.load(source)
        icebreaker = locale["cockpit"]["onboarding"]
        self.assertEqual(icebreaker["owner_title_presets"], "Sir|Boss")
        self.assertEqual(icebreaker["custom"], "也可以输入自己的答案")
        with tempfile.TemporaryDirectory() as temp:
            instance = Path(temp)
            save_icebreaker_answers({"owner_title": "姐姐"}, data_dir=instance)
            self.assertEqual(get_agent_profile(instance)["owner_title"], "姐姐")


@contextmanager
def guide_cockpit(root):
    with (
        patch.object(cockpit_inbox_api, "ROOT_DIR", root),
        patch.object(cockpit_server, "maybe_trigger_background_radar_check"),
        cockpit_server.CockpitHttpServer(
            ("127.0.0.1", 0), auth_manager=cockpit_server.CockpitAuthManager(auth_file=root / "auth.json"),
            data_dir=root, env_path=root / ".env", config_path=root / "brain_config.json",
            enable_auto_shutdown=False,
        ) as server,
    ):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=5)


class SkillGuideTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.slot = self.root / "docs/guides/notify.push/step_1.png"

    def test_bilingual_guides_cover_all_nodes_and_reference_real_fields(self):
        nodes = {node.id: node for node in SKILL_NODES}
        zh = get_all_skill_guides("zh-CN", root_dir=self.root)
        en = get_all_skill_guides("en", root_dir=self.root)
        self.assertEqual(len(nodes), 12)
        for plans in (zh, en):
            self.assertEqual(plans.keys(), nodes.keys())
            self.assertNotRegex(json.dumps(plans, ensure_ascii=False), _BANNED)
            for skill_id, guide in plans.items():
                with self.subTest(skill_id=skill_id):
                    self.assertEqual(guide["skill_id"], skill_id)
                    self.assertEqual(guide["title"], nodes[skill_id].title[int(plans is en)])
                    self.assertTrue(guide["intro"] and guide["estimated_time"])
                    self.assertNotEqual(zh[skill_id]["intro"], en[skill_id]["intro"])
                    self.assertGreaterEqual(len(guide["steps"]), 3)
                    self.assertGreaterEqual(len(guide["tips"]), 2)
                    for link in guide["links"]:
                        self.assertTrue(link["label"] and link["url"].startswith("https://"))
                    keys = {field.key for field in nodes[skill_id].fields}
                    for number, step in enumerate(guide["steps"], 1):
                        self.assertEqual(step["step"], number)
                        self.assertTrue(step["title"] and step["detail"] and "▸" in step["locator"])
                        self.assertLessEqual(set(step["fields"]), keys)
                        self.assertEqual(step["slot_path"], f"docs/guides/{skill_id}/step_{number}.png")
                        self.assertFalse(step["has_image"])
                        self.assertEqual(step["image_url"], "")

    def test_snapshot_and_ui_source_have_no_banned_words(self):
        for directory in ("locales", "scripts/cockpit_assets"):
            for path in (ROOT_DIR / directory).rglob("*"):
                if path.is_file():
                    self.assertNotRegex(path.read_text(encoding="utf-8"), _BANNED, str(path))
        self.assertNotRegex((ROOT_DIR / "core/skill_guides.py").read_text(encoding="utf-8"), _BANNED)

        snapshot = (ROOT_DIR / "dashboard/jarvis_cockpit.html").read_text(encoding="utf-8")
        self.assertNotRegex(snapshot.partition("<script>")[0], _BANNED)
        self.assertNotRegex(snapshot, _BANNED)
        self.assertIn('id="skillGuideModal"', snapshot)
        self.assertIn('id="skillGuideZoomModal"', snapshot)
        self.assertIn('"skillGuides": {', snapshot)
        self.assertNotIn("<img", snapshot.partition("<script>")[0])

    @unittest.skipUnless(shutil.which("node"), "Node is required to exercise the Cockpit renderer")
    def test_renderer_uses_locator_with_or_without_a_screenshot(self):
        fields = [{"key": "PUSHPLUS_TOKEN", "label": "PushPlus token"}]
        missing = get_skill_guide("notify.push", "en", root_dir=self.root)
        self.slot.parent.mkdir(parents=True)
        self.slot.write_bytes(_PNG)
        static = get_skill_guide("notify.push", "en", root_dir=self.root, live_server=False)
        self.assertEqual(static["steps"][0]["image_url"], "../docs/guides/notify.push/step_1.png")
        asset = ROOT_DIR / "scripts/cockpit_assets/cockpit_architecture.js"
        source = asset.read_text(encoding="utf-8")
        start = source.index("function skillGuideHtml(")
        end = source.index("\nlet skGuideRequest", start)
        script = (
            "const uiT = key => key, esc = text => String(text);\n"
            + source[start:end] + "\n"
            + f"console.log(JSON.stringify({json.dumps([missing, static], ensure_ascii=True)}"
              f".map(guide => skillGuideHtml(guide, {json.dumps(fields)}))));"
        )
        result = jarvis_proc.run(
            ["node", "-"], input=script, check=True, capture_output=True, text=True, encoding="utf-8",
            timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        empty, rendered = json.loads(result.stdout)
        self.assertNotIn("<img", empty)
        self.assertEqual(rendered.count("<img"), 1)
        self.assertIn("zoomSkillGuideImage", rendered)
        self.assertIn("onerror=", rendered)
        for html in (empty, rendered):
            self.assertIn("sk-guide-locator", html)
            self.assertIn("PushPlus token <code>PUSHPLUS_TOKEN</code>", html)

    def test_screenshot_slots_reject_invalid_steps_links_and_sizes(self):
        self.slot.parent.mkdir(parents=True)
        self.slot.touch()
        self.assertIsNone(resolve_guide_image_path("notify.push", 1, root_dir=self.root))
        bad = self.slot.with_suffix(".webp")
        with bad.open("wb") as output:
            output.truncate(MAX_GUIDE_IMAGE_BYTES + 1)
        self.assertIsNone(resolve_guide_image_path("notify.push", 1, root_dir=self.root))
        jpeg = self.slot.with_suffix(".jpeg")
        jpeg.write_bytes(b"example")
        self.assertEqual(resolve_guide_image_path("notify.push", 1, root_dir=self.root), (jpeg.resolve(), "image/jpeg"))
        for invalid in (True, "1", 0, 99):
            self.assertIsNone(resolve_guide_image_path("notify.push", invalid, root_dir=self.root))
        os.link(jpeg, self.root / "also.jpeg")
        self.assertIsNone(resolve_guide_image_path("notify.push", 1, root_dir=self.root))

    def request(self, port, route, *, headers=None, **query):
        request_path = "/api/skills/" + route
        if query:
            request_path += "?" + urlencode(query)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", request_path, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_http_guides_refresh_after_drop_in_and_enforce_local_request_checks(self):
        csrf = {"X-Cockpit-Req": "1"}
        with guide_cockpit(self.root) as port:
            self.assertEqual(self.request(port, "guide")[0], 403)
            status, _, body = self.request(port, "guide", headers=csrf, lang="en")
            self.assertEqual(status, 200)
            self.assertEqual(set(json.loads(body)["guides"]), {node.id for node in SKILL_NODES})
            status, _, body = self.request(port, "guide", headers=csrf, skill_id="notify.push", lang="en")
            self.assertEqual(status, 200)
            self.assertFalse(json.loads(body)["guide"]["steps"][0]["has_image"])
            self.assertEqual(self.request(port, "guide", headers=csrf, skill_id="unregistered")[0], 404)
            self.assertEqual(self.request(port, "guide-image", skill_id="notify.push", step=1)[0], 404)

            self.slot.parent.mkdir(parents=True)
            self.slot.write_bytes(_PNG)
            status, _, body = self.request(port, "guide", headers=csrf, skill_id="notify.push")
            self.assertEqual(status, 200)
            step = json.loads(body)["guide"]["steps"][0]
            self.assertTrue(step["has_image"])
            self.assertEqual(step["image_url"], "/api/skills/guide-image?skill_id=notify.push&step=1")
            status, headers, body = self.request(
                port, "guide-image", headers={"Referer": f"http://127.0.0.1:{port}/"},
                skill_id="notify.push", step=1,
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "image/png")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Cache-Control"], "no-cache")
            self.assertEqual(body, _PNG)
            for headers in ({"Host": "example.com"}, {"Origin": "https://example.com"}, {"Referer": "https://example.com"}):
                self.assertEqual(self.request(port, "guide-image", headers=headers, skill_id="notify.push", step=1)[0], 403)
            for skill, number in (("../notify.push", 1), ("unregistered", 1), ("notify.push", 99), ("notify.push", "../1")):
                self.assertIn(self.request(port, "guide-image", skill_id=skill, step=number)[0], (400, 404))

    def test_http_rejects_symlinked_screenshot_and_directory(self):
        target = self.root / "outside.png"
        target.write_bytes(_PNG)
        self.slot.parent.mkdir(parents=True)
        try:
            self.slot.symlink_to(target)
        except (NotImplementedError, OSError):
            if os.name != "nt":
                self.skipTest("File symlinks are unavailable in this environment")
            os.link(target, self.slot)
        with guide_cockpit(self.root) as port:
            self.assertEqual(self.request(port, "guide-image", skill_id="notify.push", step=1)[0], 404)
            outside = self.root / "outside"
            outside.mkdir()
            (outside / "step_1.png").write_bytes(_PNG)
            link = self.slot.parent.parent / "core.brain"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                from _winapi import CreateJunction

                CreateJunction(str(outside), str(link))
            self.assertEqual(self.request(port, "guide-image", skill_id="core.brain", step=1)[0], 404)


if __name__ == "__main__":
    unittest.main()
