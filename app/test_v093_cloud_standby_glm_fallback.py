"""Acceptance coverage for the primary cloud standby engines and control route."""

from __future__ import annotations

import base64
import io
import json
import os
import secrets
import sys
import tempfile
import threading
import unittest
from collections import deque
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import urlsplit

from app import tools
from app.peer_bridge import PeerRelayClient, PeerRelayError
from core import proc as jarvis_proc
from core import cloud_standby_brain as brain
from core.identity import ensure_agent_identity
from core.peer_protocol import make_peer_card
from core.peer_settings import save_relay_settings
from core.tool_tree import TOOL_DOMAINS
from scripts import cloud_node
from scripts.cloud_peer_hub import PeerHub, upsert_tenant

_ROUTE = "/api/diplomat/primary/cloud-brain"
_STATE = Path("memory/.cloud_standby_brain.json")


def _provider_env() -> dict[str, str]:
    return {
        "CLOUD_GLM_API_KEY": secrets.token_hex(16),
        "CLOUD_GLM_BASE_URL": "https://glm.invalid/v1/",
        "CLOUD_GLM_MODEL": "",
        "CLOUD_GLM_PROTOCOL": "auto",
        "DOMESTIC_API_KEY": secrets.token_hex(16),
        "DOMESTIC_BASE_URL": "https://deepseek.invalid/v1/",
        "DOMESTIC_MODEL": "",
        "DEEPSEEK_API_KEY": "",
        "DEEPSEEK_BASE_URL": "",
    }


class _Response(io.BytesIO):
    def __init__(self, body: bytes, content_type: str):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}


def _sse(text: str) -> _Response:
    event = {"type": "response.output_text.delta", "delta": text}
    data = json.dumps(event, ensure_ascii=False).encode("utf-8")
    return _Response(b"data: " + data + b"\n\ndata: [DONE]\n\n", "text/event-stream")


def _chat(text: str) -> _Response:
    data = {"choices": [{"message": {"content": text}}]}
    return _Response(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json")


class StandbyInferenceTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = _provider_env()
        self.enterContext(mock.patch.dict(os.environ, {**self.env, "JARVIS_DATA_DIR": str(self.data_dir)}))
        self.enterContext(mock.patch.object(cloud_node, "load_dotenv"))
        self.enterContext(mock.patch.object(cloud_node, "build_cold_start_prompt", return_value="请用中文回复。"))
        self.enterContext(mock.patch.object(cloud_node, "_CLOUD_RECENT_TURNS", deque(maxlen=6)))
        self.enterContext(mock.patch.object(cloud_node, "CLOUD_CONTEXT_CACHE_FILE", self.data_dir / "cache.json"))
        self.turns_file = self.data_dir / "turns.json"
        self.enterContext(mock.patch.object(cloud_node, "CLOUD_ECS_TURNS_FILE", self.turns_file))
        self.enterContext(mock.patch.object(cloud_node._SENTINEL, "is_online", return_value=True))
        self.open = self.enterContext(mock.patch.object(cloud_node._DIRECT, "open"))
        self.monotonic = self.enterContext(mock.patch.object(brain.time, "monotonic", return_value=100.0))
        brain.reset_cloud_brain_circuit_for_test()
        self.addCleanup(brain.reset_cloud_brain_circuit_for_test)

    def _requests(self):
        return [call.args[0] for call in self.open.call_args_list]

    def _turns(self):
        return json.loads(self.turns_file.read_text(encoding="utf-8"))

    def test_glm_sse_is_first_and_records_actual_model(self):
        self.open.return_value = _sse("智谱回复。")
        reply = cloud_node._cloud_deepseek_fallback("你好")
        self.assertTrue(reply.endswith("\n——glm-5.3"))
        turn = self._turns()[-1]
        self.assertEqual((turn["engine"], turn["model"]), ("ecs_glm", "glm-5.3"))
        request, = self._requests()
        self.assertEqual(urlsplit(request.full_url).path, "/v1/responses")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("User-agent"), "codex-cli/0.171.0")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + self.env["CLOUD_GLM_API_KEY"])
        self.assertEqual(self.open.call_args.kwargs, {"timeout": 32})
        body = json.loads(request.data.decode("utf-8"))
        self.assertTrue(body["stream"])
        self.assertEqual(body["model"], "glm-5.3")
        self.assertIn("请用中文回复", body["instructions"])
        self.assertIn("model=glm-5.3", body["input"][-1]["content"][0]["text"])
        self.assertFalse((self.data_dir / _STATE).exists())

    def test_glm_failures_use_deepseek_and_skip_glm_until_cooldown_expires(self):
        def unavailable(request, *, timeout):
            raise HTTPError(request.full_url, 502, "Upstream service temporarily unavailable", None, None)

        def timed_out(request, *, timeout):
            raise TimeoutError

        def empty(request, *, timeout):
            return _sse(" ")

        for glm_error in (unavailable, timed_out, empty):
            with self.subTest(error=glm_error.__name__):
                brain.reset_cloud_brain_circuit_for_test()
                self.monotonic.return_value = 100.0
                self.open.reset_mock()

                def provider(request, *, timeout):
                    if urlsplit(request.full_url).path.endswith("/responses"):
                        return glm_error(request, timeout=timeout)
                    return _chat("DeepSeek 已接手。")

                self.open.side_effect = provider
                self.assertTrue(cloud_node._cloud_deepseek_fallback("第一轮").endswith("\n——DeepSeek"))
                status = brain.get_cloud_brain_status()
                self.assertEqual(status["active_channel"], "deepseek")
                self.assertEqual(status["glm_circuit_cooldown_sec"], 60)
                self.assertEqual(status["fallback_order"], ["glm", "deepseek"])
                body = json.loads(self._requests()[1].data.decode("utf-8"))
                self.assertEqual(set(body), {"model", "messages", "temperature"})
                self.assertEqual(body["temperature"], 0.4)
                self.assertIn("model=deepseek-chat", body["messages"][-1]["content"])
                self.assertEqual(self._turns()[-1]["model"], "deepseek-chat")

                self.monotonic.return_value = 101.0
                self.assertTrue(cloud_node._cloud_deepseek_fallback("第二轮").endswith("\n——DeepSeek"))
                self.assertEqual(
                    [urlsplit(req.full_url).path for req in self._requests()],
                    ["/v1/responses", "/v1/chat/completions", "/v1/chat/completions"],
                )
                self.assertEqual(brain.get_cloud_brain_status()["glm_circuit_cooldown_sec"], 59)
                self.assertFalse((self.data_dir / _STATE).exists())

                self.monotonic.return_value = 160.0
                self.open.side_effect = None
                self.open.return_value = _sse("智谱已恢复。")
                self.assertTrue(cloud_node._cloud_deepseek_fallback("恢复了吗").endswith("\n——glm-5.3"))
                self.assertEqual(urlsplit(self._requests()[-1].full_url).path, "/v1/responses")

    def test_glm_responses_compatibility_fallback_and_explicit_chat(self):
        for mode, code in (("auto", 400), ("auto", 404), ("openai_responses", 405), ("openai", None)):
            with self.subTest(mode=mode, code=code), mock.patch.dict(os.environ, CLOUD_GLM_PROTOCOL=mode):
                self.open.reset_mock()

                def provider(request, *, timeout):
                    if urlsplit(request.full_url).path.endswith("/responses"):
                        self.assertIsNotNone(code)
                        raise HTTPError(request.full_url, code, "Unsupported endpoint", None, None)
                    return _chat("智谱聊天接口。")

                self.open.side_effect = provider
                messages = [{"role": "user", "content": "你好"}]
                result = brain.infer_cloud_brain(messages, opener=cloud_node._DIRECT)
                self.assertEqual(result.display_name, "GLM (glm-5.3)")
                self.assertEqual(result.footer_tag, "glm-5.3")
                self.assertEqual([urlsplit(req.full_url).hostname for req in self._requests()],
                                 ["glm.invalid"] * (1 if code is None else 2))
                self.assertEqual(urlsplit(self._requests()[-1].full_url).path, "/v1/chat/completions")
                self.assertEqual(brain.get_cloud_brain_status()["glm_circuit_cooldown_sec"], 0)

    def test_deepseek_only_legacy_alias_and_no_provider(self):
        env = {**self.env, "CLOUD_GLM_API_KEY": "", "DOMESTIC_API_KEY": "", "DOMESTIC_BASE_URL": "",
               "DEEPSEEK_API_KEY": secrets.token_hex(16), "DEEPSEEK_BASE_URL": "https://legacy.invalid/v1/"}
        with mock.patch.dict(os.environ, env):
            self.open.return_value = _chat("兼容的 DeepSeek 回复。")
            self.assertTrue(cloud_node._cloud_deepseek_fallback("你好").endswith("\n——DeepSeek"))
            self.assertEqual(urlsplit(self._requests()[0].full_url).hostname, "legacy.invalid")
            self.assertIn("DeepSeek (deepseek-chat)", cloud_node._cloud_deepseek_fallback("/status"))
            self.assertEqual(brain.get_cloud_brain_status()["preferred"], "deepseek")
            self.assertIn("CLOUD_GLM_API_KEY", cloud_node._cloud_deepseek_fallback("云端切到 GLM"))
            self.assertFalse((self.data_dir / _STATE).exists())
        self.open.reset_mock()
        with mock.patch.dict(os.environ, CLOUD_GLM_API_KEY="", DOMESTIC_API_KEY="", DEEPSEEK_API_KEY=""):
            self.assertIn("未配置备用推理密钥", cloud_node._cloud_deepseek_fallback("你好"))
            self.open.assert_not_called()

    def test_preferences_keep_other_model_and_display_custom_deepseek_model(self):
        env = {**self.env, "DOMESTIC_MODEL": "custom-chat", "CLOUD_GLM_MODEL": "custom-glm"}
        self.open.return_value = _chat("应答。")
        with mock.patch.dict(os.environ, env):
            self.assertEqual(brain.get_cloud_brain_status()["glm_model"], "custom-glm")
            brain.set_cloud_brain_preference("GLM-FLASH")
            env["CLOUD_GLM_API_KEY"] = ""
            result = brain.infer_cloud_brain([{"role": "user", "content": "你好"}], env=env, opener=cloud_node._DIRECT)
            self.assertEqual((result.display_name, result.footer_tag, result.model_id),
                             ("DeepSeek (custom-chat)", "DeepSeek", "custom-chat"))
            self.assertEqual(brain.set_cloud_brain_preference("DS")["deepseek_model"], "deepseek-chat")
            self.assertEqual(brain.get_cloud_brain_status()["glm_model"], "glm-5.3-flash")

    def test_offline_commands_switch_and_report_without_inference_or_wake(self):
        switch = "把云端模型切到 DeepSeek"
        self.assertFalse(cloud_node._should_auto_wake_desktop(switch, require_desktop=True))
        self.assertIn("已切换至 DeepSeek (deepseek-chat)", cloud_node._cloud_deepseek_fallback(switch))
        status = cloud_node._cloud_deepseek_fallback("查看云端顶班模型")
        self.assertIn("实际大脑：DeepSeek (deepseek-chat)", status)
        self.assertIn("DeepSeek (deepseek-chat) → GLM (glm-5.3)", status)
        self.assertIn("Wake Sentinel 在线", status)
        before = (self.data_dir / _STATE).read_bytes()
        cloud_node._cloud_deepseek_fallback("切到 DeepSeek")
        self.assertEqual((self.data_dir / _STATE).read_bytes(), before)
        self.assertIn("已切换至 GLM (glm-5.3)", cloud_node._cloud_deepseek_fallback("把云端顶班换回 GLM"))
        with mock.patch.object(cloud_node, "extract_attachment_text_bytes") as extract:
            self.assertIn("GLM (glm-5.3-flash)", cloud_node._cloud_offline_attachments_fallback(
                "云端切到 glm-5.3-flash", [{"name": "photo.png"}],
            ))
            extract.assert_not_called()
        state = json.loads((self.data_dir / _STATE).read_text(encoding="utf-8"))
        self.assertEqual(set(state), {"preferred", "glm_model", "deepseek_model", "updated_at"})
        self.assertEqual(state["preferred"], "glm")
        self.assertEqual(state["glm_model"], "glm-5.3-flash")
        self.assertIsInstance(state["updated_at"], float)
        self.assertIn("GLM (glm-5.3-flash)", cloud_node._cloud_standby_standalone_switch_reply("sonnet"))
        self.open.assert_not_called()

    def test_wechat_switch_keeps_staged_files_and_does_not_wake_desktop(self):
        basket = cloud_node._StageBasket()
        basket.items.append({"name": "notes.txt", "raw_bytes": b"test notes"})
        basket.updated_at = self.monotonic.return_value
        with (
            mock.patch.object(cloud_node, "_WECOM_STAGE", {"owner": basket}),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", return_value=None),
            mock.patch.object(cloud_node, "_try_wake_desktop_and_retry") as wake,
            mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]),
            mock.patch.object(cloud_node, "send_wechat") as send,
        ):
            cloud_node._process_wecom_message({
                "FromUserName": "owner", "MsgType": "text", "Content": "把云端模型切到 DeepSeek",
            }, secrets.token_hex(16))
            wake.assert_not_called()
        send.assert_called_once()
        self.assertIn("已切换至 DeepSeek", send.call_args.args[1])
        self.assertEqual([item["name"] for item in basket.items], ["notes.txt"])
        self.open.assert_not_called()

    def test_attachments_preserve_actual_provider_footer(self):
        items = [{"name": "notes.txt", "raw_bytes": b"test notes"},
                 {"name": "photo.png", "raw_bytes": b"\x89PNG\r\n\x1a\n"}]
        for provider, tag in (("glm-5.3-flash", "glm-5.3-flash"), ("deepseek", "DeepSeek")):
            with self.subTest(provider=provider):
                brain.set_cloud_brain_preference(provider)
                self.open.return_value = _chat("已整理文档。") if provider == "deepseek" else _sse("已整理文档。")
                reply = cloud_node._cloud_offline_attachments_fallback("总结一下", items)
                self.assertIn("《photo.png》 因电脑未启动暂无法离线解析", reply)
                self.assertEqual(reply.count("\n——"), 1)
                self.assertTrue(reply.endswith(f"\n——{tag}"))

    def test_parser_requires_a_cloud_control_command(self):
        examples = {
            "查看云端模型": ("status", ""),
            "云端顶班现在是什么模型？": ("status", ""),
            "看看云端大脑状态": ("status", ""),
            "查看离线顶班模型": ("status", ""),
            "把云端顶班换成 deepseek": ("switch", "deepseek"),
            "云端改用深度求索": ("switch", "deepseek"),
            "把云端模型换成 GLM": ("switch", "glm"),
            "云端顶班切回智谱": ("switch", "glm"),
            "关机顶班切到 GLM-FLASH": ("switch", "glm-5.3-flash"),
            "切到 DeepSeek": None,
            "不要把云端模型切到 DeepSeek": None,
            "把云端模型切到 DeepSeek，然后写报告": None,
            "解释一下为什么要把云端顶班换成 GLM": None,
        }
        for text, expected in examples.items():
            with self.subTest(text=text):
                self.assertEqual(brain.parse_cloud_brain_command(text), expected)


class StandbyRelayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
        self.desktop = self.root / "desktop"
        self.cloud = self.root / "cloud"
        self.storage = self.root / "relay"
        self.enterContext(mock.patch.dict(
            os.environ, JARVIS_DATA_DIR=str(self.cloud), JARVIS_IDENTITY_ANCHOR_PATH="off", JARVIS_TEST_MODE="1",
            JARVIS_PEER_RELAY_URL="", JARVIS_CLOUD_HOST="", JARVIS_TENANT_WECOM_BRIDGE="",
        ))
        primary = ensure_agent_identity(self.desktop)
        self.env = {**_provider_env(), "JARVIS_PRIMARY_INSTANCE_ID": primary["instance_id"]}
        self.hub = PeerHub(self.storage, host_data_dir=self.cloud, env=self.env, wecom=mock.Mock())
        self.addCleanup(self.hub.close)
        self.enterContext(mock.patch.object(cloud_node, "_record_waf_event"))
        handler = cloud_node.make_cloud_handler(secrets.token_hex(16), cloud_node._RateGuard(), peer_hub=self.hub)
        server = ThreadingHTTPServer(("localhost", 0), handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        self.url = f"http://{host}:{port}"
        self.client = self._client(self.desktop)
        brain.reset_cloud_brain_circuit_for_test()
        self.addCleanup(brain.reset_cloud_brain_circuit_for_test)

    def _client(self, data_dir, tenant=False):
        save_relay_settings(self.url, tenant, data_dir=data_dir)
        return PeerRelayClient(data_dir=data_dir)

    def _register_primary(self):
        response = self.client.post("/api/diplomat/register-self", {"card": make_peer_card(data_dir=self.desktop)})
        self.assertEqual(response["role"], "primary")

    def _execute(self, **args):
        result = tools.execute_structured_tool("cloud_standby_ctl", args, data_dir=self.desktop)
        self.assertTrue(result["ok"], result)
        return result["data"]

    def _tenant(self, role, name, agent_id):
        data_dir = self.root / role
        identity = ensure_agent_identity(data_dir)
        upsert_tenant({
            "slot": role, "role": role, "instance_id": identity["instance_id"], "pubkey_hex": identity["pubkey_hex"],
            "agent_name": name, "owner_userid": role, "wecom_corp_id": "fixture-corp", "wecom_agent_id": agent_id,
            "wecom_secret": secrets.token_hex(16), "wecom_token": secrets.token_hex(16),
            "wecom_aes_key": base64.b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("="),
        }, data_dir=self.storage)
        return self._client(data_dir, tenant=True)

    def _assert_forbidden(self, client, payload):
        with self.assertRaises(PeerRelayError) as denied:
            client.post(_ROUTE, payload)
        self.assertEqual(denied.exception.status, 403)
        self.assertIn("仅主节点管家有权限", str(denied.exception))

    def test_signed_primary_tool_hot_switches_the_live_offline_engine(self):
        self._assert_forbidden(self.client, {"action": "status"})
        self._register_primary()
        self.assertIn("cloud_standby_ctl", tools._api_tool_names(self.desktop))
        self.assertEqual(len(TOOL_DOMAINS), 7)
        schemas = tools.get_api_tool_schemas(data_dir=self.desktop, user_text="查看云端顶班模型")
        self.assertIn("cloud_standby_ctl", {schema["function"]["name"] for schema in schemas})
        self.assertEqual(self._execute()["preferred"], "glm")
        status = self._execute(action="switch", target="deepseek")
        self.assertEqual(status["fallback_order"], ["deepseek", "glm"])
        serialized = json.dumps(status)
        for channel in ("CLOUD_GLM", "DOMESTIC"):
            self.assertNotIn(self.env[channel + "_API_KEY"], serialized)
            self.assertNotIn(urlsplit(self.env[channel + "_BASE_URL"]).hostname, serialized)
        self.assertFalse((self.desktop / _STATE).exists())
        self.assertFalse((self.storage / _STATE).exists())
        self.assertTrue((self.cloud / _STATE).exists())

        with (
            mock.patch.dict(os.environ, self.env),
            mock.patch.object(cloud_node, "load_dotenv"),
            mock.patch.object(cloud_node, "build_cold_start_prompt", return_value=""),
            mock.patch.object(cloud_node, "_CLOUD_RECENT_TURNS", deque(maxlen=6)),
            mock.patch.object(cloud_node, "CLOUD_CONTEXT_CACHE_FILE", self.cloud / "cache.json"),
            mock.patch.object(cloud_node, "CLOUD_ECS_TURNS_FILE", self.cloud / "turns.json"),
            mock.patch.object(cloud_node._DIRECT, "open") as opener,
        ):
            opener.return_value = _chat("DeepSeek 回复。")
            self.assertTrue(cloud_node._cloud_deepseek_fallback("第一轮").endswith("\n——DeepSeek"))
            self.assertEqual(urlsplit(opener.call_args.args[0].full_url).hostname, "deepseek.invalid")
            self._execute(action="switch", model="glm")

            def failing_glm(request, *, timeout):
                if urlsplit(request.full_url).hostname == "glm.invalid":
                    raise TimeoutError
                return _chat("DeepSeek 接手。")

            opener.side_effect = failing_glm
            self.assertTrue(cloud_node._cloud_deepseek_fallback("第二轮").endswith("\n——DeepSeek"))
            self.assertGreater(self._execute()["glm_circuit_cooldown_sec"], 0)
            self._execute(action="switch", target="deepseek")
            self._execute(action="switch", provider="glm")
            self.assertEqual(self._execute()["glm_circuit_cooldown_sec"], 0)
            opener.side_effect = None
            opener.return_value = _sse("GLM 回到主通道。")
            self.assertTrue(cloud_node._cloud_deepseek_fallback("第三轮").endswith("\n——glm-5.3"))

    def test_tenant_paired_peer_and_unpaired_peer_are_forbidden(self):
        self._register_primary()
        member = self._tenant("member", "星期五", "101")
        codev = self._tenant("codev", "协作管家", "102")
        self.assertNotIn("cloud_standby_ctl", tools._api_tool_names(self.root / "no-relay"))
        for tenant in (member, codev):
            with self.subTest(tenant=tenant.data_dir.name):
                self.assertNotIn("cloud_standby_ctl", tools._api_tool_names(tenant.data_dir))
                result = tools.execute_structured_tool("cloud_standby_ctl", {}, data_dir=tenant.data_dir)
                self.assertEqual(result["status"], "blocked")

        guest = self._client(self.root / "guest")
        paired = self._client(self.root / "paired")
        invitation = self.client.pair_create()
        paired.pair_claim(invitation["code"])
        for caller in (member, codev, guest, paired):
            with self.subTest(caller=caller.data_dir.name):
                self._assert_forbidden(caller, {"action": "status"})
                self._assert_forbidden(caller, {"action": "switch", "target": "deepseek"})
        self.assertFalse((self.cloud / _STATE).exists())

    def test_cli_uses_signed_relay_with_explicit_local_only_override(self):
        self._register_primary()
        script = Path(brain.__file__).resolve()
        env = {**os.environ, **_provider_env(), "JARVIS_DATA_DIR": str(self.desktop)}

        def cli(*args):
            result = jarvis_proc.run([sys.executable, "-X", "utf8", str(script), *args], cwd=self.root, env=env,
                                    capture_output=True, encoding="utf-8", timeout=15, check=True)
            return json.loads(result.stdout)

        self.assertEqual(cli("status", "--json")["preferred"], "glm")
        self.assertEqual(cli("switch", "--target", "deepseek", "--json")["preferred"], "deepseek")
        self.assertFalse((self.desktop / _STATE).exists())
        self.assertEqual(cli("--local-only", "switch", "--target", "glm-5.3-flash", "--json")["glm_model"], "glm-5.3-flash")
        self.assertEqual(cli("status", "--json")["preferred"], "deepseek")
        self.assertEqual(cli("status", "--local-only", "--json")["preferred"], "glm")


if __name__ == "__main__":
    unittest.main()
