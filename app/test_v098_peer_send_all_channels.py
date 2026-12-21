"""Regression tests for v0.9.8 bidirectional peer_send across Gemini/Responses API, portable CLI, and relay card re-sync."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("JARVIS_TEST_MODE", "1")

from app import api_tool_loop, diplomat_orchestrator, http_providers, tools
from app.peer_bridge import PeerRelayClient
from core.addressing import persona_aliases
from core.identity import ensure_agent_identity, list_peers, resolve_peer_by_name, update_agent_profile, upsert_peer
from core import tool_tree
from core.tool_tree import prune_api_tools_for_turn
from scripts.cloud_peer_hub import PeerHub


class PeerSendAllChannelsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.friday_dir = self.base / "friday"
        self.jarvis_dir = self.base / "jarvis"
        self.friday_dir.mkdir(parents=True)
        self.jarvis_dir.mkdir(parents=True)
        self.friday_id = ensure_agent_identity(self.friday_dir)
        self.jarvis_id = ensure_agent_identity(self.jarvis_dir)
        upsert_peer(
            self.jarvis_id["instance_id"],
            self.jarvis_id["pubkey_hex"],
            "J.A.R.V.I.S.",
            "",
            data_dir=self.friday_dir,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_jarvis_chinese_alias_resolves_and_is_never_pruned_by_other_domains(self):
        self.assertIn("贾维斯", persona_aliases("J.A.R.V.I.S."))
        self.assertIn("贾维斯", persona_aliases("Jarvis"))
        resolved = resolve_peer_by_name("贾维斯", data_dir=self.friday_dir)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["instance_id"], self.jarvis_id["instance_id"])

        exposed = {"peer_send", "peer_ping", "notify_wechat", "local_workspace", "todo_manage", "timer_remind"}
        for utterance in (
            "给贾维斯发条消息，就说我更新好了",
            "给贾维斯发个微信消息说收到",
            "给jarvis发个文件测试一下",
            "跟贾维斯说一声今天的计划",
            "发吧，顺便提醒我喝水",
            "发给它",
        ):
            kept = prune_api_tools_for_turn(utterance, exposed, peer_names=("J.A.R.V.I.S.", "Jarvis", "贾维斯"))
            self.assertIn("peer_send", kept, msg=f"peer_send was pruned for: {utterance}")

        gemini_schemas = tools.get_api_tool_schemas(
            "zh-CN", format="gemini", data_dir=self.friday_dir, user_text="给贾维斯发条消息，说收到",
        )
        names = {s["name"] for s in gemini_schemas}
        self.assertIn("peer_send", names)
        for schema in gemini_schemas:
            self.assertNotIn("additionalProperties", schema["parameters"])

    def test_portable_cli_tool_schema_prefers_app_python_even_with_system_launcher(self):
        fake_py = r"C:\JarvisPortable\.runtime\python\python.exe"
        with (
            mock.patch("shutil.which", return_value="py.exe"),
            mock.patch("app.tools.find_python_cli", return_value=fake_py),
            mock.patch("app.tools._available_tools", return_value={"peer_send"}),
        ):
            from app.work_manual import cli_pages
            rendered = tools.render_tool_schema("zh-CN")
            page = cli_pages(["peer_send"], "zh-CN")
        self.assertNotIn("py -3 ", rendered)
        self.assertIn(f'"{fake_py}"', rendered)
        self.assertNotIn("peer_cli.py", rendered)
        self.assertIn("peer_cli.py", page)
        self.assertIn(f'"{fake_py}"', page)

    async def test_gemini_protocol_runs_tool_loop_stages_and_confirms_peer_send(self):
        session = SimpleNamespace(name="mobile", pending_diplomat=None, last_diplomat_peer=None, recent_dialogue=[])
        url, _, payload = http_providers.build_protocol_request(
            "gemini", "https://zhende.ai", "sk-test", "gemini-2.5-flash",
            system_prompt="你是星期五。", user_text="给贾维斯发条消息，说收到",
        )
        first_gem_resp = {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "先准备发给贾维斯的草稿"},
                        {"functionCall": {"name": "peer_send", "args": {"action": "stage", "target": "贾维斯", "text": "收到啦"}}},
                    ],
                },
            }],
        }
        send_stage = mock.Mock(return_value=first_gem_resp)
        raw_stage = await api_tool_loop.run_api_tool_loop(
            send_stage, payload, endpoint=url, protocol="gemini",
            user_text="给贾维斯发条消息，说收到", data_dir=self.friday_dir,
        )
        self.assertTrue(raw_stage.startswith("[PEER_SEND:"))
        req_sent = send_stage.call_args.args[0]
        self.assertIn("functionDeclarations", req_sent["tools"][0])

        with mock.patch("app.diplomat_orchestrator.PeerRelayClient") as relay_cls:
            relay_cls.return_value.url = "http://127.0.0.1:18443"
            staged_msg = diplomat_orchestrator.finish_peer_tool_proposal(session, raw_stage, data_dir=self.friday_dir)
        self.assertIn("J.A.R.V.I.S.", staged_msg)
        self.assertIsNotNone(session.pending_diplomat)

        confirm_gem_resp = {
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "peer_send", "args": {"action": "confirm"}}}],
                },
            }],
        }
        _, _, payload2 = http_providers.build_protocol_request(
            "gemini", "https://zhende.ai", "sk-test", "gemini-2.5-flash",
            system_prompt="你是星期五。", user_text="发给它",
        )
        raw_confirm = await api_tool_loop.run_api_tool_loop(
            mock.Mock(return_value=confirm_gem_resp), payload2, endpoint=url, protocol="gemini",
            user_text="发给它", data_dir=self.friday_dir,
        )
        self.assertEqual(raw_confirm, "[PEER_CONFIRM]")
        with (
            mock.patch("app.diplomat_orchestrator.PeerRelayClient") as relay_cls,
            mock.patch("app.diplomat_orchestrator.send_diplomatic_envelope", return_value={"msg_id": "m1", "wecom_delivered": True}) as send_env,
        ):
            relay_cls.return_value.url = "http://127.0.0.1:18443"
            final_msg = diplomat_orchestrator.finish_peer_tool_proposal(session, raw_confirm, data_dir=self.friday_dir)
        send_env.assert_called_once()
        self.assertIn("J.A.R.V.I.S.", final_msg)
        self.assertIsNone(session.pending_diplomat)

    async def test_custom_api_runner_auto_upgrades_openai_to_responses_inside_tool_loop(self):
        runner = http_providers.CustomApiRunner("custom_gpt")
        spec = {
            "name": "Relay GPT",
            "protocol": "openai",
            "base_url": "https://zhende.ai/v1",
            "api_key": "sk-relay",
            "model": "gpt-6.2-sol",
            "use_proxy": "direct",
        }
        calls_seen = []

        def fake_exec(**kwargs):
            proto = kwargs["protocol"]
            calls_seen.append(proto)
            if proto == "openai":
                raise RuntimeError("HTTP 404: chat/completions not supported, use /v1/responses")
            return ({
                "output": [{
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "peer_send",
                    "arguments": json.dumps({"action": "stage", "target": "贾维斯", "text": "测试中转"}),
                }],
            }, 12.0)

        with (
            mock.patch.object(runner, "_resolve_runtime_spec", return_value=spec),
            mock.patch("app.brain_config.execute_protocol_call_sync", side_effect=fake_exec),
            mock.patch("app.brain_config.build_cold_start_prompt", return_value=("sys", "给贾维斯发消息")),
            mock.patch("app.api_tool_loop.execute_structured_tool", return_value={
                "ok": False, "status": "confirmation_required",
                "message": f'[PEER_SEND:{{"target":"{self.jarvis_id["short_id"]}","text":"测试中转"}}]',
            }),
            mock.patch("app.tools._api_tool_names", return_value={"peer_send"}),
        ):
            reply = await runner.ask("给贾维斯发消息", SimpleNamespace(model="gpt-6.2-sol", effort="medium", tag="GPT"), [], [])
        self.assertEqual(calls_seen, ["openai", "openai_responses"])
        self.assertTrue(reply.startswith("[PEER_SEND:"))

    def test_empty_local_peers_rehydrates_already_seen_cards_from_relay_hub(self):
        hub_dir = self.base / "hub"
        hub_dir.mkdir(parents=True)
        hub = PeerHub(data_dir=hub_dir, host_data_dir=hub_dir, env={})
        self.addCleanup(hub.close)

        def dispatch(client_dir: Path, path: str, body: dict) -> dict:
            from app.relay_test_support import relay_wire
            raw, decode = relay_wire(hub, path, body, client_dir)
            from core.identity import sign_peer_http_request

            hdrs = sign_peer_http_request("POST", path, raw, data_dir=client_dir)
            captured = {}

            class DummyHandler:
                headers = {**hdrs, "Content-Length": str(len(raw))}
                client_address = ("127.0.0.1", 12345)

                def __init__(self):
                    import io
                    self.path = path
                    self.rfile = io.BytesIO(raw)

                def _verify_token(self):
                    return False

                def _send_json(self, code, payload):
                    captured["code"] = code
                    captured["payload"] = payload

            hub.dispatch(DummyHandler(), "POST", path)
            self.assertEqual(captured["code"], 200, msg=str(captured))
            return decode(200, captured["payload"])[1]

        with (
            mock.patch.object(PeerRelayClient, "post", autospec=True) as mock_post,
            mock.patch("app.peer_bridge.get_relay_settings", return_value=("http://127.0.0.1:18443", False)),
        ):
            mock_post.side_effect = lambda self_client, path, payload, timeout=35: dispatch(self_client.data_dir, path, payload)
            c_jarvis = PeerRelayClient("http://127.0.0.1:18443", data_dir=self.jarvis_dir)
            c_friday = PeerRelayClient("http://127.0.0.1:18443", data_dir=self.friday_dir)
            created = c_jarvis.pair_create()
            c_friday.pair_claim(created["code"])
            c_jarvis.sync_paired_cards()

            # Simulate Friday reinstalling into a clean folder where identity was recovered by device anchor,
            # leaving memory/peers.json and .peers_sync_state.json absent while ECS pairs already has seen=1.
            peers_file = self.friday_dir / "memory" / "peers.json"
            peers_file.unlink(missing_ok=True)
            (self.friday_dir / "memory" / ".peers_sync_state.json").unlink(missing_ok=True)
            self.assertEqual(list_peers(self.friday_dir), [])

            recovered = c_friday.sync_paired_cards()
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0]["instance_id"], self.jarvis_id["instance_id"])
            self.assertEqual(len(list_peers(self.friday_dir)), 1)

            # Live butler rename propagation: Friday renames secretary to an arbitrary custom name ("阿福")
            # and registers self -> Jarvis automatically syncs "阿福" (preserving local owner_alias) and routes tools dynamically.
            upsert_peer(
                self.friday_id["instance_id"], self.friday_id["pubkey_hex"], "星期五", "乐意", data_dir=self.jarvis_dir,
            )
            update_agent_profile(agent_name="阿福", data_dir=self.friday_dir)
            c_friday.register_self()
            synced = c_jarvis.sync_paired_cards()
            self.assertEqual(len(synced), 1)
            self.assertEqual(synced[0]["agent_name"], "阿福")
            self.assertEqual(synced[0]["owner_alias"], "乐意")
            self.assertEqual(resolve_peer_by_name("阿福", data_dir=self.jarvis_dir)["instance_id"], self.friday_id["instance_id"])

            # Verify tool_tree has zero static butler names and routes "阿福" purely via dynamic paired aliases.
            tree_src = Path(tool_tree.__file__).read_text(encoding="utf-8")
            for static_name in ("星期五", "贾维斯", "friday", "jarvis"):
                self.assertNotIn(static_name, tree_src.lower())
            jarvis_schemas = tools.get_api_tool_schemas(
                "zh-CN", format="openai", data_dir=self.jarvis_dir, user_text="把文件通过微信发给阿福",
            )
            self.assertIn("peer_send", {s["function"]["name"] for s in jarvis_schemas})


if __name__ == "__main__":
    unittest.main()
