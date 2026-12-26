"""Comprehensive unit tests for WeChat Multi-File/Image Staging & Truthful Model Routing."""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app.backends as backends  # noqa: E402
import app.brain_config as brain_config  # noqa: E402
import app.mobile_gateway as mobile_gateway  # noqa: E402
import app.router as router  # noqa: E402
import scripts.cloud_node as cloud_node  # noqa: E402
from app.config import HudSettings  # noqa: E402
from app.doc_extract import (  # noqa: E402
    extract_attachment_file,
    extract_attachment_text_bytes,
    sanitize_attachment_filename,
)
from app.game_guard import AgyOfflineError  # noqa: E402


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    """Build a valid minimal .docx archive in memory using stdlib zipfile."""
    p_xml = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>"
        for p in paragraphs
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{p_xml}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


class DocExtractAndSanitizeTests(unittest.TestCase):
    def test_docx_and_text_extraction(self) -> None:
        docx_b = _make_docx_bytes(["第一章 绪论", "本文提出了一种跨模态检索架构。"])
        txt, status = extract_attachment_text_bytes(docx_b, "report_ch1.docx", max_chars=5000)
        self.assertEqual(status, "ok")
        assert txt is not None
        self.assertIn("第一章 绪论", txt)
        self.assertIn("跨模态检索架构", txt)

        gbk_csv = "姓名,分数\n张三,98\n".encode("gb18030")
        csv_txt, csv_st = extract_attachment_text_bytes(gbk_csv, "scores.csv", max_chars=5000)
        self.assertEqual(csv_st, "ok")
        self.assertIn("张三,98", csv_txt or "")

        png_fake = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        img_txt, img_st = extract_attachment_text_bytes(png_fake, "screen.png")
        self.assertIsNone(img_txt)
        self.assertEqual(img_st, "image")

    def test_sanitize_filename_prevents_traversal_and_keeps_chinese(self) -> None:
        self.assertEqual(sanitize_attachment_filename("../../etc/passwd", ".txt"), "passwd.txt")
        self.assertEqual(sanitize_attachment_filename(r"C:\fakepath\报告初稿 v2.docx"), "报告初稿_v2.docx")


class WeChatMultiFileStagingTests(unittest.TestCase):
    def setUp(self) -> None:
        cloud_node._reset_wecom_stage_for_test()
        self._orig_ack_sec = cloud_node.STAGE_ACK_DEBOUNCE_SEC
        self._orig_burst_sec = cloud_node.IMAGE_BURST_DEBOUNCE_SEC
        cloud_node.STAGE_ACK_DEBOUNCE_SEC = 0.06
        cloud_node.IMAGE_BURST_DEBOUNCE_SEC = 0.10

    def tearDown(self) -> None:
        cloud_node._reset_wecom_stage_for_test()
        cloud_node.STAGE_ACK_DEBOUNCE_SEC = self._orig_ack_sec
        cloud_node.IMAGE_BURST_DEBOUNCE_SEC = self._orig_burst_sec

    def test_instruction_during_download_claims_only_its_own_media(self):
        for kind in ("text", "voice"):
            with self.subTest(kind=kind):
                self._slow_image_case(kind)

    def _slow_image_case(self, kind, fail=False):
        c = cloud_node
        c._reset_wecom_stage_for_test()
        picture = dict(MsgType="image", MediaId="a", FromUserName="alpha")
        caption = dict(MsgType=kind, Content="请核对", Recognition="请核对", FromUserName="alpha")
        # Simulate a worker that starts only after the caption has claimed the basket.
        reserved = c._reserve_media(picture)
        arrived = threading.Event()
        wait = reserved[1]["ready"].wait

        def waiting(timeout):
            arrived.set()
            return wait(timeout)

        with (
            mock.patch.object(reserved[1]["ready"], "wait", side_effect=waiting),
            mock.patch.object(c, "_wecom_fetch_media", return_value=b"jpeg", side_effect=OSError if fail else None),
            mock.patch.object(c, "_answer_with_staged_attachments", return_value="done") as answer,
            mock.patch.object(c, "_answer_payload_unified", return_value="other") as plain,
            mock.patch.object(c, "_attach_pending_mail_hint", side_effect=lambda text: {"text": text}),
            mock.patch.object(c, "send_wechat") as send,
        ):
            job = threading.Thread(target=c._process_wecom_message, args=(caption, "stub"), daemon=True)
            job.start()
            self.assertTrue(arrived.wait(2))
            c._process_wecom_message(dict(caption, MsgType="text", FromUserName="beta"), "stub")
            plain.assert_called_once()
            c._process_wecom_message(picture, "stub", reservation=reserved)
            job.join(2)
            self.assertFalse(job.is_alive())
            self.assertEqual(send.call_count, 2)
            self.assertEqual(plain.call_count, 1)
            if fail:
                answer.assert_not_called()
                self.assertEqual(send.call_args.args[-1], c._MEDIA_RETRY)
            else:
                answer.assert_called_once()
                self.assertEqual(answer.call_args.args[0], "请核对")
                self.assertEqual(answer.call_args.args[1][0]["raw_bytes"], b"jpeg")
            self.assertIsNone(c._WECOM_STAGE["alpha"].burst_timer)

    def test_download_error_after_caption_never_sends_a_bare_instruction(self):
        self._slow_image_case("text", fail=True)

    def test_worker_cannot_rebind_an_incoming_file_to_a_later_task(self):
        c = cloud_node
        media = dict(MsgType="file", MediaId="doc", FileName="notes.txt", FromUserName="alpha")
        for original in ("a" * 32, ""):
            with (self.subTest(original=original), mock.patch.object(c, "_turn_targets",
                  return_value=(original, original)) as targets,
                  mock.patch.object(c, "_wecom_fetch_media", return_value=b"example"),
                  mock.patch.object(threading, "Timer")):
                reserved = c._reserve_media(media, "stub")
                targets.return_value = ("b" * 32, "b" * 32)
                c._process_wecom_message(media, "stub", reservation=reserved)
                items, _, _ = c._take_staged_attachments("alpha")
                self.assertEqual([item["target"] for item in items], [original])
                targets.assert_called_once_with("alpha", "stub")

    def test_spoken_review_never_reaches_model_or_claims_staged_files(self):
        c = cloud_node
        with (mock.patch.object(c, "_turn_targets", return_value=("", "")),
              mock.patch.object(c, "_answer_payload_unified") as model,
              mock.patch.object(c, "_take_staged_attachments", return_value=([], None, 0)) as take,
              mock.patch.object(c, "send_wechat") as send):
            c._process_wecom_message(dict(MsgType="voice", FromUserName="alpha",
                                         Recognition="授权 123456789ABC"), "stub")
            model.assert_not_called()
            take.assert_not_called()
            send.assert_called_once()

    def test_album_order_and_cancel_survive_late_downloads(self):
        c = cloud_node
        image = dict(MsgType="image", MediaId="a", FromUserName="alpha")
        control = dict(MsgType="text", Content="清空", FromUserName="alpha")
        with (
            mock.patch.object(c, "_wecom_fetch_media", side_effect=lambda mid: mid.encode()),
            mock.patch.object(c, "_answer_with_staged_attachments", return_value="ok") as answer,
            mock.patch.object(c, "send_wechat"), mock.patch.object(threading, "Timer") as timer,
        ):
            first = c._reserve_media(image)
            c._process_wecom_message(control, "stub")
            c._process_wecom_message(image, "stub", reservation=first)
            timer.assert_not_called()
            first = c._reserve_media(image)
            c._process_wecom_message(dict(image, MediaId="b"), "stub")
            timer.assert_not_called()
            c._process_wecom_message(image, "stub", reservation=first)
            stale = timer.call_args.args[1]
            c._process_wecom_message(dict(control, Content="排版"), "stub")
            stale()
            answer.assert_called_once()
            self.assertEqual([x["raw_bytes"] for x in answer.call_args.args[1]], [b"a", b"b"])

    def test_multi_file_plus_text_bundles_into_single_payload_with_real_names(self) -> None:
        docx_bytes = _make_docx_bytes(["摘要初稿内容"])
        bib_bytes = b"@article{smith2024, title={Deep Systems}}"
        media_map = {"m_docx": docx_bytes, "m_bib": bib_bytes}
        sent_wechat: list[str] = []
        desktop_payloads: list[dict] = []

        def _fake_forward(raw_body: bytes, token: str, timeout_sec: int = 65, is_wechat: bool = False):
            desktop_payloads.append(json.loads(raw_body.decode("utf-8")))
            return {"ok": True, "reply": "已核对完毕，引用与正文完全一致。"}

        with (
            mock.patch.object(cloud_node, "_wecom_fetch_media", side_effect=lambda mid: media_map[mid]),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=_fake_forward),
            mock.patch.object(cloud_node, "send_wechat", side_effect=lambda _t, m: sent_wechat.append(m)),
            mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]),
        ):
            # 1. Rapidly send 2 files -> consolidated into 1 debounced ack, 0 premature desktop calls
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "file", "MediaId": "m_docx", "FileName": "paper_v1.docx"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "file", "MediaId": "m_bib", "Title": "refs.bib"},
                "tok",
            )
            time.sleep(0.14)
            self.assertEqual(len(desktop_payloads), 0)
            self.assertEqual(len(sent_wechat), 1)
            self.assertIn("已暂存《paper_v1.docx》等 2 个附件（当前共 2 个待处理附件）", sent_wechat[0])

            # 2. Send standalone model switch BEFORE task -> does NOT consume staged files!
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "切到 Claude"},
                "tok",
            )
            self.assertEqual(len(desktop_payloads), 1)
            self.assertNotIn("attachments", desktop_payloads[0])
            self.assertIn("暂存的 2 个附件继续保留", sent_wechat[-1])

            # The cloud relay has no access to the owner's CLI catalog.
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "切换GPT12.7 Orbit"}, "tok",
            )
            self.assertNotIn("attachments", desktop_payloads[-1])
            self.assertIn("暂存的 2 个附件继续保留", sent_wechat[-1])
            # 3. Now send actual instruction -> flushes BOTH files + text in ONE /ask call!
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "帮我核对正文引用与 bib"},
                "tok",
            )
            self.assertEqual(len(desktop_payloads), 3)
            bundled = desktop_payloads[2]
            self.assertEqual(bundled["text"], "帮我核对正文引用与 bib")
            self.assertEqual(len(bundled["attachments"]), 2)
            self.assertEqual(bundled["attachments"][0]["name"], "paper_v1.docx")
            self.assertEqual(bundled["attachments"][1]["name"], "refs.bib")
            self.assertEqual(base64.b64decode(bundled["attachments"][0]["b64"]), docx_bytes)
            self.assertEqual(sent_wechat[-1], "已核对完毕，引用与正文完全一致。")

            # 4. Subsequent text has clean empty basket
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "谢谢"},
                "tok",
            )
            self.assertEqual(len(desktop_payloads), 4)
            self.assertNotIn("attachments", desktop_payloads[-1])

    def test_hold_mode_batches_images_and_clear_resets_basket(self) -> None:
        img1 = b"\xff\xd8\xff\xe0img1"
        img2 = b"\x89PNG\r\n\x1a\nimg2"
        media_map = {"i1": img1, "i2": img2}
        sent_wechat: list[str] = []
        desktop_payloads: list[dict] = []

        def _fake_forward(raw_body: bytes, token: str, timeout_sec: int = 65, is_wechat: bool = False):
            desktop_payloads.append(json.loads(raw_body.decode("utf-8")))
            return {"ok": True, "reply": "两张截图报错已汇总。"}

        with (
            mock.patch.object(cloud_node, "_wecom_fetch_media", side_effect=lambda mid: media_map[mid]),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=_fake_forward),
            mock.patch.object(cloud_node, "send_wechat", side_effect=lambda _t, m: sent_wechat.append(m)),
            mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]),
        ):
            # Hold mode -> 2 images -> Clear -> verify nothing sent
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "等我发完"},
                "tok",
            )
            self.assertIn("已开启多文件暂存", sent_wechat[-1])

            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "image", "MediaId": "i1"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "清空"},
                "tok",
            )
            self.assertEqual(sent_wechat[-1], "🗑 已清空暂存的附件。")
            self.assertEqual(len(desktop_payloads), 0)

            # Re-enable hold mode -> send 2 images -> send text -> single batch!
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "先收文件"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "image", "MediaId": "i1"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "image", "MediaId": "i2"},
                "tok",
            )
            time.sleep(0.14)
            self.assertEqual(len(desktop_payloads), 0)
            self.assertIn("已暂存 2 张图片（当前共 2 个待处理附件）", sent_wechat[-1])

            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "对比这两张截图"},
                "tok",
            )
            self.assertEqual(len(desktop_payloads), 1)
            self.assertEqual(len(desktop_payloads[0]["attachments"]), 2)
            self.assertEqual(desktop_payloads[0]["text"], "对比这两张截图")

    def test_standalone_album_burst_merges_multiple_images_into_one_call(self) -> None:
        img_bytes = b"\xff\xd8\xff\xe0album"
        sent_wechat: list[str] = []
        desktop_payloads: list[dict] = []

        def _fake_forward(raw_body: bytes, token: str, timeout_sec: int = 65, is_wechat: bool = False):
            desktop_payloads.append(json.loads(raw_body.decode("utf-8")))
            return {"ok": True, "reply": "三张图片综合分析完成。"}

        with (
            mock.patch.object(cloud_node, "_wecom_fetch_media", return_value=img_bytes),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=_fake_forward),
            mock.patch.object(cloud_node, "send_wechat", side_effect=lambda _t, m: sent_wechat.append(m)),
        ):
            for mid in ("b1", "b2", "b3"):
                cloud_node._process_wecom_message(
                    {"FromUserName": "boss", "MsgType": "image", "MediaId": mid},
                    "tok",
                )
            time.sleep(0.22)
            self.assertEqual(len(desktop_payloads), 1)
            self.assertEqual(len(desktop_payloads[0]["attachments"]), 3)
            self.assertIn("连发了 3 张图片", desktop_payloads[0]["text"])
            self.assertEqual(sent_wechat[-1], "三张图片综合分析完成。")

    def test_cloud_offline_extracts_docx_and_txt_and_prevents_fake_model_switch(self) -> None:
        from core import settings
        # Keep both the live dotenv refresh and standby state local to this fixture.
        instance = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env_file = instance / ".env"
        env_file.write_text("DOMESTIC_API_KEY=sk-test-dummy\n", encoding="utf-8")
        docx_bytes = _make_docx_bytes(["实验结论：模型准确率提升 4.2%。"])
        txt_bytes = "补充说明：推理延迟降低 18ms。".encode("utf-8")
        media_map = {"f_docx": docx_bytes, "f_txt": txt_bytes}
        sent_wechat: list[str] = []
        deepseek_requests: list[dict] = []

        class _FakeResp:
            def __init__(self, content: str) -> None:
                self._raw = json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_open(req, timeout=45):
            body = json.loads(req.data.decode("utf-8"))
            deepseek_requests.append(body)
            return _FakeResp("结论很清晰：准确率提升 4.2%，延迟下降 18ms。")

        with (
            mock.patch.dict("os.environ", {"DOMESTIC_API_KEY": "sk-test-dummy", "CLOUD_GLM_API_KEY": "",
                                           "JARVIS_DATA_DIR": str(instance), "JARVIS_ENV_FILE": str(env_file)}),
            mock.patch.object(settings, "_DOTENV_MANAGED_KEYS", {}),
            mock.patch.object(cloud_node, "_wecom_fetch_media", side_effect=lambda mid: media_map[mid]),
            mock.patch.object(cloud_node, "_try_forward_to_desktop", return_value=None),  # PC is OFF!
            mock.patch.object(cloud_node._DIRECT, "open", side_effect=_fake_open),
            mock.patch.object(cloud_node, "send_wechat", side_effect=lambda _t, m: sent_wechat.append(m)),
            mock.patch.object(cloud_node, "get_active_pending_followups", return_value=[]),
        ):
            # 1. Standalone switch while PC is off -> 0 Token truthful refusal (no DeepSeek API call!)
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "切换成 Claude"},
                "tok",
            )
            self.assertEqual(len(deepseek_requests), 0)
            self.assertIn("电脑当前未启动", sent_wechat[-1])
            self.assertIn("仅挂载了轻量 DeepSeek", sent_wechat[-1])

            # 2. Stage .docx + .txt while PC is off, then ask "用 Claude 总结这两份文档"
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "file", "MediaId": "f_docx", "FileName": "result.docx"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "file", "MediaId": "f_txt", "FileName": "notes.txt"},
                "tok",
            )
            cloud_node._process_wecom_message(
                {"FromUserName": "boss", "MsgType": "text", "Content": "用 Claude 总结这两份文档"},
                "tok",
            )
            self.assertEqual(len(deepseek_requests), 1)
            sent_msgs = deepseek_requests[0]["messages"]
            self.assertIn("严禁谎称", sent_msgs[0]["content"])
            self.assertIn("模型准确率提升 4.2%", sent_msgs[-1]["content"])
            self.assertIn("推理延迟降低 18ms", sent_msgs[-1]["content"])
            self.assertTrue(
                sent_wechat[-1].startswith("（注：电脑未启动，云端无法调用 Claude Opus，以下由云端 DeepSeek 先行应急处理：）")
            )
            self.assertIn("准确率提升 4.2%", sent_wechat[-1])


class MobileGatewayMultiAttachmentTests(unittest.TestCase):
    def test_mobile_gateway_saves_sanitized_original_filenames_and_reads_docx(self) -> None:
        captured: dict[str, object] = {}

        class _StubOrch:
            def submit(self, prompt, on_done, on_error, attachments=None, channel="desktop"):
                captured["prompt"] = prompt
                captured["attachments"] = list(attachments or [])
                captured["channel"] = channel
                on_done("收到两份实名附件。")

        gw = mobile_gateway.MobileGatewayServer(_StubOrch(), port=0)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), gw._make_handler())
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        created_files: list[Path] = []
        try:
            docx_b = _make_docx_bytes(["实验数据表"])
            payload = {
                "source": "wechat",
                "text": "对比分析",
                "attachments": [
                    {"name": "paper_v1.docx", "ext": ".docx", "b64": base64.b64encode(docx_b).decode("ascii")},
                    {"name": "../unsafe/data.csv", "ext": ".csv", "b64": base64.b64encode(b"a,b\n1,2").decode("ascii")},
                ],
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ask",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Authorization": f"Bearer {gw._token}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(res["ok"])
            atts: list[Path] = captured["attachments"]  # type: ignore[assignment]
            created_files.extend(atts)
            self.assertEqual(len(atts), 2)
            self.assertTrue(atts[0].name.endswith("_paper_v1.docx"))
            self.assertTrue(atts[1].name.endswith("_data.csv"))

            # Verify backends helper extracts .docx seamlessly
            extracted, st = extract_attachment_file(atts[0])
            self.assertEqual(st, "ok")
            self.assertIn("实验数据表", extracted or "")
            fmt_prompt = backends._format_attachment_prompt(atts)
            self.assertIn("实验数据表", fmt_prompt)
        finally:
            srv.shutdown()
            srv.server_close()
            for f in created_files:
                f.unlink(missing_ok=True)


class StickyModeAndTruthfulDisclosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self._ledger_db = Path(self._td.name) / "test_sticky.db"
        p_cfg = mock.patch.object(brain_config, "BRAIN_CONFIG_FILE", Path(self._td.name) / "empty_brain_cfg.json")
        p_cfg.start()
        self.addCleanup(p_cfg.stop)
        self._tiers_stub = {
            "fast": "gemini-4-hydrogen",
            "hydrogen_med": "Gemini 4 Hydrogen (Medium)",
            "carbon_med": "gemini-4-carbon",
            "carbon_high": "gemini-4-carbon",
            "neon_high": "gemini-4-neon",
            "neon_xhigh": "Gemini 4 Neon (XHigh)",
            "sonnet_low": "Claude Sonnet 5.5 (Low)",
            "sonnet_med": "Claude Sonnet 5.5 (Medium)",
            "sonnet_high": "Claude Sonnet 5.5 (High)",
            "opus_low": "Claude Opus 5.5 (Low)",
            "claude_med": "claude-sonnet-4-6",
            "claude_high": "claude-opus-4-6",
            "gpt_go": "gpt-6.2-sol",
            "gpt_deep": "gpt-6.2-astra",
        }

    def test_parse_standalone_mode_switch_variants(self) -> None:
        self.assertEqual(router.parse_standalone_mode_switch("/claude"), "claude")
        self.assertEqual(router.parse_standalone_mode_switch("/sonnet"), "sonnet")
        self.assertEqual(router.parse_standalone_switch("/sonnet high"), ("sonnet", "high"))
        self.assertEqual(router.parse_standalone_switch("/sonnet 高"), ("sonnet", "high"))
        self.assertEqual(router.parse_standalone_switch("切Claude sonnet 高"), ("sonnet", "high"))
        self.assertEqual(router.parse_standalone_switch("切 Claude Sonnet 5.5 高"), ("sonnet", "high"))
        self.assertEqual(router.parse_standalone_switch("切Claude sonnet低"), ("sonnet", "low"))
        self.assertEqual(router.parse_standalone_switch("切 opus 低"), ("claude", "low"))
        self.assertEqual(router.parse_standalone_switch("切 neon 极高"), ("gemini", "xhigh"))
        self.assertEqual(router.parse_standalone_mode_switch("切换成 Claude"), "claude")
        self.assertEqual(router.parse_standalone_mode_switch("帮我把模型切换到 Claude Opus 吧！"), "claude")
        self.assertEqual(router.parse_standalone_mode_switch("换 GPT 模型"), "gpt")
        self.assertEqual(router.parse_standalone_mode_switch("改用 Gemini"), "gemini")
        self.assertEqual(router.parse_standalone_mode_switch("切回自动"), "auto")
        self.assertEqual(router.parse_standalone_mode_switch("恢复默认模式"), "auto")
        self.assertEqual(
            router.parse_standalone_mode_switch("【来源：远程移动入口（安全提示）】\n切换成 Claude"),
            "claude",
        )
        # Effort extraction must NOT false-trigger on compound words in prose
        self.assertIsNone(router.extract_explicit_effort("用 Claude 帮我把英文翻译成中文"))
        self.assertIsNone(router.extract_explicit_effort("帮我排查高并发低延迟代码"))
        self.assertEqual(router.extract_explicit_effort("日常闲聊模型改为 Hydrogen 中"), "medium")
        # Utterances with actual task body must NOT be treated as standalone switch
        self.assertIsNone(router.parse_standalone_mode_switch("切Claude，聊会"))
        self.assertIsNone(router.parse_standalone_mode_switch("用 Claude 帮我润色这段摘要：本文提出..."))
        self.assertEqual(router.extract_explicit_mode("切换到 Claude 帮我润色这段摘要"), "claude")
        self.assertEqual(router.extract_explicit_mode("切Claude sonnet 高，帮我润色这段摘要"), "sonnet")

    def test_sticky_mode_persists_across_turns_and_truthfully_discloses_downgrade(self) -> None:
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self._ledger_db)
        try:
            routes_seen: list[tuple[str, str | None]] = []
            game_flag = {"on": False}

            async def _fake_agy_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff="", **_):
                routes_seen.append((route.provider, route.model))
                return "这是由真实目标模型给出的严谨分析结论。"

            async def _fake_dom_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff=""):
                routes_seen.append((route.provider, route.model))
                return "第一行结论\n第二行细节\n第三行补充\n第四行建议\n第五行收尾"

            orch._channels["mobile"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]
            orch._channels["mobile"].runners["domestic"].ask = _fake_dom_ask  # type: ignore[method-assign]
            orch._channels["desktop"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]

            def _call_sync(text: str, channel: str = "mobile") -> str:
                evt = threading.Event()
                box: dict[str, str] = {}
                orch.submit(
                    text,
                    on_done=lambda r: (box.setdefault("out", r), evt.set()),
                    on_error=lambda e: (box.setdefault("out", f"ERR:{e}"), evt.set()),
                    channel=channel,
                )
                self.assertTrue(evt.wait(timeout=10.0))
                return box["out"]

            with (
                mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(
                    backends,
                    "is_fullscreen_or_game_active",
                    side_effect=lambda: (game_flag["on"], "fullscreen:BlackMyth" if game_flag["on"] else ""),
                ),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
                mock.patch.object(orch, "_safe_memory_guard", side_effect=AssertionError("skip")),
            ):
                # Allow _safe_memory_guard to return clean dict
                async def _noop_guard(sweep_done_today: bool = False) -> dict:
                    return {"alerts": []}

                orch._safe_memory_guard = _noop_guard  # type: ignore[method-assign]

                # 1. Standalone switch on WeChat (mobile channel, with remote wrapper header)
                ack = _call_sync("【来源：远程移动入口】\n切换成 Claude", channel="mobile")
                self.assertIn("已锁定切换至 Claude Opus", ack)
                self.assertEqual(orch._channels["mobile"].sticky_mode, "claude")
                self.assertIsNone(orch._channels["desktop"].sticky_mode)
                self.assertEqual(len(routes_seen), 0)  # 0 Token!

                # 2. Next turn on mobile MUST route to Claude (not Hydrogen!)
                r1 = _call_sync("【来源：远程移动入口】\n今天帮我审一下实验设计", channel="mobile")
                self.assertEqual(routes_seen[-1], ("agy", "claude-sonnet-4-6"))
                self.assertNotIn("实况说明", r1)

                # 3. Desktop channel remains independent on AUTO (Hydrogen)!
                _call_sync("今天几号", channel="desktop")
                self.assertEqual(routes_seen[-1], ("agy", "gemini-4-hydrogen"))

                # 4. Turn on GameGuard while mobile is locked to Claude -> falls back to DeepSeek·静音 WITH honest disclosure!
                game_flag["on"] = True
                r_downgraded = _call_sync("【来源：远程移动入口】\n继续看下第二段", channel="mobile")
                self.assertEqual(routes_seen[-1][0], "domestic")
                lines = r_downgraded.splitlines()
                self.assertEqual(lines[:-1], ["第一行结论", "第二行细节", "第三行补充", "第四行建议", "第五行收尾"])
                self.assertIn("（实况说明：您指定了 Claude Opus，因全屏游戏零打扰模式启用", lines[-1])
                self.assertIn("DeepSeek·静音 代答。）", lines[-1])

                # 5. Offline / failure fallback when GameGuard is off also discloses honestly!
                game_flag["on"] = False

                async def _failing_overseas(*args, **kwargs):
                    raise AgyOfflineError("overseas proxy unreachable")

                orch._channels["mobile"].runners["agy"].ask = _failing_overseas  # type: ignore[method-assign]
                orch._channels["mobile"].runners["codex"].ask = _failing_overseas  # type: ignore[method-assign]
                orch._channels["mobile"].runners["watergate"].ask = _failing_overseas  # type: ignore[method-assign]
                with mock.patch.dict("os.environ", {"DOMESTIC_API_KEY": "sk-dummy"}, clear=False):
                    r_offline_fb = _call_sync("【来源：远程移动入口】\n再分析下结论", channel="mobile")
                self.assertIn("（实况说明：您指定了 Claude Opus，因远端网络或代理暂不可达", r_offline_fb)

                # 6. Switch back to auto ("切回自动") clears sticky_mode
                orch._channels["mobile"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]
                reset_ack = _call_sync("【来源：远程移动入口】\n切回自动", channel="mobile")
                self.assertEqual(reset_ack, "已切回 AUTO 智能调度模式。")
                self.assertIsNone(orch._channels["mobile"].sticky_mode)

                _call_sync("【来源：远程移动入口】\n随便聊聊", channel="mobile")
                self.assertEqual(routes_seen[-1], ("agy", "gemini-4-hydrogen"))
        finally:
            orch.shutdown()


class ColloquialUpgradeAndZeroLeakEscalateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self._ledger_dir = Path(self._td.name)
        p_cfg = mock.patch.object(brain_config, "BRAIN_CONFIG_FILE", self._ledger_dir / "empty_brain_cfg.json")
        p_cfg.start()
        self.addCleanup(p_cfg.stop)
        self._tiers_stub = {
            "fast": "gemini-4-hydrogen",
            "hydrogen_med": "Gemini 4 Hydrogen (Medium)",
            "carbon_med": "gemini-4-carbon",
            "carbon_high": "gemini-4-carbon",
            "neon_high": "gemini-4-neon",
            "neon_xhigh": "Gemini 4 Neon (XHigh)",
            "sonnet_low": "Claude Sonnet 5.5 (Low)",
            "sonnet_med": "Claude Sonnet 5.5 (Medium)",
            "sonnet_high": "Claude Sonnet 5.5 (High)",
            "opus_low": "Claude Opus 5.5 (Low)",
            "claude_med": "claude-sonnet-4-6",
            "claude_high": "claude-opus-4-6",
            "gpt_go": "gpt-6.2-sol",
            "gpt_deep": "gpt-6.2-astra",
        }

    def test_colloquial_upgrade_and_presentation_routing(self) -> None:
        with (
            mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
            mock.patch.object(router, "_is_overseas_reachable", return_value=True),
        ):
            # Exact user phrase that leaked earlier -> must go directly to Gemini Neon High!
            r1 = router.decide_route(
                "jarvis切gemini 稍微高一点的模型，帮我做一下PPT和稿子，用于文献分享。算临时聊天。相关文件我顺序发你",
                mode="gemini",
            )
            self.assertEqual(r1.model, "gemini-4-neon")
            self.assertEqual(r1.effort, "high")

            # Auto mode colloquial upgrade phrases -> Neon High
            for msg in (
                "用强一点的模型帮我拆解这篇文献",
                "换好点的模型认真写一份组会汇报",
                "满血模型帮我理清思路",
            ):
                r = router.decide_route(msg, mode="auto")
                self.assertEqual(r.model, "gemini-4-neon", f"failed for: {msg}")
                self.assertEqual(r.effort, "high")

            # Colloquial apex phrase -> Claude Opus High
            r_apex = router.decide_route("用顶配模型审一下回复信", mode="auto")
            self.assertEqual(r_apex.model, "claude-opus-4-6")

            # Family-preserving escalation
            self.assertEqual(router.build_escalated_route("research_deep", family_mode="gemini").model, "gemini-4-neon")
            self.assertEqual(router.build_escalated_route("research_deep", family_mode="gpt").model, "gpt-6.2-astra")

    def test_orchestrator_intercepts_escalate_in_gemini_mode_and_never_leaks(self) -> None:
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self._ledger_dir / "esc.db")
        try:
            calls: list[tuple[str | None, str]] = []
            game_flag = {"on": False}

            async def _fake_agy_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff="", **_):
                calls.append((route.model, prompt))
                if len(calls) == 1:
                    return "[ESCALATE:research_deep]"
                if "系统强制要求" in prompt:
                    return "已直接为您梳理文献分享结构，请发具体文档。"
                return "已由 Neon High 接管，请发文献文件我帮您做 PPT 大纲与讲稿。"

            async def _fake_dom_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff=""):
                calls.append((route.model, prompt))
                if "系统强制要求" not in prompt:
                    return "[ESCALATE:research_deep]"
                return "当前静音应急通道直答：请发文件或提纲需求。"

            orch._channels["mobile"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]
            orch._channels["mobile"].runners["domestic"].ask = _fake_dom_ask  # type: ignore[method-assign]

            def _call_sync(text: str) -> str:
                evt = threading.Event()
                box: dict[str, str] = {}
                orch.submit(
                    text,
                    on_done=lambda r: (box.setdefault("out", r), evt.set()),
                    on_error=lambda e: (box.setdefault("out", f"ERR:{e}"), evt.set()),
                    channel="mobile",
                )
                self.assertTrue(evt.wait(timeout=10.0))
                return box["out"]

            with (
                mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(
                    backends,
                    "is_fullscreen_or_game_active",
                    side_effect=lambda: (game_flag["on"], "fullscreen:Test" if game_flag["on"] else ""),
                ),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                async def _noop_guard(sweep_done_today: bool = False) -> dict:
                    return {"alerts": []}

                orch._safe_memory_guard = _noop_guard  # type: ignore[method-assign]

                # 1. Explicit gemini mode must still intercept [ESCALATE:research_deep] and stay in Gemini (Neon High)
                reply1 = _call_sync("用gemini帮我看看这事")
                self.assertNotIn("[ESCALATE", reply1)
                self.assertIn("Neon High", reply1)
                self.assertEqual(calls[0][0], "gemini-4-hydrogen")
                self.assertEqual(calls[1][0], "gemini-4-neon")

                # 2. During GameGuard (domestic), pure [ESCALATE:...] must trigger direct-answer retry and NEVER leak!
                game_flag["on"] = True
                with mock.patch.dict("os.environ", {"DOMESTIC_API_KEY": "sk-dummy"}, clear=False):
                    reply2 = _call_sync("继续帮我整理")
                self.assertNotIn("[ESCALATE", reply2)
                self.assertIn("当前静音应急通道直答", reply2)
        finally:
            orch.shutdown()

    def test_cloud_deepseek_never_leaks_escalate(self) -> None:
        class _FakeResp:
            def __init__(self, text: str) -> None:
                self._raw = json.dumps({"choices": [{"message": {"content": text}}]}).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        responses = ["[ESCALATE:research_deep]", "已整理完毕，请发相关文献内容。"]
        idx = {"i": 0}

        def _fake_open(_req, timeout=45):
            txt = responses[min(idx["i"], len(responses) - 1)]
            idx["i"] += 1
            return _FakeResp(txt)

        with (
            mock.patch.dict("os.environ", {"DOMESTIC_API_KEY": "sk-test"}, clear=False),
            mock.patch.object(cloud_node._DIRECT, "open", side_effect=_fake_open),
        ):
            out = cloud_node._cloud_deepseek_fallback("帮我做PPT和稿子")
        self.assertEqual(idx["i"], 2)
        self.assertNotIn("[ESCALATE", out)
        self.assertIn("已整理完毕", out)
        self.assertNotIn("Ctrl+L", out)
        self.assertNotIn("黑匣子", out)
        self.assertTrue(out.endswith("\n——DeepSeek"))

    def test_status_query_zero_token_desktop_game_and_cloud(self) -> None:
        self.assertTrue(router.is_model_status_query("你现在走的是哪个大脑"))
        self.assertTrue(router.is_model_status_query("【来源：远程移动入口】\n请问现在用的是什么模型？"))
        self.assertTrue(router.is_model_status_query("/status"))
        self.assertFalse(router.is_model_status_query("你现在走的是哪个大脑，顺便帮我改个Bug"))

        # 1. Cloud standby node: 0 API calls, truthful DeepSeek disclosure
        with mock.patch.object(cloud_node._DIRECT, "open", side_effect=AssertionError("must not call DeepSeek")):
            cloud_status = cloud_node._cloud_deepseek_fallback("你现在走的是哪个大脑")
        self.assertIn("云端顶班节点", cloud_status)
        self.assertIn("DeepSeek", cloud_status)

        # 2. Desktop engine during GameGuard: 0 LLM calls, truthful GameGuard DeepSeek disclosure
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self._ledger_dir / "status.db")
        try:
            async def _boom(*args, **kwargs):
                raise AssertionError("status query must be 0-token")

            orch._channels["mobile"].runners["agy"].ask = _boom  # type: ignore[method-assign]
            orch._channels["mobile"].runners["domestic"].ask = _boom  # type: ignore[method-assign]

            evt = threading.Event()
            box: dict[str, str] = {}
            with (
                mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(True, "fullscreen:DeltaForce")),
            ):
                orch.submit(
                    "【来源：远程移动入口】\n你现在走的是哪个大脑",
                    on_done=lambda r: (box.setdefault("out", r), evt.set()),
                    on_error=lambda e: (box.setdefault("out", f"ERR:{e}"), evt.set()),
                    channel="mobile",
                )
                self.assertTrue(evt.wait(timeout=10.0))
            self.assertIn("本机全屏游戏静音", box["out"])
            self.assertIn("DeepSeek", box["out"])
            self.assertNotIn("Hydrogen", box["out"])
        finally:
            orch.shutdown()

    def test_persistent_switch_with_task_locks_channel_and_stamps_provenance(self) -> None:
        # Verify DomesticOpenAIRunner injects [本轮真实执行引擎] into dynamic user message
        dom_runner = backends.DomesticOpenAIRunner()
        seen_msgs: list[list[dict]] = []

        def _fake_dom_sync(_url, _key, _model, messages, *, tools=None):
            seen_msgs.append(messages)
            return "实测答复"

        with (
            mock.patch.dict("os.environ", {"DOMESTIC_API_KEY": "sk-dummy"}, clear=False),
            mock.patch.object(dom_runner, "_call_sync", side_effect=_fake_dom_sync),
        ):
            import asyncio

            dom_route = router.RouteDecision("domestic", "deepseek-chat", "medium", "DeepSeek·静音", "游戏静音")
            asyncio.run(dom_runner.ask("你用的什么模型", dom_route, [], []))
        self.assertIn("[本轮真实执行引擎", seen_msgs[0][-1]["content"])
        self.assertIn("model=deepseek-chat", seen_msgs[0][-1]["content"])

        # Verify persistent switch+task ("切gemini 稍微高一点的模型，帮我做PPT...") locks sticky_mode & sticky_high_tier
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self._ledger_dir / "pers.db")
        try:
            routes_seen: list[str | None] = []

            async def _fake_agy_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff="", **_):
                routes_seen.append(route.model)
                return "收到，请发相关文献，我按 Neon High 为您搭建 PPT 与讲稿。"

            orch._channels["mobile"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]

            def _call_sync(text: str) -> str:
                evt = threading.Event()
                box: dict[str, str] = {}
                orch.submit(
                    text,
                    on_done=lambda r: (box.setdefault("out", r), evt.set()),
                    on_error=lambda e: (box.setdefault("out", f"ERR:{e}"), evt.set()),
                    channel="mobile",
                )
                self.assertTrue(evt.wait(timeout=10.0))
                return box["out"]

            with (
                mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                async def _noop_guard(sweep_done_today: bool = False) -> dict:
                    return {"alerts": []}

                orch._safe_memory_guard = _noop_guard  # type: ignore[method-assign]

                r1 = _call_sync("【来源：远程移动入口】\n切gemini 稍微高一点的模型，帮我做PPT和稿子")
                self.assertEqual(routes_seen[-1], "gemini-4-neon")
                self.assertEqual(orch._channels["mobile"].sticky_mode, "gemini")
                self.assertTrue(orch._channels["mobile"].sticky_high_tier)
                self.assertNotIn("Ctrl+L", r1)
                self.assertNotIn("黑匣子", r1)
                self.assertTrue(r1.endswith("\n——gemini-4-neon"))

                # Follow-up short message MUST stay on gemini-4-neon (no drop back to Hydrogen!)
                r2 = _call_sync("【来源：远程移动入口】\n这是补充背景")
                self.assertEqual(routes_seen[-1], "gemini-4-neon")
                self.assertNotIn("\n——", r2)
                self.assertEqual(orch._channels["mobile"].last_actual_model, "gemini-4-neon")
        finally:
            orch.shutdown()

    def test_sonnet_and_explicit_effort_switching_end_to_end(self) -> None:
        orch = backends.SessionOrchestrator(HudSettings(mode="auto"), ledger_path=self._ledger_dir / "sonnet.db")
        try:
            routes_seen: list[tuple[str | None, str, str]] = []

            async def _fake_agy_ask(prompt, route, vault_cards, guard_alerts, attachments=None, recent_handoff="", **_):
                routes_seen.append((route.model, route.effort, route.tag))
                return "Sonnet 审阅完成。"

            orch._channels["desktop"].runners["agy"].ask = _fake_agy_ask  # type: ignore[method-assign]

            def _ask_desk(text: str) -> str:
                evt = threading.Event()
                box: dict[str, str] = {}
                orch.submit(
                    text,
                    on_done=lambda r: (box.setdefault("out", r), evt.set()),
                    on_error=lambda e: (box.setdefault("out", f"ERR:{e}"), evt.set()),
                    channel="desktop",
                )
                self.assertTrue(evt.wait(timeout=10.0))
                return box["out"]

            with (
                mock.patch.object(router, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(backends, "get_model_tiers", return_value=self._tiers_stub),
                mock.patch.object(router, "_is_overseas_reachable", return_value=True),
                mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
                mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
                mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            ):
                async def _noop_guard(sweep_done_today: bool = False) -> dict:
                    return {"alerts": []}

                orch._safe_memory_guard = _noop_guard  # type: ignore[method-assign]

                # 1. Exact user input "切Claude sonnet 高" -> 0-token lock to Claude Sonnet 5.5 (High)
                ack = _ask_desk("切Claude sonnet 高")
                self.assertEqual(len(routes_seen), 0)
                self.assertEqual(orch._channels["desktop"].sticky_mode, "sonnet")
                self.assertEqual(orch._channels["desktop"].sticky_effort, "high")
                self.assertTrue(orch._channels["desktop"].sticky_high_tier)
                self.assertEqual(orch.active_mode, "claude")  # HUD button stays compatible
                self.assertIn("Claude Sonnet", ack)
                self.assertIn("Claude Sonnet 5.5 (High)", ack)

                # 2. Next short turn stays on Claude Sonnet 5.5 (High)
                _ask_desk("帮我看看这段引言")
                self.assertEqual(routes_seen[-1], ("Claude Sonnet 5.5 (High)", "high", "Sonnet·H"))

                # 3. Switch to Opus Low ("切 opus 低") -> 0-token lock to Claude Opus 5.5 (Low)
                ack_low = _ask_desk("切 opus 低")
                self.assertIn("Claude Opus 5.5 (Low)", ack_low)
                _ask_desk("简单回复一句")
                self.assertEqual(routes_seen[-1], ("Claude Opus 5.5 (Low)", "low", "Opus·L"))

                # 4. Inline switch + task ("切 Claude Sonnet 5.5 中，帮我润色")
                _ask_desk("切 Claude Sonnet 5.5 中，帮我润色")
                self.assertEqual(orch._channels["desktop"].sticky_mode, "sonnet")
                self.assertEqual(orch._channels["desktop"].sticky_effort, "medium")
                self.assertEqual(routes_seen[-1], ("Claude Sonnet 5.5 (Medium)", "medium", "Sonnet·M"))

                # 5. Route matching strictly distinguishes sonnet vs opus
                opus_route = router.RouteDecision("agy", "Claude Opus 5.5 (Medium)", "medium", "Opus·M", "test")
                sonnet_route = router.RouteDecision("agy", "Claude Sonnet 5.5 (High)", "high", "Sonnet·H", "test")
                self.assertFalse(router.is_route_matching_mode(opus_route, "sonnet"))
                self.assertTrue(router.is_route_matching_mode(sonnet_route, "sonnet"))
                self.assertEqual(router.build_escalated_route("apex", family_mode="sonnet").model, "Claude Sonnet 5.5 (High)")

                # 6. Cloud standby node wakes desktop & blocks fake switch on "sonnet"
                self.assertTrue(cloud_node._should_auto_wake_desktop("切Claude sonnet 高"))
                self.assertTrue(cloud_node._should_auto_wake_desktop("用 Claude Sonnet 帮我润色"))
                self.assertIn("无 Claude / GPT / Gemini 账号通道", cloud_node._cloud_standby_standalone_switch_reply("sonnet"))
        finally:
            orch.shutdown()


if __name__ == "__main__":
    unittest.main()
