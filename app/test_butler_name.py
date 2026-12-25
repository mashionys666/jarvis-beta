"""Owner request -> tool receipt -> independent readback, without a live account."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase, mock

from app import api_tool_loop, test_owner_control, tools, turn_control
from app.test_work_manual import _call, _definitions
from core import identity
from core.peer_protocol import make_peer_card


class ButlerName(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, JARVIS_DATA_DIR=str(self.base), JARVIS_TEST_MODE="1"))
        self.enterContext(mock.patch("app.identity_service.get_relay_settings", return_value=("", False)))
        self.enterContext(mock.patch.object(tools, "_api_tool_names", return_value={"butler_name"}))

    def origin(self, key):
        token = turn_control.ORIGIN.set(turn_control.Origin(key) if key else None)
        self.addCleanup(turn_control.ORIGIN.reset, token)

    def test_untrusted_or_cross_scope_request_cannot_change_profile(self):
        for key in (None, "peer", "wechat/", "desktop", "wechat/c1"):
            self.origin(key)
            args = {"action": "rename", "name": "New"}
            for extra in ({"owner_title": "else"}, {"instance_id": "other"}, {"capabilities": []}, {"name": "x\ny"}):
                self.assertFalse(tools.execute_structured_tool("butler_name", args | extra, data_dir=self.base)["ok"])
            for opts in ({"tainted": True}, {"still_active": lambda: False}, {}):
                if key in ("desktop", "wechat/c1") and not opts:
                    continue
                self.assertFalse(tools.execute_structured_tool("butler_name", args, data_dir=self.base, **opts)["ok"])
            self.assertNotIn("instance_id", identity.get_agent_profile(self.base))

    def test_local_aliases_bounded_on_cycles_and_private(self):
        original = identity.ensure_agent_identity(self.base)
        for name in [f"test-{i}" for i in range(15)] + ["test-11", "TEST-11", "ＴＥＳＴ-11"]:
            identity.update_agent_profile(agent_name=name, data_dir=self.base)
        current, *aliases = identity.self_names(self.base)
        self.assertEqual(current, "ＴＥＳＴ-11")
        self.assertEqual(aliases, [f"test-{i}" for i in (14, 13, 12, 10, 9, 8, 7, 6)])
        card = make_peer_card(data_dir=self.base)
        self.assertEqual(card["instance_id"], original["instance_id"])
        self.assertNotIn("test-14", json.dumps(card))
        self.assertNotIn("name_revision", card)
        self.origin("desktop")
        result = tools.execute_structured_tool("butler_name", {"action": "status"}, data_dir=self.base)
        self.assertEqual(result["data"], {"agent_name": current, "sync": "local_only"})
        self.assertEqual(json.loads(result["output"]), result["data"])
        self.assertNotIn("test-14", json.dumps(result))

    def test_api_active_name_and_receipt_across_protocols(self):
        self.origin("wechat/own")
        for proto, new_name in (("gemini", "辰一"), ("openai_responses", "Gamma"), ("openai", "辰三")):
            requests = []
            def send(payload):
                requests.append(payload)
                if len(requests) == 1:
                    return _call(proto, "butler_name", {"action": "rename", "name": new_name})
                return "OK"
            field = {"gemini": "contents", "openai_responses": "input"}.get(proto, "messages")
            asyncio.run(api_tool_loop.run_api_tool_loop(
                send, {field: []}, endpoint="fixture", protocol=proto, data_dir=self.base,
                user_text="Choose a name of your own."))
            self.assertIn("butler_name", _definitions(requests[0]))
            self.assertEqual(identity.get_agent_display_name(self.base), new_name)
            receipt = json.dumps(requests[1], ensure_ascii=False)
            self.assertIn(new_name, receipt)
            self.assertNotIn("previous_names", receipt)


class OwnerChannels(TestCase):
    def test_owner_desktop_to_wechat_and_back(self):
        self.enterContext(mock.patch("app.identity_service.get_relay_settings", return_value=("", False)))
        self.enterContext(mock.patch("app.identity_service.notify_hud_identity_changed"))
        ctx = test_owner_control.Channels()
        self.addCleanup(ctx.doCleanups)
        ctx.setUp()
        ctx.answers = [
            dict(jarvis_tool="butler_name", arguments={"action": "rename", "name": "微澜"}),
            dict(jarvis_read=[dict(tool="butler_name", action="status")]),
            dict(jarvis_tool="butler_name", arguments={"action": "rename", "name": "见山"}),
            dict(jarvis_read=[dict(tool="butler_name", action="status")]),
        ]
        self.assertIn("微澜", ctx.desktop("给自己挑一个喜欢的名字，直接用它。"))
        ctx.gateway()
        # The gateway fixture starts its own sandbox. Point the desktop worker
        # at the same installation for both halves of this conversation.
        self.enterContext(mock.patch.dict(os.environ, JARVIS_DATA_DIR=str(ctx.base)))
        ctx.message("还记得你的代号吗")
        self.assertIn("微澜", ctx.outbound.call_args.args[-1])
        ctx.message("我想以后叫你见山，改一下吧。")
        self.assertIn("见山", ctx.outbound.call_args.args[-1])
        self.assertIn("见山", ctx.desktop("你叫什么"))
        self.assertEqual(len(ctx.calls), 4)
        self.assertEqual(identity.self_names(ctx.base)[:2], ("见山", "微澜"))
        ctx.approve.assert_not_called()
