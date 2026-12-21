"""Offline integration regressions for Jarvis OS v0.8.3."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class InstanceFixture(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": "",
        }))


class RadarTests(InstanceFixture):
    def test_evidence_gate_stable_mutes_and_work_order(self):
        from core import upstream_radar as radar
        from core.radar_filter import extract_cli_tokens, is_maintenance_noise, mute_key

        test_noise = "#64827 Skip host skill discovery in the remote command approval test @reviewer"
        defer_noise = "#62865 Defer Windows sandbox owner restoration until sign-in"
        self.assertTrue(is_maintenance_noise(test_noise))
        self.assertTrue(is_maintenance_noise("chore(client)!: update packages"))
        self.assertTrue(is_maintenance_noise("Improve parsing", labels=["CI"]))
        self.assertTrue(is_maintenance_noise("Improve parsing", author="release[bot]"))
        self.assertFalse(is_maintenance_noise("add test runner subcommand"))
        self.assertFalse(extract_cli_tokens("remote command approval test"))
        self.assertFalse(extract_cli_tokens("codex approval tests"))
        self.assertEqual(extract_cli_tokens("Add codex inspect and \x60--sandbox-policy\x60"),
                         {"inspect", "--sandbox-policy"})
        self.assertEqual(mute_key("a", "agy", "s", "Add inspect in v1.2.3 (2026-12-08)"),
                         mute_key("a", "agy", "s", "add inspect in v2.3.4 (2027-01-09)"))

        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        version = "1.2.3"
        release = "Add --sandbox-policy flag #715"
        stream = "Add \x60agy streams\x60 for persistent session reuse"

        def cli(tool, option):
            if tool == "agy":
                return {"--version": version, "--help": "streams\n--sandbox-policy",
                        "changelog": f"- {test_noise}\n- {defer_noise}\n- {release}\n- {stream}"}[option]
            return None

        today = self.data / "dashboard" / "TODAY.md"
        today.parent.mkdir()
        today.write_text("# TODAY\n\n## 近期待办\n- [ ] 原待办\n\n## 稍后\n", encoding="utf-8")
        with mock.patch.object(radar, "_run_cli", side_effect=cli), mock.patch.object(radar, "_now", return_value=now):
            report = radar.scan_upstream_radar(data_dir=self.data, include_github=False)
            self.assertEqual(report["added"], 2)
            inbox = {item["shim_id"]: item for item in report["items"]}
            card = inbox["ring0_integrity_guard"]
            radar.decide_radar_item(card["id"], "ignore", expected_rev=1, data_dir=self.data)
            card = inbox["agy_warm_stream_pool"]
            accepted = radar.decide_radar_item(card["id"], "accept", expected_rev=1, data_dir=self.data)
            first_id = accepted["work_order_id"]
            version = "1.2.4"
            report = radar.scan_upstream_radar(data_dir=self.data, include_github=False)
            self.assertEqual([row["shim_id"] for row in report["items"]], ["agy_warm_stream_pool"])
            second = radar.decide_radar_item(report["items"][0]["id"], "accept", data_dir=self.data)
            self.assertEqual(second["work_order_id"], first_id)
            self.assertEqual(radar.decide_radar_item(card["id"], "accept", data_dir=self.data), accepted)
            version, release = "1.2.5", "Security: support --sandbox-policy #715"
            self.assertIn("ring0_integrity_guard", {row["shim_id"] for row in
                          radar.scan_upstream_radar(data_dir=self.data, include_github=False)["items"]})
        rows = (self.data / "logs" / "radar_lowsignal.jsonl").read_text(encoding="utf-8")
        self.assertIn("#64827", rows)
        self.assertIn("#62865", rows)
        order, = (self.data / "memory" / "work_orders").glob("WO-*.json")
        payload = json.loads(order.read_text(encoding="utf-8"))
        self.assertEqual((payload["status"], payload["work_order_id"]), ("accepted", first_id))
        contents = today.read_text(encoding="utf-8")
        self.assertEqual(contents.count(first_id), 1)
        self.assertLess(contents.index(first_id), contents.index("## 稍后"))

    def test_stderr_help_and_prune_existing_unread(self):
        from core import upstream_radar as radar
        from core.file_store import write_json

        with mock.patch.object(radar, "_cli_command", return_value=["agy.exe"]), mock.patch.object(
            radar.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "  ", "Commands:\n  usage\n")
        ):
            self.assertEqual(radar._run_cli("agy", "--help"), "Commands:\n  usage")
        inbox = self.data / "logs" / "radar_inbox.json"
        write_json(inbox, [{"id": "old", "status": "unread", "raw_ref":
                           "codex 1.2.3 · #64827 Skip host skill discovery in the remote command approval test"}])
        self.assertEqual(radar.list_radar_items(data_dir=self.data), [])
        self.assertEqual(json.loads(inbox.read_text(encoding="utf-8")), [])


class PeerTests(InstanceFixture):
    def setUp(self):
        super().setUp()
        from core.identity import ensure_agent_identity, upsert_peer

        self.left, self.right = self.data / "left", self.data / "right"
        self.a, self.b = (ensure_agent_identity(folder) for folder in (self.left, self.right))
        for peer, folder, alias in ((self.a, self.right, "J"), (self.b, self.left, "星期五")):
            upsert_peer(peer["instance_id"], peer["pubkey_hex"], peer["agent_name"], alias, data_dir=folder)

    def test_seal_open_aad_and_torsion(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from core.peer_crypto import ed25519_pubkey_to_x25519, open_from_peer, seal_for_peer

        key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
        box = seal_for_peer(key.public_key().public_bytes_raw().hex(), b"PING", aad=b"bound")
        self.assertEqual(open_from_peer(key.private_bytes_raw(), box, aad=b"bound"), b"PING")
        with self.assertRaises(ValueError):
            open_from_peer(key.private_bytes_raw(), box, aad=b"changed")
        with self.assertRaises(ValueError):
            open_from_peer(key.private_bytes_raw(), {**box, "nonce_hex": "00" * 12}, aad=b"bound")
        with self.assertRaises(ValueError):
            ed25519_pubkey_to_x25519(bytes(32))

    def test_authenticated_presence_clock_and_silent_control_ttl(self):
        from core.identity import canonical_json, sign_peer_http_request
        from core.peer_protocol import build_control_envelope, make_peer_card
        from scripts.cloud_peer_hub import PeerHub

        hub = PeerHub(self.data / "relay", env={}, poll_timeout=0)
        self.addCleanup(hub.close)
        hub._ensure()
        with hub._db(write=True) as conn:
            for path, owner, peer in ((self.left, self.a, self.b), (self.right, self.b, self.a)):
                card = make_peer_card(data_dir=path)
                hub._save_card(conn, card)
                conn.execute("INSERT INTO pairs VALUES (?, ?, 1, ?)",
                             (owner["instance_id"], peer["instance_id"], json.dumps(card)))
        peer_id = self.b["instance_id"]
        route = "/api/diplomat/presence"

        def request(payload, *, caller=self.left):
            from app.relay_test_support import relay_wire
            body, decode = relay_wire(hub, route, payload, caller)
            headers = sign_peer_http_request("POST", route, body, data_dir=caller)
            handler = SimpleNamespace(path=route, headers={**headers, "Content-Length": str(len(body))},
                                      rfile=io.BytesIO(body), _send_json=mock.Mock())
            self.assertTrue(hub.dispatch(handler, "POST", route))
            return decode(*handler._send_json.call_args.args)

        instant = time.time()
        with mock.patch("scripts.cloud_peer_hub.time.time", return_value=instant):
            for age, inflight, status in ((None, 0, "offline"), (45, 0, "online"), (70, 0, "stale"), (121, 0, "offline"),
                                          (121, 1, "online")):
                with self.subTest(age=age, inflight=inflight):
                    hub._presence[peer_id] = ({} if age is None else
                                             {"poll_started_ts": instant - age, "inflight": inflight})
                    code, body = request({"peer_id": peer_id})
                    self.assertEqual(code, 200)
                    self.assertEqual(body["peers"][peer_id]["status"], status)
                    self.assertEqual(body["peers"][peer_id]["age_sec"], age)
            self.assertEqual(request({"peer_id": self.a["instance_id"]})[0], 403)
            hub._presence.clear()
            hub._poll(peer_id, {})
            self.assertEqual(hub._presence[peer_id]["inflight"], 0)
            self.assertEqual(hub._presence[peer_id]["poll_ended_ts"], instant)
            with mock.patch.object(hub, "_binding", return_value={"instance_id": peer_id}), mock.patch.object(
                hub, "_push_envelope"
            ) as push, mock.patch.object(hub._changed, "notify_all", wraps=hub._changed.notify_all) as wake:
                for kind in ("PING", "PONG"):
                    envelope = build_control_envelope(self.b, kind, {"nonce": "1" * 32}, data_dir=self.left)
                    result = hub._send(self.a["instance_id"], self.a["pubkey_hex"], envelope)
                    self.assertIsNone(result["wecom_delivered"])
                    with hub._db() as conn:
                        expires, = conn.execute("SELECT expires FROM messages WHERE msg_id=?", (envelope["msg_id"],)).fetchone()
                    self.assertEqual(expires, instant + 30)
                self.assertEqual(wake.call_count, 2)
                push.assert_not_called()

    def test_bridge_replies_and_persists_verified_pong(self):
        from app.peer_bridge import PeerBridge
        from core.peer_protocol import build_control_envelope

        nonce = "a" * 32
        ping = build_control_envelope(self.b, "PING", {"nonce": nonce, "sent_ts": time.time()}, data_dir=self.left)
        adapter = mock.Mock()
        with mock.patch("app.peer_bridge.accept_envelope") as chat:
            target = PeerBridge(None, data_dir=self.right, on_card=mock.Mock())
            target.process_poll(adapter, {"envelopes": [ping, ping]}, tenant_bridge=False)
            paths = [call.args[0] for call in adapter.post.call_args_list]
            self.assertEqual(paths, ["/api/diplomat/send", "/api/diplomat/ack", "/api/diplomat/ack"])
            pong = adapter.post.call_args_list[0].args[1]
            source = PeerBridge(None, data_dir=self.left)
            source.process_poll(adapter, {"envelopes": [pong]}, tenant_bridge=False)
            chat.assert_not_called()
            target.on_card.assert_not_called()
        receipts = json.loads((self.left / "logs" / "peer_pong_receipts.json").read_text(encoding="utf-8"))
        self.assertEqual(source._control.receipts, receipts)
        self.assertEqual((receipts[0]["from_id"], receipts[0]["nonce"], receipts[0]["agent_state"]),
                         (self.b["instance_id"], nonce, "idle"))

    def test_probe_tool_and_cockpit_route(self):
        from app import peer_bridge, tools
        from scripts import cockpit_identity_api as api

        with mock.patch.object(peer_bridge, "PeerRelayClient") as client:
            client.return_value.post.return_value = {"peers": {self.b["instance_id"]: {"status": "online", "online": True}}}
            result = peer_bridge.probe_peer_status("星期五", handshake=False, data_dir=self.left)
            self.assertTrue(result["online"])
            self.assertFalse(result["handshake"])
        with mock.patch.object(peer_bridge, "probe_peer_status", return_value=result) as probe:
            response = tools.execute_structured_tool("peer_ping", {"peer": "星期五", "handshake": True}, data_dir=self.left)
            self.assertTrue(response["ok"])
            probe.assert_called_once_with("星期五", handshake=True, data_dir=self.left)
        handler = mock.Mock(command="POST")
        handler.server.auth.is_initialized.return_value = False
        handler.server.effective_data_dir, handler.server.env_path = self.left, None
        handler._read_json_body.return_value = {"peer": "星期五"}
        with mock.patch.object(api, "probe_peer_status", return_value=result) as probe:
            self.assertTrue(api.handle_identity_api(handler, "/api/identity/peer/ping"))
            handler._send_json.assert_called_once_with(200, {**result, "ok": True})
            probe.assert_called_once_with("星期五", handshake=True, data_dir=self.left, env_path=None)

    def test_standalone_probe_consumes_only_verified_pong(self):
        from app import peer_bridge
        from core.peer_crypto import open_peer_identity_box
        from core.peer_protocol import build_control_envelope, control_aad

        client = mock.Mock()
        peer_id = self.b["instance_id"]
        chat = {"kind": "DELIVER", "msg_id": "2" * 32}

        def post(route, body, *, timeout):
            if route.endswith("/presence"):
                return {"peers": {peer_id: {"status": "stale", "online": False}}}
            if route.endswith("/send"):
                ping = json.loads(open_peer_identity_box(body["box"], aad=control_aad(body), data_dir=self.right))
                pong = build_control_envelope(self.a, "PONG", {
                    "nonce": ping["nonce"], "pong_ts": time.time(), "agent_state": "idle",
                }, data_dir=self.right)
                client.poll.return_value = {"envelopes": [chat, pong]}
            return {}

        client.post.side_effect = post
        with mock.patch.object(peer_bridge, "PeerRelayClient", return_value=client):
            result = peer_bridge.probe_peer_status("星期五", timeout=2, data_dir=self.left)
        self.assertTrue(result["handshake"])
        self.assertEqual(result["status"], "online")
        self.assertTrue(client.poll.call_args.kwargs["control_only"])
        acks = [call.args[1]["msg_id"] for call in client.post.call_args_list if call.args[0].endswith("/ack")]
        self.assertEqual(len(acks), 1)
        self.assertNotIn(chat["msg_id"], acks)


class WarmPoolTests(InstanceFixture, unittest.IsolatedAsyncioTestCase):
    async def test_turn_17_topic_keys_lru_and_idle_resume(self):
        from app import agy_warm_pool as warm
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess, _agy_result

        def process(cid, count=1):
            proc = _FakeAgyProcess(cid, [[_agy_result(cid, cid)]] * count)
            proc.stdin.close.side_effect = proc.kill
            return proc

        first, second, resumed, idle_resumed = process("first", 17), process("second"), process("first"), process("first")
        with mock.patch.object(warm.asyncio, "create_subprocess_exec", side_effect=[first, second, resumed, idle_resumed]) as spawn:
            pool = warm.AgyWarmPool(capacity=1)
            self.addAsyncCleanup(pool.clear_async)
            self.assertEqual(pool._max_turns, 64)
            key = ("model", (), str(self.data), "skills")

            async def ask(topic):
                return await pool.ask(key, topic_key=topic, exe="agy.exe", env={}, build_payload=lambda cid, _: (str(cid), []),
                                      wall_timeout=2, idle_timeout=1, enforce_guards=False)

            for _ in range(17):
                self.assertEqual(await ask("topic:1"), ("first", "first"))
            self.assertEqual(spawn.await_count, 1)
            self.assertEqual(await ask("topic:2"), ("second", "second"))
            self.assertIn("first", warm.get_parked_agy_session_ids())
            self.assertEqual(await ask("topic:1"), ("first", "first"))
            self.assertEqual(spawn.await_args.args[-2:], ("--conversation", "first"))
            if closure := pool._on_idle(next(iter(pool._sessions.values()))):
                await closure
            self.assertEqual(await ask("topic:1"), ("first", "first"))
            self.assertEqual(spawn.await_args.args[-2:], ("--conversation", "first"))

    async def test_stale_resume_retries_fresh_once(self):
        from app import agy_warm_pool as warm
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess, _agy_result

        stale = _FakeAgyProcess("stale", [], emit_init=False)
        fresh = _FakeAgyProcess("fresh", [[_agy_result("fresh", "done")]])
        for proc in (stale, fresh):
            proc.stdin.close.side_effect = proc.kill
        pool = warm.AgyWarmPool()
        self.addAsyncCleanup(pool.clear_async)
        with mock.patch.object(warm.asyncio, "create_subprocess_exec", side_effect=[stale, fresh]) as spawn:
            reply = await pool.ask(("model", (), str(self.data), "skills"), exe="agy.exe", env={},
                                   build_payload=lambda cid, _: (str(cid), []), resume_conversation_id="stale",
                                   wall_timeout=2, idle_timeout=1, enforce_guards=False)
        self.assertEqual(reply, ("done", "fresh"))
        self.assertEqual(spawn.await_args_list[0].args[-2:], ("--conversation", "stale"))
        self.assertNotIn("--conversation", spawn.await_args_list[1].args)

    async def test_eof_is_sent_before_the_four_second_fallback(self):
        from app import agy_warm_pool as warm
        from app.test_sprint2_multimodal_and_pool import _FakeAgyProcess

        session = warm.AgyWarmSession(("model", (), str(self.data), "skills"), 1, mock.Mock())
        proc = session._proc = _FakeAgyProcess("test", [])
        order = []
        proc.stdin.close.side_effect = lambda: order.append("eof")
        kill = proc.kill
        proc.kill = lambda: (order.append("kill"), kill())

        async def timeout(awaitable, *, timeout):
            self.assertEqual(timeout, 4.0)
            self.assertEqual(order, ["eof"])
            awaitable.close()
            raise TimeoutError

        with mock.patch.object(asyncio, "wait_for", side_effect=timeout):
            await session.aclose()
        self.assertLess(order.index("eof"), order.index("kill"))

    def test_janitor_only_cleans_retired_owned_nonparked(self):
        from app import agy_warm_pool as warm
        from core.agy_janitor import register_jarvis_agy_session, sweep_jarvis_agy_brain

        brain = self.data / "brain"
        ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 6)]
        for cid in ids:
            (brain / cid).mkdir(parents=True)
        (brain / ids[3] / "ide.metadata.json").write_text("{}", encoding="utf-8")
        for index, cid in enumerate(ids[:4]):
            register_jarvis_agy_session(cid, active=index == 1, data_dir=self.data)
        clean = mock.Mock(side_effect=lambda cid: (brain / cid).rmdir())
        with mock.patch.object(warm, "get_parked_agy_session_ids", return_value={ids[2]}):
            summary = sweep_jarvis_agy_brain(brain_dir=brain, data_dir=self.data, keep_recent_retired=0, clean_cli_fn=clean)
        clean.assert_called_once_with(ids[0])
        self.assertEqual(summary["cli_cleaned_count"], 1)
        self.assertEqual({path.name for path in brain.iterdir()}, set(ids[1:]))


class PersonaTests(InstanceFixture, unittest.IsolatedAsyncioTestCase):
    def test_compilation_tool_hot_reload_and_in_memory_legacy_filter(self):
        from app import config, tools
        from core.file_store import sha256_file
        from core.i18n import get_lang, get_persona_prompt
        from core.persona import compile_persona

        protected = [ROOT / "memory" / "rules.md", ROOT / "AGENTS.md"]
        original = [sha256_file(path) for path in protected]
        memory = self.data / "memory"
        memory.mkdir(exist_ok=True)
        rules = memory / "rules.md"
        legacy = "优雅英伦管家\nAntigravity 开发窗\n极简视图（硬限 3～5 行）\n记忆门禁保留\n"
        rules.write_text(legacy, encoding="utf-8")
        default = compile_persona(self.data)
        self.assertFalse(default.preset)
        self.assertFalse(any(default.config.values()))
        for model in ("future-model", "gpt-next", "gemini-preview", "claude", "deepseek"):
            self.assertEqual(compile_persona(self.data, model_hint=model), default)
        self.assertTrue(tools.execute_structured_tool("persona_customize", {
            "action": "set", "directness": "blunt", "proactivity": "low",
        }, data_dir=self.data)["ok"])
        updated = compile_persona(self.data)
        self.assertNotEqual(updated.sha256, default.sha256)
        self.assertEqual(updated.config["directness"], "blunt")
        self.assertFalse(updated.config["warmth"])
        self.assertFalse(updated.config["honorific_freq"])
        saved = json.loads((self.data / "instance" / "custom_persona.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"directness": "blunt", "proactivity": "low"})
        static, context = config.build_cold_start_sections(include_agents=False)
        lang = get_lang(self.data)
        contract = get_persona_prompt("cold_start_style", lang, data_dir=self.data, include_identity=False)
        self.assertEqual(static.count(contract), 1)
        self.assertIn(updated.text, static)
        self.assertIn("记忆门禁保留", context)
        self.assertNotIn("英伦管家", context)
        self.assertNotIn("硬限 3～5 行", context)
        self.assertEqual(rules.read_text(encoding="utf-8"), legacy)
        self.assertTrue(tools.execute_structured_tool("persona_customize", {"action": "reset"}, data_dir=self.data)["ok"])
        self.assertEqual(compile_persona(self.data).sha256, default.sha256)
        self.assertEqual([sha256_file(path) for path in protected], original)
        full = "\n".join([f"第{i}行" for i in range(8)] + ["→ 下一步：运行验收"])
        clamped = config.clamp_boss_view(full, 5)
        self.assertEqual(len(clamped.splitlines()), 5)
        self.assertTrue(clamped.endswith("→ 下一步：运行验收"))

    def test_explicit_preset_and_freeform_notes_survive_model_switch(self):
        from core.persona import compile_persona, customize_persona

        default = compile_persona(self.data)
        notes = 'Use the name "Aria" only in the salutation.\nKeep {units} verbatim.'
        chosen = customize_persona("set", data_dir=self.data, preset="classic_butler", custom_notes=notes)
        self.assertEqual(chosen["honorific_freq"], "frequent")
        customize_persona("set", data_dir=self.data, warmth="warm")
        for lang in ("zh-CN", "en"):
            preferred = compile_persona(self.data, lang=lang, model_hint="gemini-preview")
            self.assertEqual(preferred, compile_persona(self.data, lang=lang, model_hint="next-model"))
            self.assertEqual(preferred.preset, "classic_butler")
            self.assertEqual(preferred.config["warmth"], "warm")
            self.assertEqual(preferred.config["directness"], "gentle")
            self.assertEqual(preferred.text.count(json.dumps(notes, ensure_ascii=False)), 1)
        customize_persona("reset", data_dir=self.data)
        self.assertEqual(compile_persona(self.data), default)

    async def test_cli_persona_and_project_boundaries(self):
        from app import backends, runners
        from app.router import RouteDecision

        runtime, project = self.data / "runtime", self.data / "project"
        runtime.mkdir()
        project.mkdir()
        external_agents = project / "AGENTS.md"
        external_agents.write_text("Project conventions\n", encoding="utf-8")
        codex, agy = runners.CodexRunner(), runners.AgyRunner()
        route = RouteDecision("codex", "gpt-6.2-sol", "medium", "GPT", "test")
        with mock.patch.multiple(
            backends, _find_codex_cmd=mock.Mock(return_value=["codex"]), _find_agy_exe=mock.Mock(return_value="agy"),
            _resolve_active_ring0_guard=mock.Mock(return_value=None), _runtime_identity_note=mock.Mock(return_value=""),
            is_fullscreen_or_game_active=mock.Mock(return_value=(False, "")),
            resolve_working_proxy_env=mock.Mock(return_value={}),
        ), mock.patch.object(runners, "ensure_butler_runtime_isolated", return_value=runtime), mock.patch.object(
            runners, "safe_project_workspace_dirs", side_effect=lambda paths: [str(path) for path in paths]
        ), mock.patch.object(codex, "_run_exec", new_callable=mock.AsyncMock, return_value="done") as run:
            await codex.ask("Normal chat", route, [], [])
            cmd, prompt, cwd, *_ = run.await_args.args
            self.assertIn('personality="none"', cmd)
            self.assertIn('service_tier="priority"', cmd)
            self.assertIn("project_doc_max_bytes=0", cmd)
            self.assertTrue(any(value.startswith("developer_instructions=") for value in cmd))
            self.assertNotIn("--- AGENTS.md ---", prompt)
            self.assertEqual(cwd, runtime)
            self.assertNotIn(str(ROOT), [cmd[n + 1] for n, flag in enumerate(cmd) if flag == "--add-dir"])
            from core.i18n import get_persona_prompt
            gpt_style = get_persona_prompt("dialogue_openai", "zh-CN", data_dir=self.data, include_identity=False)
            gemini_style = get_persona_prompt("dialogue_gemini", "zh-CN", data_dir=self.data, include_identity=False)
            with mock.patch("app.config.get_lang", return_value="zh-CN"):
                await codex.ask("自然对话", route, [], [], dialogue_family="openai")
            actual = run.await_args.args[1]
            self.assertEqual(actual.count(gpt_style), 1)
            self.assertNotIn(gemini_style, actual)
            await codex.ask("Project chat", route, [], [], project_dirs=[project])
            cmd, _, cwd, *_ = run.await_args.args
            self.assertEqual(cwd, project)
            self.assertNotIn("project_doc_max_bytes=0", cmd)
            with mock.patch.object(agy, "uses_warm_pool", return_value=True), mock.patch.object(
                agy._warm_pool, "ask", new_callable=mock.AsyncMock, return_value=("done", "fixture")
            ) as warm:
                await agy.ask("检查 Jarvis_OS", RouteDecision("agy", "Gemini", "low", "AGY", "test"), [], [])
                key = warm.await_args.args[0]
                self.assertEqual(Path(key[2]), runtime)
                self.assertIn(str(ROOT), key[1])
                await agy.ask("自然对话", RouteDecision("agy", "Gemini", "low", "AGY", "test"),
                              [], [], dialogue_family="gemini")
                build = warm.await_args.kwargs["build_payload"]
                with mock.patch("app.config.get_lang", return_value="zh-CN"):
                    cold = build(None, {})[0]
                    followup = build("existing", {})[0]
                self.assertEqual(cold.count(gemini_style), 1)
                self.assertNotIn(gpt_style, cold)
                self.assertNotIn(gemini_style, followup)
            self.assertTrue((runtime / "AGENTS.md").is_file())
        self.assertEqual(external_agents.read_text(encoding="utf-8"), "Project conventions\n")


if __name__ == "__main__":
    unittest.main()
