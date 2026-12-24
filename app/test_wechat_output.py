"""No credentials, real contacts, external requests or subscribed models."""
import json
import os
import threading
import unittest
from unittest import mock

from PIL import Image

from app import desktop_actions, owner_wechat, tools, wechat_output, work_manual
from app.peer_owner_tasks import OwnerTasks
from app.turn_feedback import submit_tracked
from core.paths import get_butler_runtime_dir
from core.tenant_media import MAX_IMAGE_BYTES, decode_images
from core.turn_feedback import TurnFeedback
from scripts import notify_wechat


def picture(path, color="teal"):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (12, 18), color).save(path)
    return path.read_bytes()


# Build synthetic numeric identifiers at runtime, never embed contact records.
SAMPLE_PHONE = "139" + "0" * 7 + "1"
SAMPLE_DOCUMENT = "110000" + "19990101" + "001X"


class OutputTests(unittest.TestCase):
    def setUp(self):
        from app.test_reply_integrity import ReplyIntegrity

        self.gateway = ReplyIntegrity()
        self.addCleanup(self.gateway.doCleanups)
        self.gateway.setUp()
        self.enterContext(mock.patch.dict(os.environ, JARVIS_BUTLER_RUNTIME_DIR=""))
        self.root = get_butler_runtime_dir(self.gateway.base)
        self.root.mkdir(exist_ok=True)

    def slot(self):
        slot = wechat_output.new_slot()
        self.addCleanup(wechat_output.CURRENT.reset, wechat_output.CURRENT.set(slot))
        return self.root / slot

    def test_media_reply_display_uses_only_identifier_suffix_and_resets(self):
        raw = f"示例 {SAMPLE_PHONE}、+86 139-0000-0002、{SAMPLE_DOCUMENT}；订单A{SAMPLE_PHONE}；金额 123.45"
        engine = mock.Mock()
        engine.submit.side_effect = lambda *a, **k: (
            wechat_output.protect_media_reply(raw), wechat_output.media_guidance())
        masked, policy = submit_tracked(engine, TurnFeedback(), "填写表格", wechat_reply=True, attachments=["table.png"])
        self.assertEqual(masked, f"示例 ••••0001、••••0002、••••001X；订单A{SAMPLE_PHONE}；金额 123.45")
        self.assertIn("Sample values", policy)
        self.assertEqual(wechat_output.protect_media_reply(raw), raw)
        self.assertEqual(submit_tracked(engine, TurnFeedback(), "普通问答", wechat_reply=True)[0], raw)
        self.assertEqual(submit_tracked(engine, TurnFeedback(), "桌面", attachments=["t.jpg"])[0], raw)

    def test_mobile_gateway_and_tenant_use_same_frozen_bytes(self):
        ctx = self.gateway
        seen = {}

        def submit(text, on_done, **kwargs):
            path = self.root / wechat_output.CURRENT.get()
            seen["image"] = picture(path)
            ctx.answer = f"Guide\n![trip]({path.as_uri()})\n[trip]({path.as_uri()})"
            seen["reply"] = ctx.render("mobile")
            picture(path, "red")
            on_done(seen["reply"])

        ctx.orch.submit.side_effect = submit
        data = ctx.forward(b'{"source":"wechat","text":"generate"}', "test")
        reply = notify_wechat.read_desktop_wechat_reply(data)
        self.assertNotIn(str(self.root.name), reply)
        self.assertEqual(reply.images, [("image.png", seen["image"])])
        tenant = OwnerTasks._reply_payload(seen["reply"])
        self.assertEqual(decode_images(tenant["images"]), reply.images)
        for source in (reply, seen["reply"]):
            with mock.patch.object(notify_wechat, "send_wechat_delivery",
                                   side_effect=lambda title, texts, paths: [p.read_bytes() for p in paths]):
                self.assertEqual(notify_wechat.send_wechat("", source), [seen["image"]])
        self.assertIsNone(wechat_output.CURRENT.get())

    def test_stale_path_hardlink_and_bad_image_never_attached(self):
        other = self.slot()
        picture(other)
        path = self.slot()
        ctx = self.gateway
        for ref in (other.as_uri(), "../" + other.name, "//invalid/share/image.png", path.name):
            ctx.answer = f"Full answer\n![trip]({ref})"
            reply = ctx.render("mobile")
            self.assertIn("Full answer", reply)
            self.assertGreater(len(reply), len("Full answer trip") + 5)
            self.assertFalse(reply.images)
        path.hardlink_to(other)
        self.assertEqual(wechat_output.collect(ctx.answer, ctx.base), (None, True))
        path.unlink()
        for invalid in (b"not png", b"X" * (MAX_IMAGE_BYTES + 1)):
            path.write_bytes(invalid)
            self.assertEqual(wechat_output.collect(ctx.answer, ctx.base), (None, True))

    def test_code_and_web_links_do_not_attach_or_warn(self):
        path = self.slot()
        picture(path)
        for text in (f"`![test]({path.name})`", f"```md\n![pic]({path.name})\n```",
                     "![remote](https://example.invalid/a.png)"):
            self.assertEqual(wechat_output.collect(text, self.gateway.base), (None, False))

    def test_no_separate_push_in_wechat_tool_menu(self):
        with mock.patch.object(tools, "_available_tools", return_value={"notify_wechat"}):
            self.assertIn("notify_wechat", tools._api_tool_names())
            self.slot()
            self.assertNotIn("notify_wechat", tools._api_tool_names())
            self.assertNotIn("notify_wechat", work_manual.cli_index("en"))

    def test_switch_and_task_reaches_wechat_with_one_selection_and_one_image(self):
        from app import backends, runners
        from app.test_action_integration import DesktopIntegration

        ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        route = backends.RouteDecision("codex", "fixture", "low", "Fixture", "offline")
        backends.decide_route.return_value = route
        finished, prompts, replies, errors = threading.Event(), [], [], []
        body = "做一个风景图发给我"

        async def answer(runner, prompt, *args, **kwargs):
            prompts.append(prompt)
            slot = wechat_output.CURRENT.get()
            if "切GPT" in prompt:
                return "[SESSION_CTL:gpt]"
            picture(get_butler_runtime_dir(ctx.base) / slot)
            return f"Done\n![view]({slot})\n[SESSION_CTL:gpt]"

        with mock.patch.object(runners.CodexRunner, "ask", answer):
            submit_tracked(ctx.orch, TurnFeedback(), "【来源：远程移动入口】\n切GPT，然后" + body,
                           lambda t: (replies.append(t), finished.set()),
                           lambda e: (errors.append(e), finished.set()), channel="mobile", wechat_reply=True)
            self.assertTrue(finished.wait(10))
        self.assertEqual(errors, [])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("切GPT", prompts[0])
        self.assertIn(body, prompts[0])
        self.assertIn("Reply directly in this WeChat", prompts[0])
        self.assertEqual(ctx.orch._channels["mobile"].sticky_mode, "gpt")
        self.assertEqual(len(replies), 1)
        self.assertNotIn("SESSION_CTL", replies[0])
        self.assertEqual(len(replies[0].wechat.frozen_images), 1)
        selections = [c for c in backends.append_blackbox.call_args_list if "applied ·" in str(c)]
        self.assertEqual(len(selections), 1)

    def test_model_input_and_output_keep_turn_scope_across_async_boundary(self):
        from app import backends, runners
        from app.test_action_integration import DesktopIntegration

        ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        finished, prompts, replies, errors = threading.Event(), [], [], []
        route = backends.RouteDecision("agy", "fixture", "low", "Fixture", "fixture")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route

        async def answer(runner, prompt, *args, **kwargs):
            slot = wechat_output.CURRENT.get()
            prompts.append((prompt, slot))
            picture(get_butler_runtime_dir(ctx.base) / slot)
            return f"Done\n![trip]({slot})"

        with mock.patch.object(runners.AgyRunner, "ask", answer):
            submit_tracked(ctx.orch, TurnFeedback(), "Draw a route",
                           lambda t: (replies.append(t), finished.set()),
                           lambda e: (errors.append(e), finished.set()), channel="mobile", wechat_reply=True)
            self.assertIsNone(wechat_output.CURRENT.get())
            self.assertTrue(finished.wait(15))
        self.assertEqual(errors, [])
        self.assertEqual(len(prompts), 1)
        self.assertIn(prompts[0][1], prompts[0][0])
        self.assertEqual(len(replies[0].wechat.frozen_images), 1)

    def test_photo_caption_one_gateway_turn_with_masked_receipt(self):
        from app import backends, runners, mobile_gateway
        from app.test_action_integration import DesktopIntegration
        from scripts import cloud_node
        ctx = DesktopIntegration()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        self.gateway.orch.submit.side_effect = ctx.orch.submit
        self.addCleanup(cloud_node._reset_wecom_stage_for_test)
        route = backends.RouteDecision("agy", "fixture", "low", "Fixture", "fixture")
        backends.decide_route.return_value = backends.reuse_route_for_quota.return_value = route
        sample = picture(ctx.base / "example.png")
        prompts = []

        async def answer(runner, prompt, *args, **kwargs):
            prompts.append(prompt)
            return f"表格示例 {SAMPLE_PHONE}，待确认。"

        with (
            mock.patch.object(mobile_gateway, "ATTACH_DIR", ctx.base / "files"),
            mock.patch.object(runners.AgyRunner, "ask", answer),
            mock.patch.object(cloud_node, "_wecom_fetch_media", return_value=sample),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=self.gateway.forward),
            mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]),
            mock.patch.object(cloud_node, "send_wechat") as output,
        ):
            cloud_node._process_wecom_message(dict(MsgType="image", MediaId="fixture", FromUserName="test"), "test")
            cloud_node._process_wecom_message(dict(MsgType="text", Content="拿这张试填一下", FromUserName="test"), "test")
            self.gateway.orch.submit.assert_called_once()
            self.assertEqual(len(prompts), 1)
            self.assertIn("Sample values", prompts[0])
            self.assertIn("拿这张试填一下", prompts[0])
            output.assert_called_once()
            reply = str(output.call_args.args[1])
            self.assertNotIn(SAMPLE_PHONE, reply)
            self.assertIn("••••0001", reply)
            self.assertNotIn(SAMPLE_PHONE, str(ctx.orch._get_channel("mobile").recent_dialogue))
            self.assertNotIn(SAMPLE_PHONE, str(backends.append_blackbox.call_args))

    def test_wechat_gateway_never_silently_drops_a_corrupt_item(self):
        from http.client import HTTPConnection
        from app import mobile_gateway
        conn = HTTPConnection("127.0.0.1", self.gateway.port, timeout=4)
        self.addCleanup(conn.close)
        payload = {"source": "wechat", "text": "核对", "attachments": [
            {"name": "one.txt", "b64": "YWJj"}, {"name": "two.png", "b64": "!!!!"}]}
        before = set(self.root.iterdir())
        with mock.patch.object(mobile_gateway, "ATTACH_DIR", self.root):
            conn.request("POST", "/ask", json.dumps(payload), {"Authorization": "Bearer test"})
            with conn.getresponse() as resp:
                self.assertEqual(resp.status, 400)
                self.assertEqual(json.loads(resp.read())["error"], "incomplete_attachments")
        self.gateway.orch.submit.assert_not_called()
        self.assertEqual(set(self.root.iterdir()), before)

    def test_legacy_owner_approved_and_late_images_through_pinned_relay(self):
        from app.test_peer_identity_and_federation import FederationTests

        relay = FederationTests()
        self.addCleanup(relay.doCleanups)
        relay.setUp()
        self.enterContext(mock.patch.dict(os.environ, JARVIS_DATA_DIR=str(relay.a), WECOM_TO_USER="@all",
                                          WECOM_ALLOW_USER="", PUSHPLUS_TOKEN="", WECOM_PROXY_URL=relay.url + "/wecom"))
        self.enterContext(mock.patch("core.settings.get_cloud_host", return_value="127.0.0.1"))
        self.enterContext(mock.patch.object(notify_wechat, "_cloud_owner", None))
        self.enterContext(mock.patch.object(tools, "get_exposed_tool_names", return_value=()))
        self.enterContext(mock.patch.object(tools, "get_relay_settings", return_value=(relay.url, False)))
        self.assertTrue(owner_wechat._destination().pin)
        path = get_butler_runtime_dir(relay.a) / "guide.png"
        picture(path)
        fields = {"title": "test", "body": "notice", "image": str(path)}
        turn = desktop_actions.DesktopTurn(relay.a, supervised=True)
        self.addCleanup(desktop_actions.CURRENT.reset, desktop_actions.CURRENT.set(turn))
        turn.approve = mock.Mock(return_value=False)
        self.assertFalse(owner_wechat.execute(turn, fields, lambda: True)["ok"])
        turn.approve = lambda _: bool(picture(path, "red"))
        self.assertFalse(owner_wechat.execute(turn, fields, lambda: True)["ok"])
        self.assertFalse(relay.wecom.outbox)
        turn.approve = mock.Mock(return_value=True)
        turn.arm_cli()
        turn.cli_routing_only = True
        call = json.dumps({"jarvis_tool": "notify_wechat", "arguments": fields})
        self.assertIn("受理", turn.cli_proposal(call, "agy", False))
        turn.approve.assert_called_once()
        self.assertIn(str(path), turn.approve.call_args.args[0])
        self.assertEqual(relay.wecom.outbox[-1][4], path.read_bytes())
        late = self.slot()
        raw = picture(late)
        self.gateway.answer = f"Guide\n![guide]({late.name})"
        rendered = self.gateway.render("mobile")
        self.assertTrue(owner_wechat.send_mobile_reply("", rendered)[0])
        self.assertEqual(relay.wecom.outbox[-1][4], raw)
        self.assertTrue(all(row[2] == "member_a" for row in relay.wecom.outbox))
        self.assertFalse(self.gateway.sent)
