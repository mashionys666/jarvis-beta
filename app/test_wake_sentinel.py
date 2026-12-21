"""Unit tests for Wake Sentinel and Cloud-to-Full-Power auto-awakening."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import LEGACY_PROXY_NAME  # noqa: E402
from core.identity import update_agent_profile  # noqa: E402
from scripts import cloud_node  # noqa: E402
from scripts import wake_sentinel  # noqa: E402


class TestWakeSentinelHubAndAutoWake(unittest.TestCase):
    def setUp(self) -> None:
        cloud_node._SENTINEL.reset_for_test()

    def tearDown(self) -> None:
        cloud_node._SENTINEL.reset_for_test()

    def test_sentinel_hub_poll_enqueue_and_ack(self) -> None:
        self.assertFalse(cloud_node._SENTINEL.is_online())
        received: list[dict | None] = []

        def _poller() -> None:
            cmd = cloud_node._SENTINEL.poll(host="TEST-PC", timeout=5.0)
            received.append(cmd)
            if cmd:
                cloud_node._SENTINEL.ack(cmd["id"], {"ok": True, "steps": {LEGACY_PROXY_NAME: "launched_port_ready", "hud": "ports_ready"}})

        t = threading.Thread(target=_poller, daemon=True)
        t.start()

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not cloud_node._SENTINEL.is_online():
            time.sleep(0.02)
        self.assertTrue(cloud_node._SENTINEL.is_online())

        res = cloud_node._SENTINEL.enqueue_and_wait("wake_full", timeout=3.0)
        t.join(timeout=2.0)

        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("steps", {}).get("hud"), "ports_ready")
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["action"], "wake_full")
        self.assertEqual(cloud_node._SENTINEL.status_dict().get("host"), "TEST-PC")

    def test_wake_full_regex_and_auto_wake_rules(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"JARVIS_DATA_DIR": directory, "JARVIS_TEST_MODE": "1"}))
        for txt in (
            "拉起满血",
            "/wake",
            "/wake full",
            "唤醒满血",
            "启动jarvis",
            "打开电脑端满血",
            "切回满血",
            "启动满血jarvis",
            "打开满血版jarvis",
            "帮我启动满血jarvis",
            "拉起jarvis",
            "唤醒满血版贾维斯",
            "启动代理和Jarvis",
            f"启动{LEGACY_PROXY_NAME.upper()}和Jarvis",
        ):
            self.assertTrue(cloud_node._is_full_wake_command(txt), f"should match: {txt}")

        for txt in ("拉起满血顺便看股票", "今天天气", "你现在走的是哪个大脑", "帮我启动满血jarvis然后看下今天日程"):
            self.assertFalse(cloud_node._is_full_wake_command(txt), f"should not match: {txt}")

        self.assertTrue(cloud_node._should_auto_wake_desktop("切claude"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("/gpt 帮我重构这段代码"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("切gemini高一点 看下研究论文"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("启动代理并打开Jarvis"))
        self.assertTrue(cloud_node._should_auto_wake_desktop(f"启动{LEGACY_PROXY_NAME.upper()}并打开Jarvis"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("帮我启动满血jarvis然后看下今天日程"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("帮我关机"))
        self.assertTrue(cloud_node._should_auto_wake_desktop("看下这张截图", require_desktop=True))
        self.assertFalse(cloud_node._should_auto_wake_desktop("你现在走的是哪个大脑"))
        update_agent_profile(agent_name="星桥")
        self.assertTrue(cloud_node._is_full_wake_command("请启动星桥"))
        self.assertFalse(cloud_node._is_full_wake_command("请启动贾维斯"))
        self.assertFalse(cloud_node._should_auto_wake_desktop("帮我翻译这句英文：hello world"))

    def test_sentinel_mark_disconnected_clears_online_when_idle(self) -> None:
        cloud_node._SENTINEL.touch()
        self.assertTrue(cloud_node._SENTINEL.is_online())
        cloud_node._SENTINEL.mark_disconnected()
        self.assertFalse(cloud_node._SENTINEL.is_online())

    def test_answer_payload_unified_auto_wakes_and_retries_desktop(self) -> None:
        cloud_node._SENTINEL._last_seen_mono = time.monotonic()
        calls = {"forward": 0, "wake": 0}

        def _fake_forward(raw_body: bytes, secret_token: str, timeout_sec: float = 255, is_wechat: bool = False):
            calls["forward"] += 1
            if calls["forward"] == 1:
                return None
            return {"ok": True, "reply": "满血 Claude 已处理完成。"}

        def _fake_wake(raw: bytes, secret_token: str, *, is_wechat: bool = False):
            calls["wake"] += 1
            return _fake_forward(raw, secret_token, is_wechat=is_wechat)

        with (
            mock.patch.object(cloud_node, "_try_forward_to_desktop", side_effect=_fake_forward),
            mock.patch.object(cloud_node, "_try_wake_desktop_and_retry", side_effect=_fake_wake),
            mock.patch.object(cloud_node, "_cloud_deepseek_fallback") as ds_mock,
        ):
            reply = cloud_node._answer_payload_unified({"text": "切claude帮我改论文"}, "切claude帮我改论文", "tok")

        self.assertEqual(calls["forward"], 2)
        self.assertEqual(calls["wake"], 1)
        self.assertEqual(reply, "满血 Claude 已处理完成。")
        ds_mock.assert_not_called()

    def test_cloud_status_query_reports_sentinel_online(self) -> None:
        cloud_node._SENTINEL._last_seen_mono = time.monotonic()
        reply = cloud_node._cloud_deepseek_fallback("你现在走的是哪个大脑", raw_user_text="你现在走的是哪个大脑")
        self.assertIn("Wake Sentinel 在线", reply)
        self.assertIn("DeepSeek", reply)

    def test_execute_wake_full_orders_proxy_client_before_hud(self) -> None:
        self.enterContext(mock.patch("core.proxy_status.wininet_proxy", return_value=""))
        self.enterContext(mock.patch("core.proxy_status.get_proxy_url", return_value="http://127.0.0.1:19651"))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proxy_client_exe = tmp / "proxy-client.exe"
            proxy_client_exe.write_bytes(b"mz")
            hud_py = tmp / "jarvis_hud.py"
            hud_py.write_text("print('hud')", encoding="utf-8")

            open_ports: set[int] = set()
            launched: list[list[str]] = []

            def _fake_port(host: str, port: int, timeout: float = 0.4) -> bool:
                return port in open_ports

            def _fake_popen(cmd: list[str], cwd: Path | None = None) -> None:
                launched.append(cmd)
                if cmd[0] == str(proxy_client_exe):
                    open_ports.add(19651)
                elif "jarvis_hud.py" in " ".join(cmd):
                    open_ports.add(wake_sentinel.DEFAULT_HUD_IPC_PORT)
                    open_ports.add(wake_sentinel.DEFAULT_GATEWAY_PORT)

            res = wake_sentinel.execute_wake_full(
                proxy_client_exe=proxy_client_exe,
                hud_script=hud_py,
                proxy_timeout=2.0,
                hud_timeout=2.0,
                port_check_fn=_fake_port,
                proc_check_fn=lambda name: False,
                popen_fn=_fake_popen,
            )

        self.assertTrue(res.get("ok"), res)
        self.assertEqual(len(launched), 2)
        self.assertEqual(launched[0][0], str(proxy_client_exe))
        self.assertIn("jarvis_hud.py", " ".join(launched[1]))
        self.assertIn("--hidden", launched[1])
        self.assertEqual(res["steps"][LEGACY_PROXY_NAME], "launched_port_ready")
        self.assertEqual(res["steps"]["hud"], "ports_ready")

    def test_https_handler_poll_status_and_ack_roundtrip(self) -> None:
        import ipaddress
        import ssl
        from datetime import datetime, timedelta, timezone
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        from http.server import ThreadingHTTPServer
        import urllib.request

        handler_cls = cloud_node.make_cloud_handler("test-tok", cloud_node._RateGuard())
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.now(timezone.utc)
        san = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
        cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).serial_number(1)
                .public_key(key.public_key()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(hours=1)).add_extension(san, critical=False)
                .sign(key, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        (root / "cert.pem").write_bytes(cert.public_bytes(pem))
        (root / "key.pem").write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                         serialization.NoEncryption()))
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(root / "cert.pem", root / "key.pem")
        srv.socket = server.wrap_socket(srv.socket, server_side=True)
        context = ssl.create_default_context(cafile=str(root / "cert.pem"))
        port = srv.server_address[1]
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))
        ack_holder: dict = {}

        def _client() -> None:
            req = urllib.request.Request(
                f"https://127.0.0.1:{port}/sentinel/poll?host=TEST-PC",
                headers={"Authorization": "Bearer test-tok"},
                method="GET",
            )
            with opener.open(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            cmd = data.get("cmd")
            ack_holder["cmd"] = cmd
            if cmd:
                body = json.dumps({"id": cmd["id"], "ok": True, "steps": {"hud": "ports_ready"}}).encode("utf-8")
                ack_req = urllib.request.Request(
                    f"https://127.0.0.1:{port}/sentinel/ack",
                    data=body,
                    headers={"Authorization": "Bearer test-tok", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(ack_req, timeout=5.0) as ack_resp:
                    ack_holder["ack_status"] = ack_resp.status

        try:
            t_cli = threading.Thread(target=_client, daemon=True)
            t_cli.start()

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not cloud_node._SENTINEL.is_online():
                time.sleep(0.02)

            st_req = urllib.request.Request(
                f"https://127.0.0.1:{port}/sentinel/status",
                headers={"Authorization": "Bearer test-tok"},
                method="GET",
            )
            with opener.open(st_req, timeout=5.0) as st_resp:
                st_status = st_resp.status
                st_body = json.loads(st_resp.read().decode("utf-8"))

            res = cloud_node._SENTINEL.enqueue_and_wait("wake_full", timeout=3.0)
            t_cli.join(timeout=2.0)

            self.assertEqual(st_status, 200)
            self.assertTrue(st_body.get("online"))
            self.assertEqual(ack_holder.get("ack_status"), 200)
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("id"), ack_holder["cmd"]["id"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
