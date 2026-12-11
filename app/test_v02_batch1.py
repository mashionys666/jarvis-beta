"""Batch 1 installation, desktop HUD and connected-only routing regressions."""

import ast
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import jarvis_ctl
from core import proc as jarvis_proc
from core import bootstrap, paths

with mock.patch.dict(os.environ, {"JARVIS_ENV_FILE": ""}):
    from app import brain_config as brain
    from app import router


class InstallTests(unittest.TestCase):
    def test_owner_install_skips_instance_initialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "memory").mkdir()
            (root / "memory/profile.md").touch()
            (root / "templates").mkdir()
            (root / "templates/.env.example").write_bytes(b"INSTALL_TEST=1\n")
            env = {"JARVIS_DATA_DIR": "", "JARVIS_TEST_MODE": "0", "JARVIS_ENV_FILE": str(root / ".env")}
            with mock.patch.dict(os.environ, env), mock.patch.object(paths, "ROOT_DIR", root), \
                    mock.patch.object(jarvis_ctl, "ROOT_DIR", root), mock.patch.object(jarvis_ctl, "_install_shortcuts"), \
                    mock.patch.object(bootstrap, "ensure_instance_initialized") as initialize:
                self.assertEqual(jarvis_ctl.main(["install", "--no-launch"]), 0)
                initialize.assert_not_called()
                self.assertFalse((root / "instance").exists())
                self.assertEqual((root / ".env").read_bytes(), b"INSTALL_TEST=1\n")

    @unittest.skipUnless(sys.platform == "win32", "Windows shell links")
    def test_install_creates_working_shortcuts_and_preserves_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "instance"
            desktop, menu = root / "Desktop", root / "Start Menu"
            env_file = root / ".env"
            env = {"JARVIS_DATA_DIR": "", "JARVIS_ENV_FILE": str(env_file), "JARVIS_TEST_MODE": "1"}
            args = ["install", "--no-launch", "--desktop-dir", str(desktop), "--start-menu-dir", str(menu)]
            with mock.patch.dict(os.environ, env):
                self.assertEqual(jarvis_ctl.main(args), 0)
                self.assertEqual(env_file.read_bytes(), (jarvis_ctl.ROOT_DIR / "templates/.env.example").read_bytes())
                self.assertTrue((data / ".initialized").is_file())
                env_file.write_bytes(b"TEST_CONFIG=keep\n")
                self.assertEqual(jarvis_ctl.main(args), 0)
                self.assertEqual(env_file.read_bytes(), b"TEST_CONFIG=keep\n")

            script = """
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$s = New-Object -ComObject WScript.Shell
$links = foreach ($dir in @($env:LINK_DESKTOP, $env:LINK_MENU)) {
    foreach ($file in (Get-ChildItem -LiteralPath $dir -Filter '*.lnk')) {
        $link = $s.CreateShortcut($file.FullName)
        [pscustomobject]@{file=$file.FullName; target=$link.TargetPath; args=$link.Arguments;
                          cwd=$link.WorkingDirectory; icon=$link.IconLocation}
    }
}
ConvertTo-Json -InputObject @($links) -Compress
"""
            result = jarvis_proc.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                    capture_output=True, encoding="utf-8", check=True,
                                    env=dict(os.environ, LINK_DESKTOP=str(desktop), LINK_MENU=str(menu)))
            links = {Path(item["file"]): item for item in json.loads(result.stdout)}
            self.assertEqual(len(links), 4)
            for directory in (desktop, menu):
                for name, vbs in (("Jarvis 助手", "launchers/hud.vbs"), ("Jarvis 总览", "launchers/overview.vbs")):
                    link = links[directory / (name + ".lnk")]
                    self.assertEqual(Path(link["target"]).name.lower(), "wscript.exe")
                    self.assertEqual(link["args"], f'//B "{jarvis_ctl.ROOT_DIR / vbs}"')
                    self.assertEqual(Path(link["cwd"]), jarvis_ctl.ROOT_DIR)
                    self.assertEqual(Path(link["icon"].split(",")[0]), jarvis_ctl.ROOT_DIR / "app/jarvis.ico")

    def test_onboarding_completion_is_independent_of_provider_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "instance"
            data.mkdir()
            with mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": str(data), "JARVIS_ENV_FILE": str(data / ".env")}), \
                    mock.patch.object(bootstrap, "ROOT_DIR", root), mock.patch.object(paths, "ROOT_DIR", root), \
                    mock.patch("core.skill_registry.is_skill_lit") as lit:
                lit.return_value = True
                self.assertTrue(bootstrap.is_onboarding_needed())
                lit.assert_not_called()
                (data / ".onboarded").touch()
                self.assertFalse(bootstrap.is_onboarding_needed())
                lit.assert_not_called()
                lit.return_value = False
                self.assertFalse(bootstrap.is_onboarding_needed(data))
                (root / "memory").mkdir()
                (root / "memory/profile.md").touch()
                self.assertFalse(bootstrap.is_onboarding_needed(root))
                self.assertFalse(bootstrap.is_onboarding_needed())

    def test_hud_routes_first_launch_and_honors_forced_replacement(self):
        with mock.patch("core.bootstrap.is_onboarding_needed", return_value=True), \
                mock.patch("app.cockpit_window.open_cockpit", return_value={}) as cockpit, \
                mock.patch.object(jarvis_ctl, "try_ipc_control_hud", return_value={"ok": True}) as hud, \
                mock.patch.object(jarvis_ctl, "_replace_running_hud", return_value=True) as replace, \
                mock.patch.object(jarvis_ctl, "spawn_detached_hud", return_value=123) as spawn:
            self.assertEqual(jarvis_ctl.main(["hud"]), 0)
            cockpit.assert_called_once()
            hud.assert_not_called()
            self.assertEqual(jarvis_ctl.main(["hud", "--force-hud"]), 0)
            replace.assert_called_once_with()
            spawn.assert_called_once()
            hud.assert_not_called()

    def test_skill_snapshot_preserves_unfinished_onboarding(self):
        from scripts import cockpit_server

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            server = SimpleNamespace(effective_data_dir=data, env_path=data / ".env", config_path=data / "brain_config.json")
            handler = SimpleNamespace(server=server)
            with mock.patch.object(cockpit_server, "list_skills_safe") as skills:
                skills.return_value = [{"id": "core.brain", "state": "DORMANT"}]
                cockpit_server._CockpitRequestHandler._skills_snapshot(handler, "en")
                self.assertFalse((data / ".onboarded").exists())
                skills.return_value[0]["state"] = "LIT"
                cockpit_server._CockpitRequestHandler._skills_snapshot(handler, "en")
                self.assertFalse((data / ".onboarded").is_file())


class ProviderTests(unittest.TestCase):
    @contextmanager
    def _provider_fixture(self, *, codex=False):
        absent = {"installed": False, "logged_in": False, "models": ["cached"]}
        codex_status = dict(absent, installed=codex, logged_in=codex, models=["fixture-codex"])
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            cfg = root / "brain.json"
            env = root / "settings.env"
            stack.enter_context(mock.patch.object(brain, "BRAIN_CONFIG_FILE", cfg))
            stack.enter_context(mock.patch.object(brain, "inspect_agy_status", return_value=absent))
            stack.enter_context(mock.patch.object(brain, "inspect_codex_auth_status", return_value=codex_status))
            stack.enter_context(mock.patch.object(brain, "get_model_tiers", return_value=brain.DEFAULT_TIERS))
            stack.enter_context(mock.patch.object(router, "_has_domestic_key", return_value=(False, "")))
            stack.enter_context(mock.patch.object(router, "resolve_auto_default_slots",
                side_effect=lambda: brain.resolve_auto_default_slots(config_path=cfg, env_path=env)))
            yield {"config_path": cfg, "env_path": env}

    def test_zero_connected_providers(self):
        with self._provider_fixture() as paths:
            state = brain.get_masked_cockpit_state(**paths)
            self.assertEqual(brain.get_connected_provider_ids(**paths), set())
            self.assertEqual(brain.build_connected_default_slots(**paths), {})
            self.assertFalse(state["overview"]["any_provider_connected"])
            self.assertEqual(state["overview"]["connected_providers"], [])
            self.assertEqual(len(state["overview"]["slots"]), 6)
            serialized = json.dumps(state["overview"]["slots"])
            self.assertNotIn("Gemini", serialized)
            self.assertNotIn("gpt-6.2", serialized)
            self.assertTrue(all(slot["primary"] is None for slot in state["overview"]["slots"]))
            for provider in state["builtin_providers"]:
                self.assertFalse(provider["connected"])
                self.assertEqual(provider["models"], [])
                if provider["kind"] == "oauth":
                    self.assertEqual(provider["badge"], "未安装 CLI")
            self.assertEqual(router.decide_route("hello").provider, "unconfigured")

            brain.save_brain_config({"routing_slots": {
                "fast": {"primary": {"provider_id": "agy", "model": "saved"}}
            }}, config_path=paths["config_path"])
            overview = brain.resolve_effective_slots_summary(**paths)
            primary = next(slot["primary"] for slot in overview["slots"] if slot["slot"] == "fast")
            self.assertTrue(primary["unconnected"])
            self.assertEqual(primary["model"], "saved")

    def test_codex_only_defaults(self):
        with self._provider_fixture(codex=True) as paths:
            self._assert_single_provider_slots(paths, "codex", "fixture-codex")

    def test_custom_only_defaults(self):
        with self._provider_fixture() as paths:
            brain.save_brain_config({"custom_providers": [
                {"id": "custom_fixture", "models": ["fixture-model"], "api_key": "fixture-key"},
                {"id": "custom_keyless", "models": ["unavailable"]},
                {"id": "custom_disabled", "models": ["disabled"], "api_key": "unused", "enabled": False},
                {"id": "custom_modeless", "api_key": "unused"},
            ]}, config_path=paths["config_path"])
            self._assert_single_provider_slots(paths, "custom:custom_fixture", "fixture-model")
            overview = brain.resolve_effective_slots_summary(**paths)
            self.assertEqual(len(overview["custom_aliases"]), 1)

    def test_custom_model_tiers_and_logged_out_cli(self):
        with self._provider_fixture() as paths:
            brain.save_brain_config({"custom_providers": [
                {"id": "fixture", "models": ["quick-mini", "reasoner-pro"], "api_key": "fixture"},
            ]}, config_path=paths["config_path"])
            logged_out = {"installed": True, "logged_in": False, "models": ["old"], "trip_reason": "expired"}
            with mock.patch.object(brain, "inspect_agy_status", return_value=logged_out):
                state = brain.get_masked_cockpit_state(**paths)
            agy = state["builtin_providers"][0]
            self.assertEqual((agy["badge"], agy["detail"], agy["models"]), ("未登录", "expired", []))
            self.assertEqual(state["effective_slots"]["fast"]["primary"]["model"], "quick-mini")
            self.assertEqual(state["effective_slots"]["apex"]["primary"]["model"], "reasoner-pro")

    def test_keyed_api_and_offline_auto(self):
        with self._provider_fixture(codex=True) as paths:
            paths["env_path"].write_text("DOMESTIC_API_KEY=fixture\nDOMESTIC_MODEL=local-model\n", encoding="utf-8")
            self.assertEqual(brain.get_connected_provider_ids(**paths), {"codex", "domestic"})
            with mock.patch.object(router, "_is_overseas_reachable", return_value=False):
                route = router.decide_route("hello")
            self.assertEqual((route.provider, route.model), ("domestic", "local-model"))

    def test_domestic_reasoner_belongs_to_official_endpoint(self):
        with self._provider_fixture() as paths:
            env_file = paths["env_path"]
            for host, expected in (("api.deepseek.com", "deepseek-reasoner"), ("example.invalid", "deepseek-chat")):
                env_file.write_text(f"DOMESTIC_API_KEY=fixture\nDOMESTIC_BASE_URL=https://{host}/v1\n", encoding="utf-8")
                slots = brain.build_connected_default_slots(**paths)
                self.assertEqual(slots["fast"]["primary"]["model"], "deepseek-chat")
                self.assertEqual(slots["research_deep"]["primary"]["model"], expected)

    def _assert_single_provider_slots(self, paths, provider, model):
        self.assertEqual(brain.get_connected_provider_ids(**paths), {provider})
        slots = brain.build_connected_default_slots(**paths)
        self.assertEqual(len(slots), 6)
        for slot, target in slots.items():
            self.assertEqual(target["primary"]["provider_id"], provider)
            self.assertEqual(target["primary"]["model"], model)
            self.assertIsNone(target["fallback_1"])
            self.assertIsNone(target["fallback_2"])
            if slot != "fallback":
                route = router.decide_route("hello", preclassified_slot=slot)
                self.assertEqual((route.provider, route.model, route.fallbacks), (provider, model, ()))


class HudTests(unittest.TestCase):
    def test_tk_orb_double_click_uses_the_drag_aware_handler(self):
        source = Path(__file__).with_name("hud_layout.py").read_text(encoding="utf-8")
        bindings = [
            node for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "self._bind_drag_surface"
            and ast.unparse(node.args[0]) == "self.orb_canvas"
        ]
        binding, = bindings
        self.assertTrue(any(keyword.arg == "double_click" and ast.literal_eval(keyword.value)
                            for keyword in binding.keywords))

    def test_taskbar_restore_dispatches_on_ui_thread(self):
        from app import jarvis_hud

        hud = mock.Mock()
        hud._visible = True
        hud._minimizing = hud._syncing_taskbar = hud._quitting = False
        hud._get_hwnd.return_value = 17
        hud._orb_mode.expand.return_value = False
        hud.activate_window.side_effect = lambda: jarvis_hud.JarvisHUD.activate_window(hud)
        hud._queue_taskbar_restore.side_effect = lambda: jarvis_hud.JarvisHUD._queue_taskbar_restore(hud)
        with (
            mock.patch.object(jarvis_hud, "_USER32"),
            mock.patch.object(jarvis_hud, "create_taskbar_proxy", return_value=(mock.Mock(), 18)),
            mock.patch.object(jarvis_hud, "Win32SysCmdHook") as hook_type,
            mock.patch.object(jarvis_hud, "force_foreground") as focus,
        ):
            jarvis_hud.JarvisHUD._init_taskbar_host(hud, Path("unused.ico"))
            hook_type.call_args.args[1]()
            hud._post_ui.assert_called_once_with(hud.activate_window)
            hud.activate_window.assert_not_called()
            hud._orb_mode.expand.assert_not_called()
            hud._post_ui.call_args.args[0]()
            hud._orb_mode.expand.assert_called_once_with(activate=True)
            hud.hide_window.assert_not_called()
            hud.root.lift.assert_called_once()
            self.assertEqual(hud.root.attributes.call_args_list, [
                mock.call("-topmost", False), mock.call("-topmost", True),
            ])
            hud._orb_overlay.lift.assert_called_once()
            focus.assert_called_once_with(17)
            hud.input_text.focus_force.assert_called_once()
