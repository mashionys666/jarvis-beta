"""Synthetic account catalogues. No model inference or external services."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, mock

from app import brain_config, http_providers, router
from core import api_catalog as catalog, cloud_standby_brain as standby
from core.watergate import DomesticChatTransport


class CatalogTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(mock.patch.object(catalog, "get_data_dir", return_value=self.root))
        self.path = catalog._path(self.root)
        self.spec = dict(base_url="https://models.invalid/v1", protocol="openai", api_key="synthetic-token")

    def remember(self, ids, spec=None):
        return catalog._refresh(lambda: [spec or self.spec], self.path, lambda _: {"ok": True, "models": ids})

    def test_protected_models_and_major_families(self):
        for name, later in (("gpt-6.2-astra", "gpt-6.10-astra"), ("gemini-4-neon", "gemini-4.1-neon"),
                            ("glm-5.3", "glm-5.4"), ("claude-sonnet-4-6", "claude-sonnet-4-7"),
                            ("newlab-8-small", "newlab-10-small")):
            candidates = [name, later, later+"-preview", later+"-turbo", "glm-5.3-flash", "newlab-9-big"]
            def choose(policy, ids):
                return catalog.resolve_model("https://models.invalid", name, policy=policy, ids=ids)
            self.assertEqual(choose("pinned", [later]), name)
            self.assertEqual(choose("", candidates), name)
            self.assertEqual(choose("", [later]), later)
            self.assertEqual(choose("auto", candidates), later)
            self.assertEqual(choose("auto", [later+"-preview", later+"-turbo"]), name)
        for dated in ("gpt-4.1-2025-04-14", "claude-sonnet-20251214"):
            self.assertEqual(catalog.resolve_model("", dated, policy="auto", ids=[dated[:-2] + "24"]), dated)

    def test_catalog_is_private_per_key_and_retains_good_response(self):
        self.assertTrue(self.remember(["model-3", "model-4", "../escape", "prompt\ninject"]))
        self.assertEqual(catalog.available(self.spec["base_url"], self.spec["api_key"]), ["model-3", "model-4"])
        self.assertNotIn(self.spec["api_key"], self.path.read_text(encoding="utf8"))
        self.assertNotIn(self.spec["base_url"], self.path.read_text(encoding="utf8"))
        self.assertEqual(catalog.available(self.spec["base_url"], "new-token"), [])
        self.assertEqual(catalog.available(self.spec["base_url"], self.spec["api_key"], "anthropic"), [])
        with mock.patch("core.api_catalog.time.time", return_value=catalog.time.time()+catalog.REFRESH+60):
            self.assertFalse(self.remember([]))
            self.assertEqual(catalog.available(self.spec["base_url"], self.spec["api_key"]), ["model-3", "model-4"])
        self.path.write_bytes(b"{")
        self.assertEqual(catalog.available(self.spec["base_url"], self.spec["api_key"]), [])

    def test_cache_drives_router_and_summary_without_rewriting_user_file(self):
        self.assertTrue(self.remember(["lab-2-small", "lab-3-small", "lab-4-pro"]))
        target = {"model": "lab-2-small", "provider_id": "custom:lab", "model_policy": "auto"}
        provider = dict(self.spec, id="lab", name="Lab", models=["lab-2-small"], enabled=True)
        config = {"custom_providers": [provider], "routing_slots": {"fast": {"primary": target}}}
        with (mock.patch.object(brain_config, "get_brain_config", return_value=config),
              mock.patch.object(brain_config, "read_dotenv_map", return_value={}),
              mock.patch.object(brain_config, "inspect_agy_status", return_value={"installed":False,"logged_in":False}),
              mock.patch.object(brain_config, "inspect_codex_auth_status", return_value={"installed":False,"logged_in":False}),
              mock.patch.object(router, "find_custom_provider", return_value=provider),
              mock.patch.object(brain_config, "find_custom_provider", return_value=provider)):
            self.assertEqual(router._target_to_route_node(target, "test").model, "lab-3-small")
            visible = brain_config.resolve_effective_slots_summary()
            connected = brain_config._load_connected_catalog(None, None)
            self.assertIn("lab-4-pro", connected["custom:lab"]["catalog_models"])
            self.assertEqual(connected["custom:lab"]["models"], ["lab-2-small"])
            presets = brain_config._connected_slots(connected, None, None)
            self.assertNotEqual(presets["apex"]["primary"]["model"], "lab-4-pro")
            self.assertEqual(visible["effective_slots"]["fast"]["primary"]["model"], "lab-3-small")
            self.assertNotIn(provider["api_key"], repr(visible))
            self.assertEqual(target["model"], "lab-2-small")
            target["model_policy"] = "pinned"
            self.assertEqual(router._target_to_route_node(target, "test").model, "lab-2-small")

    def test_official_alias_migration_and_thinking_modes(self):
        for endpoint, old, expected in ((catalog.DEEPSEEK, "deepseek-chat", "deepseek-flash"),
                                         (catalog.DEEPSEEK, "deepseek-reasoner", "deepseek-flash"),
                                         ("https://api.deepseek.com.example.invalid", "deepseek-chat", "deepseek-chat"),
                                         (catalog.DEEPSEEK, "deepseek-v4-pro", "deepseek-v4-pro")):
            _, _, payload = http_providers.build_protocol_request("openai", endpoint, "test", old)
            self.assertEqual(payload["model"], expected)
            if expected == "deepseek-flash":
                self.assertEqual(payload["thinking"]["type"], "enabled" if old.endswith("reasoner") else "disabled")
            else:
                self.assertNotIn("thinking", payload)
        env = {"DOMESTIC_API_KEY": "dummy", "DOMESTIC_MODEL": "deepseek-chat"}
        self.assertEqual(standby.get_cloud_brain_status(env=env, data_dir=self.root)["deepseek_model"], catalog.FLASH)
        with mock.patch("core.watergate._post_json_with_proxy_compat",
                        return_value={"choices": [{"message": {"content": "ok"}}]}) as post:
            result = DomesticChatTransport(env=env).call(user_message="fixture")
            self.assertEqual(result.model, catalog.FLASH)
            self.assertEqual(post.call_args.args[2]["thinking"], {"type": "disabled"})

    def test_same_account_refresh_is_coalesced_and_nonblocking(self):
        entered, release, finished = Event(), Event(), Event()
        def fetch(spec):
            entered.set()
            release.wait(3)
            return {"ok": True, "models": ["lab-7"]}
        with mock.patch.object(catalog, "_wake", 0), mock.patch.object(catalog, "_busy", False):
            def discover():
                yield self.spec
                yield self.spec
                finished.set()
            self.assertTrue(catalog.schedule(discover, data_dir=self.root, fetch=fetch))
            self.assertTrue(entered.wait(2))
            self.assertFalse(catalog.schedule(discover, data_dir=self.root, fetch=fetch))
            release.set()
            self.assertTrue(finished.wait(3))
            self.assertTrue(catalog.available(self.spec["base_url"], self.spec["api_key"]))

    def test_metadata_only_no_redirect_or_draft_key_inheritance(self):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append(self.path)
                if self.path.endswith("/models"):
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                else:
                    self.send_response(500)
                self.end_headers()
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            t = Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                address = "http://127.0.0.1:" + str(server.server_port)
                result = http_providers.query_model_list(dict(self.spec, base_url=address, use_proxy="direct"))
                self.assertFalse(result["ok"])
                self.assertEqual(calls, ["/v1/models"])
                with mock.patch.object(brain_config, "find_custom_provider", return_value=self.spec):
                    reply = http_providers.fetch_provider_models({"provider_id": "custom:lab", "base_url": address})
                    self.assertFalse(reply["ok"])
                    self.assertEqual(calls, ["/v1/models"])
            finally:
                server.shutdown()
                t.join(timeout=2)
