from __future__ import annotations

import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from app.tools import render_tool_schema
from scripts import pc_ctl


class TestPcControlWhitelistAndConfirmation(unittest.TestCase):
    def test_tier2_prepare_confirm_single_use_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / ".pc_ctl_pending.json"
            prep = pc_ctl.prepare_high_risk("shutdown", delay=45, pending_path=pfile)
            self.assertTrue(prep["ok"])
            self.assertTrue(prep["pending"])
            code = prep["code"]
            self.assertEqual(len(code), 4)

            # Wrong code rejected & pending record preserved
            with self.assertRaises(ValueError):
                pc_ctl.confirm_high_risk("0000", pending_path=pfile, dry_run=True)
            self.assertTrue(pfile.is_file())

            # Valid code executes (mocked subprocess) & consumes pending token
            fake_proc = subprocess.CompletedProcess(["shutdown"], 0, stdout="ok", stderr="")
            with mock.patch("scripts.pc_ctl._run_hidden", return_value=fake_proc) as m_run:
                res = pc_ctl.confirm_high_risk(code.lower(), pending_path=pfile, dry_run=False)
            self.assertTrue(res["ok"])
            self.assertEqual(res["executed"], "shutdown")
            self.assertFalse(pfile.exists())
            m_run.assert_called_once()
            self.assertIn("45", m_run.call_args.args[0])

            # Single-use: second confirm fails
            with self.assertRaises(FileNotFoundError):
                pc_ctl.confirm_high_risk(code, pending_path=pfile, dry_run=True)

            # Expired token rejected
            prep2 = pc_ctl.prepare_high_risk("sleep", pending_path=pfile)
            with mock.patch("scripts.pc_ctl.time.time", return_value=time.time() + 400):
                with self.assertRaises(TimeoutError):
                    pc_ctl.confirm_high_risk(prep2["code"], pending_path=pfile, dry_run=True)
            self.assertFalse(pfile.exists())

    def test_kill_proc_blocks_protected_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pfile = Path(tmp) / ".pc_ctl_pending.json"
            for bad in ("explorer.exe", "lsass.exe", "pythonw.exe", "ssh.exe", "Antigravity.exe"):
                with self.assertRaises(PermissionError):
                    pc_ctl.prepare_high_risk("kill-proc", target=bad, pending_path=pfile)

            prep = pc_ctl.prepare_high_risk("kill-proc", target="notepad", pending_path=pfile)
            self.assertEqual(prep["target"], "notepad.exe")

    def test_app_whitelist_and_url_validation(self) -> None:
        for bad_alias in ("cmd.exe", "powershell", "rm -rf", "regedit"):
            with self.assertRaises(ValueError):
                pc_ctl.app_open(bad_alias)
            with self.assertRaises(ValueError):
                pc_ctl.app_close(bad_alias)

        for bad_url in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "cmd:calc"):
            with self.assertRaises(ValueError):
                pc_ctl.open_url(bad_url)

        with mock.patch("scripts.pc_ctl.os.startfile") as m_open:
            res = pc_ctl.open_url("https://example.com/docs")
            self.assertTrue(res["ok"])
            m_open.assert_called_once_with("https://example.com/docs")

    def test_clipboard_get_redacts_secrets(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            ["powershell"],
            0,
            stdout="api_key=sk-1234567890abcdef1234\nBearer secret_bearer_token_999\nnormal=hello",
            stderr="",
        )
        with mock.patch("scripts.pc_ctl._run_hidden", return_value=fake_proc):
            res = pc_ctl.clipboard_get()
        self.assertTrue(res["ok"])
        self.assertNotIn("sk-1234567890abcdef1234", res["text"])
        self.assertNotIn("secret_bearer_token_999", res["text"])
        self.assertIn("[REDACTED]", res["text"])
        self.assertIn("normal=hello", res["text"])

    def test_screen_send_wechat_and_tool_schema(self) -> None:
        from PIL import Image

        fake_img = Image.new("RGB", (120, 80), color=(0, 10, 20))
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            with (
                mock.patch("scripts.pc_ctl.ATTACH_DIR", adir),
                mock.patch("PIL.ImageGrab.grab", return_value=fake_img),
                mock.patch("scripts.pc_ctl.send_wechat", return_value=(True, "ok")) as m_wx,
            ):
                res = pc_ctl.take_screenshot(send_to_wechat=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["wechat_sent"])
            self.assertTrue(Path(res["path"]).is_file())
            m_wx.assert_called_once()

        self.assertIn("pc_control", render_tool_schema())


if __name__ == "__main__":
    unittest.main()
