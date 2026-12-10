"""Regression coverage for the v0.10.0 remediation and HTTP-only runtime."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

from app import agy_warm_pool, api_evolve_editor, api_tool_loop, backends, brain_config, router, runners
from app import peer_inbox, semantic_router, voice_stt
from app.peer_bridge import PeerBridge, PeerRelayClient, PeerRelayError
from app.style.policy import resolve_turn_style_policy
from core import i18n
from core.addressing import strip_address_prefix
from core.identity import (
    canonical_json, ensure_agent_identity, is_peers_synced, list_peers, read_private_json, remove_peer,
    sign_peer_http_request, update_agent_profile, upsert_peer,
)
from core.peer_protocol import make_diplomatic_envelope
from core.state_sync import apply_primary_state_bundle
from scripts import capability_scout, cockpit_identity_api, dream_consolidate
from scripts.cloud_peer_hub import PeerHub


class _Instance:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.root / "local"
        self.env_path = self.data / ".env"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": str(self.env_path),
            "JARVIS_TEST_MODE": "1", "JARVIS_AUTO_BOOTSTRAP": "0",
        }))


class PeerTests(_Instance, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote"
        self.local_id = ensure_agent_identity(self.data)["instance_id"]
        self.peer = update_agent_profile(agent_name="星桥", data_dir=self.remote)
        self.peer_id = self.peer["instance_id"]

    def _save_peer(self, alias=""):
        return upsert_peer(self.peer_id, self.peer["pubkey_hex"], self.peer["agent_name"], alias, data_dir=self.data)

    def _hub(self):
        hub = PeerHub(data_dir=self.root / "relay", env={"JARVIS_PRIMARY_INSTANCE_ID": self.local_id})
        self.addCleanup(hub.close)

        def post(client, path, payload, **kwargs):
            raw = canonical_json(payload)
            status = mock.Mock()
            headers = sign_peer_http_request("POST", path, raw, data_dir=client.data_dir)
            handler = SimpleNamespace(path=path, rfile=io.BytesIO(raw), client_address=("127.0.0.1", 12345),
                                      headers={**headers, "Content-Length": str(len(raw))}, _send_json=status,
                                      _verify_token=lambda: False)
            self.assertTrue(hub.dispatch(handler, "POST", path))
            code, result = status.call_args.args
            if code != 200:
                raise PeerRelayError(code, result["error"])
            return result

        self.enterContext(mock.patch.object(PeerRelayClient, "post", autospec=True, side_effect=post))
        clients = [PeerRelayClient("http://127.0.0.1:18443", data_dir=path)
                   for path in (self.data, self.remote, self.root / "third")]
        clients[0].register_self()
        clients[2].pair_create()
        return hub, clients

    def test_pair_remove_is_bilateral_and_tombstone_blocks_offline_resurrection(self):
        hub, (left, right, third) = self._hub()
        right.pair_claim(left.pair_create()["code"])
        left.sync_paired_cards()
        self.assertTrue(is_peers_synced(self.remote))
        for file in ("peers.json", ".peers_sync_state.json"):
            (self.remote / "memory" / file).unlink()
        recovered, = right.sync_paired_cards()
        self.assertEqual(recovered["instance_id"], self.local_id)
        self._save_peer("本地别名")
        update_agent_profile(agent_name="星舟", data_dir=self.remote)
        right.register_self()
        refreshed, = left.sync_paired_cards()
        self.assertEqual((refreshed["agent_name"], refreshed["owner_alias"]), ("星舟", "本地别名"))
        cleared = upsert_peer(self.peer_id, self.peer["pubkey_hex"], "星舟", "", data_dir=self.data)
        self.assertEqual(cleared["owner_alias"], "")

        with self.assertRaises(PeerRelayError) as denied:
            third.post("/api/diplomat/pair/remove", {"instance_id": self.local_id, "peer_id": self.peer_id})
        self.assertEqual(denied.exception.status, 403)
        self.assertFalse(third.pair_remove(self.peer_id)["removed"])
        messages = [make_diplomatic_envelope(recipient, "DELIVER", "queued", data_dir=client.data_dir)
                    for client, recipient in ((left, self.peer_id), (right, self.local_id))]
        for client, envelope in zip((left, right), messages, strict=True):
            client.post("/api/diplomat/send", envelope)

        remove_request = mock.Mock(command="POST")
        remove_request.server.effective_data_dir, remove_request.server.env_path = self.data, self.env_path
        remove_request.server.auth.is_initialized.return_value = False
        remove_request._read_json_body.return_value = {"instance_id": self.peer_id}
        with mock.patch.object(cockpit_identity_api, "PeerRelayClient") as offline:
            offline.return_value.pair_remove.side_effect = PeerRelayError(0, "offline")
            self.assertTrue(cockpit_identity_api.handle_identity_api(remove_request, "/api/identity/peer/remove"))
        offline.return_value.pair_remove.assert_called_once_with(self.peer_id)
        self.assertEqual(remove_request._send_json.call_args.args, (200, {"removed": True, "peers": [], "ok": True}))
        state = read_private_json(self.data / "memory" / ".peers_sync_state.json", {})
        self.assertEqual(state, {"initial_sync_done": True, "revoked": [self.peer_id]})

        update_agent_profile(agent_name="星舰", data_dir=self.remote)
        right.register_self()
        self.assertEqual(left.sync_paired_cards(), [])
        self.assertEqual(list_peers(self.data), [])
        with hub._db() as conn:
            row = conn.execute("SELECT seen FROM pairs WHERE owner=? AND peer=?", (self.local_id, self.peer_id)).fetchone()
            self.assertEqual(row["seen"], 1)
        self.assertEqual(left.sync_paired_cards(include_seen=True), [])
        self.assertTrue(left.pair_remove(self.peer_id)["removed"])
        self.assertFalse(left.pair_remove(self.peer_id)["removed"])
        with hub._db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pairs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(envelope), COUNT(*) FROM messages").fetchone()[:], (0, 2))
        self.assertEqual(right.sync_paired_cards(include_seen=True), [])
        self.assertEqual(left.sync_paired_cards(), [])

        claimed = left.pair_claim(right.pair_create()["code"])
        self.assertEqual(claimed["instance_id"], self.peer_id)
        self.assertEqual(read_private_json(self.data / "memory" / ".peers_sync_state.json", {})["revoked"], [])

    def test_empty_successful_sync_is_remembered(self):
        relay = PeerRelayClient("http://127.0.0.1:18443", data_dir=self.data)
        with mock.patch.object(relay, "post", return_value={"cards": []}) as post:
            relay.sync_paired_cards()
            self.assertTrue(is_peers_synced(self.data))
            relay.sync_paired_cards()
        first, second = [call.args[1] for call in post.call_args_list]
        self.assertIs(first["include_seen"], True)
        self.assertNotIn("include_seen", second)

    def test_envelope_retry_recovery_duplicate_and_poison_isolation(self):
        def envelope(text):
            return make_diplomatic_envelope(self.local_id, "DELIVER", text, data_dir=self.remote)

        first = envelope("待同步")
        poison = {**envelope("无效签名"), "sig": "0" * 128}
        next_valid = envelope("同批次有效")
        shown = mock.Mock()
        relay = mock.Mock()
        relay.sync_paired_cards.side_effect = PeerRelayError(0, "timed out")
        bridge = PeerBridge(mock.Mock(), data_dir=self.data, on_card=shown)
        bridge.owner_tasks = mock.Mock()
        self.assertEqual(peer_inbox.accept_envelope_status(first, data_dir=self.data), "retry")
        self.assertEqual(peer_inbox.accept_envelope_status({**first, "from_id": None}, data_dir=self.data), "rejected")
        bridge.process_poll(relay, {"envelopes": [first]}, tenant_bridge=False)
        relay.post.assert_not_called()
        shown.assert_not_called()

        relay.sync_paired_cards.side_effect = None
        self._save_peer()
        response = {"envelopes": [first, poison, next_valid], "tasks": [{"task_id": "next"}]}
        bridge.process_poll(relay, response, tenant_bridge=False)
        bridge.owner_tasks.handle.assert_called_once_with(relay, response, response["tasks"][0], tenant_bridge=False)
        self.assertEqual([c.args[1]["msg_id"] for c in relay.post.call_args_list],
                         [envelope["msg_id"] for envelope in (first, poison, next_valid)])
        self.assertEqual(shown.call_count, 2)
        self.assertTrue(peer_inbox.accept_envelope(first, data_dir=self.data, on_card=shown))
        self.assertEqual(shown.call_count, 2)
        with mock.patch.object(peer_inbox, "write_private_json", side_effect=OSError("disk busy")):
            self.assertEqual(peer_inbox.accept_envelope_status(envelope("暂存"), data_dir=self.data), "retry")

        remove_peer(self.peer_id, data_dir=self.data)
        relay.post.reset_mock()
        pending = envelope("释放超时消息")
        for _ in range(2):
            bridge.process_poll(relay, {"envelopes": [pending]}, tenant_bridge=False)
        relay.post.assert_not_called()
        bridge.process_poll(relay, {"envelopes": [pending]}, tenant_bridge=False)
        relay.post.assert_called_once_with("/api/diplomat/ack", {"msg_id": pending["msg_id"]}, timeout=10)
        self.assertFalse(bridge._retry_counts)


class LocalStateTests(_Instance, unittest.TestCase):
    def test_state_sync_only_prunes_unchanged_managed_vault_files(self):
        vault = self.data / "memory" / "vault"
        vault.mkdir(parents=True)
        unmanaged = vault / "unmanaged.md"
        unmanaged.write_text("cloud", encoding="utf-8")
        keep, stale, edited = [vault / f"{name}.md" for name in ("keep", "stale", "edited")]
        def rel(path):
            return path.relative_to(self.data).as_posix()

        initial = {rel(file): "from device" for file in (keep, stale, edited)}
        apply_primary_state_bundle(self.data, {"rev_ms": 1, "files": initial, "vault_present": sorted(initial)})
        edited.write_text("changed on host", encoding="utf-8")
        reduced = {rel(keep): "still present"}
        apply_primary_state_bundle(self.data, {"rev_ms": 2, "files": reduced})
        self.assertTrue(stale.is_file())
        with self.assertRaisesRegex(ValueError, "Conflicting primary state snapshot"):
            apply_primary_state_bundle(self.data, {"rev_ms": 2, "files": initial, "vault_present": sorted(initial)})
        apply_primary_state_bundle(self.data, {"rev_ms": 3, "files": reduced, "vault_present": sorted(reduced)})
        self.assertFalse(stale.exists())
        self.assertEqual(edited.read_text(encoding="utf-8"), "changed on host")
        self.assertEqual(unmanaged.read_text(encoding="utf-8"), "cloud")
        state = read_private_json(self.data / "memory" / ".state_sync_server.json", {})
        self.assertEqual(state["managed_vault_hashes"], {
            rel(keep): hashlib.sha256(b"still present").hexdigest(),
        })

    def test_dictation_seeds_are_dynamic_and_never_written(self):
        update_agent_profile(agent_name="Nova", data_dir=self.data)
        peer = update_agent_profile(agent_name="Orion", data_dir=self.root / "peer")
        upsert_peer(peer["instance_id"], peer["pubkey_hex"], peer["agent_name"], data_dir=self.data)
        file = self.data / "voice_corrections.json"
        with (mock.patch.object(voice_stt, "_BRAND_ALIASES", {"fixture": "Fixture"}),
              mock.patch.object(voice_stt, "_NAME_HOMOPHONES", {"Nova": ("诺瓦",), "Orion": ("猎户",)})):
            correction = voice_stt.load_corrections(self.data)
            self.assertFalse(file.exists())
            self.assertFalse(file.with_suffix(".lock.tmp").exists())
            self.assertEqual([correction[key] for key in ("Nova", "诺瓦", "Orion", "猎户")],
                             ["Nova", "Nova", "Orion", "Orion"])
            custom = '{"nOvA": "小诺", "custom": "定制"}'
            file.write_text(custom, encoding="utf-8")
            correction = voice_stt.load_corrections(self.data)
            self.assertNotIn("Nova", correction)
            self.assertEqual(voice_stt.apply_corrections("NOVA CUSTOM Orion", correction), "小诺 定制 Orion")
            update_agent_profile(agent_name="Lyra", data_dir=self.data)
            remove_peer(peer["instance_id"], data_dir=self.data)
            correction = voice_stt.load_corrections(self.data)
            self.assertEqual(correction["Lyra"], "Lyra")
            self.assertNotIn("Orion", correction)
            self.assertNotIn("诺瓦", correction)
            self.assertEqual(file.read_text(encoding="utf-8"), custom)

    def test_dynamic_owner_title_and_model_cues(self):
        self.assertEqual(router.format_reset_reply("en"), "Consider it wiped, Sir.")
        update_agent_profile(agent_name="星桥", owner_title="姐姐", data_dir=self.data)
        self.assertIn("姐姐", router.format_switch_reply("auto", lang="en"))
        self.assertIn("姐姐", router.format_reset_reply("en"))
        self.assertEqual(strip_address_prefix("姐姐，星桥，设置提醒"), "设置提醒")
        self.assertEqual(strip_address_prefix("Sirius"), "Sirius")
        self.assertEqual(resolve_turn_style_policy("如何使用星桥", data_dir=self.data).kind, "guided_setup")
        self.assertEqual(resolve_turn_style_policy("姐姐，设置每天为什么都需要签到的提醒",
                                                   data_dir=self.data).kind, "brief_action")
        update_agent_profile(agent_name="天琴", owner_title="Boss", data_dir=self.data)
        self.assertEqual(strip_address_prefix("Boss，天琴，设置提醒"), "设置提醒")
        self.assertEqual(strip_address_prefix("姐姐，设置提醒"), "姐姐，设置提醒")
        with (mock.patch.object(router, "_has_domestic_key", return_value=(False, "glm-chat")),
              mock.patch.object(router, "get_model_tiers", return_value=router.model_sync.DEFAULT_TIERS)):
            generic = router.decide_route("普通问句", mode="gemini", explicit_effort="high")
            for question in ("二氧化碳和氢气反应", "碳酸和氢键的区别", "用氢气做实验", "二氧化碳模型用于模拟"):
                self.assertEqual(router.decide_route(question, mode="gemini", explicit_effort="high").model,
                                 generic.model)
            self.assertNotEqual(router.decide_route("切换到氢模型", mode="gemini", explicit_effort="high").model,
                                generic.model)

    def test_i18n_returns_last_good_data_and_retries_transient_reads(self):
        locales = self.root / "locales"
        locale = locales / "en" / "ui.toml"
        locale.parent.mkdir(parents=True)
        version = locale.parent / "extra.toml"
        locale.write_text('hello = "first"', encoding="utf-8")
        version.write_text('hello = "fresh"', encoding="utf-8")
        with mock.patch.multiple(i18n, LOCALES_DIR=locales, _CACHE={}):
            self.assertEqual(i18n.t("hello", "en"), "first")
            locale.write_text('hello = "newer"', encoding="utf-8")
            original = locale.stat()
            os.utime(locale, ns=(original.st_atime_ns, original.st_mtime_ns + 100_000_000))
            with mock.patch.object(Path, "read_text", side_effect=OSError("temporary")):
                self.assertEqual(i18n.t("hello", "en"), "first")
                self.assertEqual(i18n._load("en", version.name), {})
                self.assertNotIn(("en", version.name), i18n._CACHE)
            self.assertEqual(i18n.t("hello", "en"), "newer")
            self.assertEqual(i18n._load("en", version.name), {"hello": "fresh"})
            locale.write_bytes(b'hello = "\xff"')
            self.assertEqual(i18n.t("hello", "en"), "newer")


def _chat_reply(text):
    return {"choices": [{"message": {"content": text}}]}


def _response(data, content_type="application/json"):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False).encode("utf-8")
    response = io.BytesIO(data)
    response.headers = {"Content-Type": content_type}
    return response


def _sse_event(name, **fields):
    payload = json.dumps({"type": name, **fields}, ensure_ascii=False)
    return f"event: {name}\ndata: {payload}\n\n".encode("utf-8")


class ApiTests(_Instance, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        api_tool_loop.clear_tool_availability_cache()
        self.addCleanup(api_tool_loop.clear_tool_availability_cache)

    async def test_tool_cache_separates_models_credentials_and_saved_generations(self):
        payload = {"messages": [{"role": "user", "content": "hi"}]}
        endpoint = "https://relay.example/v1/chat/completions"
        loop = asyncio.get_running_loop()

        async def ask(send, model="Model A", tag="first", url=endpoint):
            return await api_tool_loop.run_api_tool_loop(
                send, payload, endpoint=url, model=model, credential_tag=tag, data_dir=self.data,
            )

        def fail_with_tools(body):
            if "tools" in body:
                raise RuntimeError("HTTP 400: tools are unsupported")
            return _chat_reply("plain")

        def assert_tools(send):
            self.assertIn("tools", send.call_args.args[0])

        with mock.patch.object(api_tool_loop, "get_api_tool_schemas", return_value=[{"function": {"name": "fixture"}}]):
            rejected = mock.Mock(side_effect=fail_with_tools)
            await ask(rejected, model=" Model A ")
            self.assertEqual(["tools" in call.args[0] for call in rejected.call_args_list], [True, False])
            okay = mock.Mock(return_value=_chat_reply("okay"))
            await ask(okay, model="model a", url=endpoint + "/")
            self.assertNotIn("tools", okay.call_args.args[0])
            await ask(okay, model="Model B")
            assert_tools(okay)
            await ask(okay, tag="another credential")
            assert_tools(okay)
            api_tool_loop.clear_tool_availability_cache()
            await ask(okay)
            assert_tools(okay)

            old_request_started = asyncio.Event()
            release = threading.Event()

            def stale(body):
                if "tools" in body:
                    loop.call_soon_threadsafe(old_request_started.set)
                    if not release.wait(3):
                        raise TimeoutError("test request was not released")
                return fail_with_tools(body)

            in_flight = asyncio.create_task(ask(stale))
            try:
                await asyncio.wait_for(old_request_started.wait(), 3)
                brain_config.save_brain_config({"response_style": "adaptive"})
            finally:
                release.set()
            self.assertEqual(await in_flight, "plain")
            await ask(okay)
            assert_tools(okay)

    async def test_evolve_responses_sse_and_round_zero_upgrade_deduplicate_edits(self):
        for protocol in ("openai_responses", "responses", "openai"):
            with self.subTest(protocol=protocol):
                worktree = self.root / protocol
                worktree.mkdir()
                document = worktree / "notes.txt"
                document.write_text("old old", encoding="utf-8")
                call = {
                    "type": "function_call", "id": "fc_fixture", "call_id": "call_fixture", "name": "wt_edit",
                    "arguments": json.dumps({"path": document.name, "target": "old", "replacement": "new"}),
                }
                sse = _sse_event("response.output_item.done", item=call) * 2
                sse += _sse_event("response.completed", response={})
                api_requests = []

                def open_request(request, **kwargs):
                    body = json.loads(request.data)
                    api_requests.append((request.full_url, body))
                    if request.full_url.endswith("/chat/completions"):
                        raise HTTPError(request.full_url, 404, "Not found", None, io.BytesIO())
                    if len(body["input"]) == 1:
                        return _response(sse, "text/event-stream")
                    return _response({"output": []})

                spec = dict(protocol=protocol, base_url="https://relay.example/v1", model="glm-fixture",
                            api_key="local-fixture", use_proxy="direct")
                with (mock.patch.object(api_evolve_editor, "_coding_spec", return_value=spec),
                      mock.patch.object(api_evolve_editor, "build_smart_openers",
                                        return_value=[SimpleNamespace(open=open_request)])):
                    await api_evolve_editor.edit_worktree_via_api("Edit notes", worktree)
                self.assertEqual(document.read_text(encoding="utf-8"), "new old")
                expected_paths = ["/v1/chat/completions"] if protocol == "openai" else []
                expected_paths += ["/v1/responses"] * 2
                self.assertEqual([url.removeprefix("https://relay.example") for url, _ in api_requests], expected_paths)
                inputs = api_requests[-1][1]["input"]
                self.assertEqual([item["type"] for item in inputs[1:]], ["function_call", "function_call_output"])
                self.assertTrue(json.loads(inputs[-1]["output"])["ok"])


class ConfiguredBrainTests(_Instance, unittest.TestCase):
    def test_dream_and_scout_use_configured_http_when_both_clis_are_absent(self):
        proposals = [{"kind": "fix", "summary": "补齐回执检查"}]
        candidates = [{"vault": "work", "entry": "[2026-12-10 | ttl:perm] 保留正式结论"}]
        provider = dict(id="test", protocol="openai", name="Fixture", api_key="fixture-key",
                        base_url="https://relay.example/v1", models=["glm-fixture"])
        brain_config.save_brain_config({"custom_providers": [provider]})
        replies = iter([{"proposals": proposals}, {"candidates": candidates}, "调研结果"])
        requests = []

        def open_request(request, **kwargs):
            requests.append(request.full_url)
            if request.full_url.endswith("/chat/completions"):
                raise HTTPError(request.full_url, 404, "Not found", None, io.BytesIO())
            result = next(replies)
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            return _response(_sse_event("response.output_text.delta", delta=text), "text/event-stream")

        with (mock.patch.object(dream_consolidate, "_find_agy_exe", return_value=None),
              mock.patch.object(dream_consolidate, "_find_codex_cmd", return_value=None),
              mock.patch.object(dream_consolidate, "_vault_dir", return_value=self.root / "empty-vault"),
              mock.patch.object(capability_scout.shutil, "which", return_value=None),
              mock.patch.object(capability_scout.Path, "home", return_value=self.root),
              mock.patch.object(capability_scout, "_find_codex_cmd", return_value=None),
              mock.patch.object(brain_config, "build_smart_openers", return_value=[SimpleNamespace(open=open_request)])):
            self.assertEqual(dream_consolidate._call_friction_auditor(["需要检查回执"]), proposals)
            self.assertEqual(dream_consolidate._call_flash_extractor(["保留正式结论"], "2026-12-10"), candidates)
            self.assertEqual(capability_scout._call_research_model("调研任务"), "调研结果")
        self.assertEqual([url.rsplit("/", 1)[-1] for url in requests], ["completions", "responses"] * 3)
        for reply in ('{"proposals": {}}', '{"proposals": [null]}', '{"proposals": [{"kind": "fix", "summary": 3}]}'):
            with (mock.patch.object(dream_consolidate, "_call_dream_model", return_value=reply),
                  self.assertRaises(ValueError)):
                dream_consolidate._call_friction_auditor(["invalid response"])
        self.assertFalse((self.data / "memory" / "inbox.md").exists())

    def test_semantic_router_supports_all_protocols_and_uses_builtin_models(self):
        protocols = ("openai", "openai_responses", "gemini", "anthropic")
        providers = [dict(id=protocol, protocol=protocol, api_key="fixture-key",
                          base_url="https://relay.example/v1", models=[f"fixture-{protocol}"]) for protocol in protocols]
        brain_config.save_brain_config({
            "custom_providers": providers,
            "builtin_overrides": {
                "watergate_openai": {"models": ["configured-oai"]},
                "watergate_gemini": {"models": ["configured-gem"]},
            },
        })
        with (mock.patch.dict(os.environ, {"OPENAI_API_KEY": "fixture-oai", "GEMINI_API_KEY": "fixture-gem"}),
              mock.patch.object(semantic_router.config, "reload_settings_if_changed")):
            candidates = list(semantic_router._candidate_providers())
        self.assertEqual([spec["protocol"] for spec in candidates[:4]], list(protocols))
        models = {spec["provider_id"]: spec["model"] for spec in candidates}
        self.assertEqual((models["watergate_openai"], models["watergate_gemini"]), ("configured-oai", "configured-gem"))

        opener = mock.Mock()
        classification = json.dumps({"action": "route", "slot": "research"})
        opener.open.return_value = _response(_sse_event("response.output_text.delta", delta=classification),
                                             "text/event-stream")
        with (mock.patch.object(semantic_router, "_candidate_providers", return_value=[candidates[1]]),
              mock.patch.object(brain_config, "build_smart_openers", return_value=[opener])):
            intent = semantic_router.classify_turn_intent("请整理内容", allow_network_in_test=True)
        self.assertEqual((intent.slot, intent.via), ("research", "llm"))
        self.assertNotIn("temperature", json.loads(opener.open.call_args.args[0].data))


class WarmCardTests(_Instance, unittest.IsolatedAsyncioTestCase):
    async def test_warm_cards_refresh_on_content_changes_and_retry_after_failure(self):
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess, _agy_result

        active = _FakeAgyProcess("active", [[_agy_result("active", "success")]] * 4 +
                                 [[_agy_result("active", status="ERROR")]])
        recovered = _FakeAgyProcess("retry", [[_agy_result("retry", "success")]])
        for process in (active, recovered):
            process.stdin.close.side_effect = process.kill
        runner = runners.AgyRunner(enable_warm_pool_in_test=True)
        self.addAsyncCleanup(runner.destroy, "test teardown")
        self.data.mkdir()
        route = router.RouteDecision("agy", "fixture-model", "low", "Fixture", "test")
        with (mock.patch.object(backends, "_find_agy_exe", return_value="agy.exe"),
              mock.patch.object(backends, "_resolve_active_ring0_guard", return_value=None),
              mock.patch.object(backends, "resolve_working_proxy_env", return_value={}),
              mock.patch.object(backends, "_runtime_identity_note", return_value=""),
              mock.patch.object(runners, "resolve_agy_execution_cwd", return_value=self.data),
              mock.patch.object(agy_warm_pool, "WinJobProcessGuard"),
              mock.patch.object(agy_warm_pool, "register_jarvis_agy_session"),
              mock.patch.object(agy_warm_pool, "retire_jarvis_agy_session"),
              mock.patch.object(agy_warm_pool.asyncio, "create_subprocess_exec", side_effect=[active, recovered]),
              mock.patch.object(backends, "build_cold_start_prompt", return_value="cold") as cold,
              mock.patch.object(backends, "build_continuation_prompt", return_value="warm") as warm):
            for card in ("A\r\ncard", "A\ncard", "B", "A\ncard"):
                self.assertEqual(await runner.ask("Read", route, [("work.md", card)], []), "success")
            self.assertEqual(cold.call_args.kwargs["vault_cards"], [("work.md", "A\r\ncard")])
            self.assertEqual([call.kwargs["new_cards"] for call in warm.call_args_list], [
                [], [("work.md", "B")], [("work.md", "A\ncard")],
            ])
            prev = dict(runner._loaded_cards)
            with self.assertRaises(agy_warm_pool.AgyWarmError):
                await runner.ask("Read", route, [("work.md", "C")], [])
            self.assertEqual(runner._loaded_cards, prev)
            self.assertEqual(await runner.ask("Read", route, [("work.md", "C")], []), "success")
            self.assertEqual(cold.call_args.kwargs["vault_cards"], [("work.md", "C")])
            self.assertEqual(runner._loaded_cards, {"work.md": hashlib.sha256(b"C").hexdigest()})
            await runner.destroy("test teardown")
