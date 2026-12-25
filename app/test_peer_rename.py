"""Synthetic contacts, signed local envelopes and a disconnected relay."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import diplomat_orchestrator as mail
from app.peer_inbox import accept_envelope, find_open_consult
from core.identity import (
    AmbiguousPeerError, PeerRevokedError, ensure_agent_identity, list_peer_agent_names,
    list_peer_target_aliases, list_peers, read_private_json, remove_peer, resolve_peer_by_name,
    update_agent_profile, upsert_peer,
)
from core.peer_protocol import make_diplomatic_envelope, make_peer_card


class PeerRenameTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data, self.remote = root / "local", root / "remote"
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data), "JARVIS_IDENTITY_ANCHOR_PATH": "off",
        }))
        self.local = ensure_agent_identity(self.data)
        self.a = ensure_agent_identity(self.remote)
        self.b = ensure_agent_identity(root / "other")
        self.session = SimpleNamespace()
        self.enterContext(mock.patch.object(mail, "PeerRelayClient")).return_value.url = "https://relay.invalid"
        self.send = self.enterContext(mock.patch.object(mail, "send_diplomatic_envelope", return_value={}))

    def pair(self, identity, name, alias="", **options):
        return upsert_peer(identity["instance_id"], identity["pubkey_hex"], name, alias, data_dir=self.data, **options)

    def resolve(self, query):
        return resolve_peer_by_name(query, data_dir=self.data)

    def turn(self, text):
        return asyncio.run(mail.handle_diplomatic_turn(self.session, text, data_dir=self.data))

    def test_local_history_is_bounded_deduplicated_and_excluded_from_public_views(self):
        self.pair(self.a, "星桥0", "小王")
        for index in range(1, 11):
            peer = self.pair(self.a, f"星桥{index}", preserve_empty_alias=True)
        self.assertIsNone(self.resolve("星桥1"))
        self.assertEqual(self.resolve("星桥2"), peer)
        self.assertEqual(self.resolve("小王"), peer)
        peer = self.pair(self.a, "星桥8")
        self.pair(self.a, "星桥8")
        history = read_private_json(self.data / "memory" / "peers.json", {})[self.a["instance_id"]]["previous_names"]
        self.assertEqual(len(history), 8)
        self.assertNotIn("星桥8", history)
        self.assertEqual(len(set(history)), len(history))
        self.assertEqual(self.resolve("星桥10"), peer)
        self.assertIsNone(self.resolve("小王"))
        self.assertIn("星桥10", list_peer_target_aliases(self.data))
        self.assertEqual(list_peer_agent_names(self.data), ["星桥8"])
        self.assertEqual(list_peers(self.data), [peer])
        self.assertNotIn("previous_names", peer)
        self.assertNotIn("previous_names", make_peer_card(data_dir=self.data))
        self.assertIn("星桥8", self.turn("发给星桥10：确认时间"))
        self.assertNotIn("星桥10", str(self.session.pending_diplomat))
        self.send.assert_not_called()

    def test_default_aliases_and_normalized_names_survive_renames(self):
        self.pair(self.a, self.a["agent_name"])
        self.pair(self.a, "Ａ.t.l.a.s.")
        peer = self.pair(self.a, "星桥")
        for query in ("贾维斯", "Jarvis", "J.A.R.V.I.S.", "Atlas", "星桥"):
            with self.subTest(query=query):
                self.assertEqual(self.resolve(query), peer)
        self.pair(self.b, "Jarvis")
        with self.assertRaises(AmbiguousPeerError):
            self.resolve("贾维斯")

    def test_name_reuse_and_note_collision_require_explicit_ids_and_revoke_prior_preview(self):
        self.pair(self.a, "晨星")
        self.pair(self.a, "星桥")
        self.pair(self.b, "晨星", "星桥")
        for query in ("晨星", "星桥"):
            with self.assertRaises(AmbiguousPeerError) as caught:
                self.resolve(query)
            self.assertTrue(all("previous_names" not in row for row in caught.exception.peers))
            self.assertIn("待发件", self.turn(f"发给{self.a['short_id']}：原文"))
            reply = self.turn(f"把资料发给{query}让他看看")
            for peer in (self.a, self.b):
                self.assertIn(peer["short_id"], reply)
            self.assertIsNone(self.session.pending_diplomat)
        self.send.assert_not_called()

    def test_custom_self_name_and_self_history_need_an_explicit_peer(self):
        update_agent_profile(agent_name="月影", data_dir=self.data)
        self.pair(self.a, "月影")
        for name in ("月影", "晚霞"):
            update_agent_profile(agent_name=name, data_dir=self.data)
            self.assertIn("本机", self.turn("发给月影：核对"))
            with self.assertRaises(AmbiguousPeerError):
                self.resolve("月影")
        self.assertIn("待发件", self.turn(f"发给{self.a['instance_id']}：核对"))
        self.assertEqual(self.session.pending_diplomat["peer_id"], self.a["instance_id"])
        self.send.assert_not_called()

    def test_id_spoof_does_not_capture_removed_recipient_or_restore_prior_names(self):
        self.pair(self.a, "初名")
        self.pair(self.a, "现名")
        self.pair(self.b, self.a["instance_id"], self.a["short_id"])
        proposal = mail.build_peer_tool_proposal("初名", "正文", data_dir=self.data)
        self.assertIn(self.a["instance_id"], proposal)
        self.assertIn("待发件", self.turn(f"发给{self.a['short_id']}：正文"))
        self.assertTrue(remove_peer(self.a["instance_id"], data_dir=self.data))
        for query in (self.a["instance_id"], self.a["short_id"], "现名", "初名"):
            self.assertIsNone(self.resolve(query))
        self.assertIn("已移除", self.turn("发吧"))
        self.assertIn("没有找到", mail.finish_peer_tool_proposal(self.session, proposal, data_dir=self.data))
        self.assertIsNone(self.session.pending_diplomat)
        with self.assertRaises(PeerRevokedError):
            self.pair(self.a, "现名", skip_revoked=True)
        self.pair(self.a, "重新配对", clear_revoked=True)
        self.assertIsNone(self.resolve("初名"))
        self.send.assert_not_called()

    def test_prefix_requires_a_full_contact_and_never_retries_a_shorter_one(self):
        self.pair(self.a, "星")
        self.pair(self.b, "星让他")
        self.pair(self.b, "远方")
        self.assertIn("远方", self.turn("把资料发给星让他"))
        self.assertIn("远方", self.turn("把资料发给星让他，请帮我检查"))
        self.assertEqual(self.session.pending_diplomat["peer_id"], self.b["instance_id"])
        self.turn("把资料发给星让他远航")
        self.assertIsNone(self.session.pending_diplomat)
        self.send.assert_not_called()

    def test_short_id_collision_requires_distinct_full_ids(self):
        # Simulate a collision without generating new keys until two suffixes match.
        peer = self.pair(self.a, "晨星")
        other = {**self.pair(self.b, "星桥"), "short_id": peer["short_id"]}
        with mock.patch("core.identity.list_peers", return_value=[peer, other]):
            reply = self.turn(f"发给{peer['short_id']}：正文")
            self.assertIn("完整身份 ID", reply)
            self.assertIn(peer["instance_id"], reply)
            self.assertIn(other["instance_id"], reply)
            self.assertIsNone(self.session.pending_diplomat)
            self.assertIn("待发件", self.turn(f"发给{other['instance_id']}：正文"))
            self.assertEqual(self.session.pending_diplomat["peer_id"], other["instance_id"])
        self.send.assert_not_called()

    def test_proposal_preview_and_confirmation_keep_the_id_across_renames(self):
        self.pair(self.a, "晨星")
        proposal = mail.build_peer_tool_proposal("晨星", "正文", data_dir=self.data)
        self.pair(self.a, "星桥")
        self.pair(self.b, "晨星")
        self.assertIn("星桥", mail.finish_peer_tool_proposal(self.session, proposal, data_dir=self.data))
        self.assertIn(self.a["instance_id"], mail.format_pending_diplomat_hint(self.session))
        self.pair(self.a, "北斗")
        self.pair(self.b, "星桥")
        hint = mail.format_pending_diplomat_hint(self.session)
        self.assertIn("北斗", hint)
        self.assertNotIn("星桥", hint)
        self.assertIn("北斗", self.turn("发吧"))
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]["to_id"], self.a["instance_id"])

    def test_confirmation_rejects_a_swapped_envelope(self):
        self.pair(self.a, "晨星")
        self.pair(self.b, "星桥")
        for other in (self.b, self.a):
            self.turn("发给晨星：确认时间")
            self.session.pending_diplomat["envelope"] = make_diplomatic_envelope(
                other["instance_id"], "DELIVER", "其他正文", data_dir=self.data,
            )
            self.assertIn("不一致", self.turn("发吧"))
            self.assertIsNone(self.session.pending_diplomat)
        self.turn("发给晨星：确认时间")
        del self.session.pending_diplomat["envelope"]["to_id"]
        self.assertIn("不一致", self.turn("发吧"))
        self.send.assert_not_called()

    def test_generation_plan_refreshes_display_only_and_stops_if_removed(self):
        self.pair(self.a, "晨星")
        plan = self.turn("写一份报告发给晨星")
        self.pair(self.a, "北斗")
        self.pair(self.b, "晨星")
        self.assertIn("北斗", mail.finish_generation(self.session, plan, "报告", data_dir=self.data))
        self.assertEqual(self.session.pending_diplomat["peer_id"], self.a["instance_id"])
        self.turn("取消")
        remove_peer(self.a["instance_id"], data_dir=self.data)
        self.assertIn("已移除", mail.finish_generation(self.session, plan, "报告", data_dir=self.data))
        self.assertIsNone(self.session.pending_diplomat)
        self.send.assert_not_called()

    def test_consult_resolves_observed_and_signed_names_against_entire_directory(self):
        self.pair(self.a, "晨星")
        update_agent_profile(agent_name="签名时称呼", data_dir=self.remote)
        envelope = make_diplomatic_envelope(self.local["instance_id"], "CONSULT", "确认时间", data_dir=self.remote)
        self.assertTrue(accept_envelope(envelope, data_dir=self.data))
        self.pair(self.a, "星桥")
        for query in ("晨星", "签名时称呼", "星桥", self.a["short_id"]):
            consult = find_open_consult(query, data_dir=self.data)
            self.assertEqual(consult["from_id"], self.a["instance_id"])
        self.pair(self.b, "晨星", "签名时称呼")
        for query in ("晨星", "签名时称呼"):
            self.assertIn("短号", self.turn(f"回复{query}：周五"))
        self.send.assert_not_called()
        self.assertIn("星桥", self.turn(f"回复{self.a['short_id']}：周五"))
        self.assertEqual(self.send.call_args.args[0]["to_id"], self.a["instance_id"])
