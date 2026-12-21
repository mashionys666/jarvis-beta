"""Offline Batch 2 acceptance checks with disposable installs and signing keys."""
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from core import bootstrap, release_integrity as release, updater


class BatchTwoTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        key = Ed25519PrivateKey.generate()
        self.secret = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                        serialization.NoEncryption())
        self.public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()

    def test_release_version_is_explicit(self):
        self.assertEqual(release.normalize_release_version("v0.5.2-beta"), "0.5.2-beta")
        for bad in (None, "", "beta", "0.5"):
            with self.assertRaises(ValueError):
                release.normalize_release_version(bad)

    def tree(self, name, content):
        root = self.temp / name
        (root / "app").mkdir(parents=True)
        (root / "app/main.py").write_bytes(content)
        release.sign_release_manifest(root, version="0.0.1-test", private_key_bytes=self.secret)
        return root

    def test_data_lookup_only_seeds_files_without_git_or_overwriting(self):
        from core import paths
        import os

        root = self.temp / "install"
        data = root / "instance"
        template = root / "templates" / "en"
        template.mkdir(parents=True)
        (template / "profile.md").write_text("seed", encoding="utf-8")
        with patch.object(paths, "ROOT_DIR", root), patch.dict(
            os.environ, JARVIS_DATA_DIR="", JARVIS_LANG="en", JARVIS_INSTALLED="0"
        ), patch("core.self_evolve.ensure_local_git_baseline") as prepare:
            self.assertEqual(paths.get_data_dir(auto_bootstrap=False), data)
            self.assertFalse(data.exists())
            self.assertEqual(paths.get_data_dir(), data)
            profile = data / "memory" / "profile.md"
            self.assertEqual(profile.read_text(encoding="utf-8"), "seed")
            profile.write_text("custom", encoding="utf-8")
            (data / ".initialized").unlink()
            self.assertEqual(paths.get_data_dir(), data)
            self.assertEqual(profile.read_text(encoding="utf-8"), "custom")
            prepare.assert_not_called()
            with patch.object(bootstrap, "ROOT_DIR", root):
                bootstrap.ensure_instance_initialized(data, "en")
                prepare.assert_called_once_with(root)
            self.assertEqual(profile.read_text(encoding="utf-8"), "custom")

    def test_onboarding(self):
        data = self.temp / "instance"
        bootstrap.ensure_instance_initialized(data, "en")
        answers = dict(address="Boss", role="Research", priority_todo="Review draft", style="Brief")
        for _ in range(2):
            bootstrap.save_icebreaker_answers(answers, data_dir=data)
        self.assertIn("Preferred Address: Boss", (data / "memory/profile.md").read_text(encoding="utf-8"))
        self.assertEqual((data / "dashboard/TODAY.md").read_text(encoding="utf-8").count("- [ ] Review draft"), 1)
        self.assertTrue((data / ".onboarded").is_file())
        other = self.temp / "skip"
        bootstrap.skip_onboarding(data_dir=other)
        self.assertEqual([p.name for p in other.iterdir()], [".onboarded"])

    def test_canonical_signature(self):
        root = self.tree("one", b"pass\n")
        path = root / "app/main.py"
        path.write_bytes(b"pass\r\n")
        verify = lambda: release.verify_release_manifest(root, pubkey_hex=self.public)
        self.assertEqual(verify()["status"], "official_intact")
        path.write_bytes(b"changed")
        self.assertEqual(verify()["modified_files"], ["app/main.py"])
        (root / release.SIG_FILENAME).write_bytes(b"broken")
        self.assertEqual(verify()["status"], "invalid_signature")

    def test_update_preserves_instance_and_local_changes(self):
        old = self.tree("installed", b"old")
        new = self.tree("release", b"new")
        (old / "app/main.py").write_bytes(b"local edit")
        protected = ["instance/memory/profile.md", ".env", "app/.brain_config.json", "AGENTS.local.md",
                     "dashboard/TODAY.md"]
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for p in new.rglob("*"):
                if p.is_file():
                    archive.write(p, "release/" + p.relative_to(new).as_posix())
            for rel in protected:
                (old / rel).parent.mkdir(parents=True, exist_ok=True)
                (old / rel).write_bytes(b"original\r\n")
                archive.writestr("release/" + rel, b"replacement")
        with patch.object(updater, "verify_release_manifest",
                          side_effect=lambda path: release.verify_release_manifest(path, pubkey_hex=self.public)):
            result = updater.apply_update(old, archive_bytes=stream.getvalue(), restart_hud=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual((old / "app/main.py").read_bytes(), b"new")
        self.assertEqual((Path(result["backup"]) / "app/main.py").read_bytes(), b"local edit")
        for rel in protected:
            self.assertEqual((old / rel).read_bytes(), b"original\r\n")
        (old / ".public-export-excludes").write_text("# note\nprivate.py", encoding="utf-8")
        self.assertTrue(updater.check_for_updates(old)["is_author_private_repo"])
        self.assertFalse(updater.apply_update(old)["ok"])

    def test_unsafe_archives_refused(self):
        root = self.tree("installed", b"old")
        for name in ["../outside", "app/.env.", "app/main.py:stream"]:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr(name, "unsafe")
            self.assertFalse(updater.apply_update(root, archive_bytes=stream.getvalue(), restart_hud=False)["ok"])
        self.assertEqual((root / "app/main.py").read_bytes(), b"old")

    def test_first_run_http_permissions(self):
        from http.cookiejar import CookieJar
        import json
        from threading import Thread
        from urllib.error import HTTPError
        from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request
        from scripts import cockpit_server as cockpit

        data = self.temp / "instance"
        data.mkdir()
        auth = cockpit.CockpitAuthManager(auth_file=data / "auth.json")
        with patch.object(cockpit, "maybe_trigger_background_radar_check"):
            server = cockpit.CockpitHttpServer(("127.0.0.1", 0), auth_manager=auth,
                data_dir=data, env_path=data / ".env", config_path=data / "brain.json", enable_auto_shutdown=False)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

        def post(path, body=None):
            req = Request(f"http://127.0.0.1:{server.server_port}/api/{path}",
                          data=json.dumps(body or {}).encode("utf-8"),
                          headers={"X-Cockpit-Req": "1", "Content-Type": "application/json"})
            try:
                with client.open(req, timeout=5) as response:
                    return response.status, json.load(response)
            except HTTPError as error:
                return error.code, json.load(error)

        with patch.object(cockpit, "_refresh_static_cockpit_html_safe"), \
             patch.object(cockpit, "get_connected_provider_ids", return_value={"demo"}), \
             patch.object(cockpit, "apply_update", return_value={"ok": True}) as apply:
            self.assertEqual(post("update/apply")[0], 200)
            self.assertTrue(post("onboarding/complete", {"address": "Boss"})[1]["onboarding"]["brain_lit"])
            self.assertEqual(post("onboarding/skip")[0], 401)
            self.assertEqual(post("auth/setup", {"password": "demo-pass-123"})[0], 200)
            self.assertEqual(post("onboarding/skip")[0], 200)
            client = build_opener(ProxyHandler({}))
            self.assertEqual(post("update/apply")[0], 401)
            apply.assert_called_once()
