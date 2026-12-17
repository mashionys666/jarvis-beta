"""Regression coverage for the v0.8.4 radar, API tools and media pipeline."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import subprocess
import tempfile
import unittest
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import api_evolve_editor, api_tool_loop, local_workspace, tools
from app import orchestrator_execution as execution
from core import radar_filter, tenant_media, upstream_radar
from core.identity import canonical_json, ensure_agent_identity, sign_peer_http_request
from core.tool_tree import prune_api_tools_for_turn
from scripts import cloud_peer_hub, cloud_peer_wecom, cockpit_cli_bootstrap, media_craft, notify_wechat


class LocalFixture(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.base / "data"
        self.data.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "JARVIS_TEST_MODE": "1", "JARVIS_DATA_DIR": str(self.data), "JARVIS_ENV_FILE": "",
        }))


class RadarTests(LocalFixture):
    def test_anchored_middle_dot_and_headless_visual_override(self):
        note = (
            "1.2.3\n · Changed Remote Control browser view · one bullet\n"
            " · Improved stream-json color scheme diagnostics\n"
            " · Changed PreToolUse keyboard shortcuts\n"
            " · Improved codex exec --cloud with /theme settings\n"
            " · Changed tui.max_conversation_width\n"
        )
        lines = [line for _, line, _ in upstream_radar._bullets(note, "0.0.0")]
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[0].endswith("· one bullet"))
        self.assertTrue(radar_filter.is_maintenance_noise(lines[0]))
        self.assertTrue(radar_filter.is_maintenance_noise(lines[-1]))
        for line in lines[1:-1]:
            self.assertFalse(radar_filter.is_pure_ui_noise(line))
            self.assertTrue(radar_filter.passes_signal_gate(line, ["fixture"]))
        self.assertTrue(radar_filter.passes_signal_gate("Changed /theme on --conversation", ["fixture"]))

    def test_release_cache_304_is_rechecked_by_time_and_force(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        release = {"tag_name": "rust-v1.3.0", "body": "- Changed codex exec --cloud routing"}
        requests = mock.Mock(side_effect=[([release], {"ETag": '"cached"'}), (None, {}), (None, {})])

        def cli(tool, arg):
            return {"--version": "1.2.3", "--help": "exec --cloud",
                    "changelog": "1.2.3\n· Changed agy acp"}.get(arg)

        def scan(**kwargs):
            return upstream_radar.scan_upstream_radar(data_dir=self.data, **kwargs)

        with (
            mock.patch.object(upstream_radar, "_now", return_value=now) as clock,
            mock.patch.object(upstream_radar, "_run_cli", side_effect=cli) as local_cli,
            mock.patch.object(upstream_radar, "_request_github", requests),
            mock.patch.object(upstream_radar, "_scan_dark_horses", return_value=("not_due", [])),
            mock.patch.object(upstream_radar, "_upstream_cards", wraps=upstream_radar._upstream_cards) as cards,
        ):
            first = scan()
            state_path = self.data / "logs" / "radar_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            cached = state["cached_codex_notes"]
            self.assertEqual(cached[0][:2], ["1.3.0", "Changed codex exec --cloud routing"])
            self.assertTrue(any("上游已发布 1.3.0，本机 CLI 当前 1.2.3" in item["summary_zh"]
                                for item in first["items"]))
            clock.return_value += timedelta(hours=23)
            local_cli.reset_mock()
            self.assertEqual(scan()["source_a"], "not_due")
            self.assertNotIn(mock.call("agy", "changelog"), local_cli.call_args_list)
            self.assertEqual(requests.call_count, 1)
            clock.return_value += timedelta(hours=1)
            self.assertEqual(scan()["source_a"], "success")
            self.assertEqual(requests.call_args.kwargs["etag"], '"cached"')
            self.assertEqual(cards.call_args.args[1], [tuple(cached[0])])
            self.assertNotIn(mock.call("agy", "changelog"), local_cli.call_args_list)
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["source_a_last_success_utc"],
                             state["source_a_last_success_utc"])
            clock.return_value += timedelta(hours=1)
            self.assertEqual(scan(force=True)["added"], 0)
            local_cli.assert_any_call("agy", "changelog")
            local_cli.assert_any_call("agy", "--help")
            self.assertEqual(requests.call_count, 3)
            self.assertEqual(cards.call_args.args[1], [tuple(cached[0])])
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["codex_releases_last_checked_utc"],
                             upstream_radar._stamp(clock.return_value))


class InstallerTests(LocalFixture):
    def test_https_powershell_file_install_and_download_failure_fallback(self):
        bootstrap = cockpit_cli_bootstrap
        script = b"# fixture installer\n"
        env = {"PATH": "fixture", "HTTPS_PROXY": "http://127.0.0.1:7890"}

        def install(command, child_env, timeout):
            self.assertEqual(command[:-1], [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
            ])
            self.assertEqual(Path(command[-1]).read_text(encoding="utf-8"), script.decode("utf-8"))
            self.assertEqual(child_env, env)
            self.assertEqual(timeout, 180)
            return 0

        with (
            mock.patch.object(bootstrap, "os", SimpleNamespace(name="nt", environ=os.environ)),
            mock.patch.object(bootstrap, "resolve_working_proxy_env", return_value=env),
            mock.patch.object(bootstrap, "refresh_windows_path_env"),
            mock.patch.object(bootstrap.shutil, "which", return_value="powershell.exe") as which,
            mock.patch.object(bootstrap.urllib.request, "build_opener") as build,
            mock.patch.object(bootstrap, "_run_installer", side_effect=install) as run,
            mock.patch.object(bootstrap, "_open_download_page", return_value=True) as browser,
            mock.patch.object(bootstrap.time, "sleep"),
        ):
            opener = build.return_value
            opener.open.return_value.__enter__.return_value.read.return_value = script
            progress = mock.Mock()
            self.assertEqual(bootstrap.install_agy(env, mock.Mock(side_effect=[None, "agy.exe"]), progress), "agy.exe")
            opener.open.assert_called_once_with(bootstrap._AGY_INSTALL_PS1_URL, timeout=30)
            which.assert_called_once_with("powershell", path="fixture")
            run.assert_called_once()
            browser.assert_not_called()
            redirect = build.call_args.args[1]
            request = bootstrap.urllib.request.Request(bootstrap._AGY_INSTALL_PS1_URL)
            for url in ("http://antigravity.google/install.ps1", "https://antigravity.google.evil.test/install.ps1"):
                with self.assertRaises(ValueError):
                    redirect.redirect_request(request, None, 302, "redirect", {}, url)
            opener.open.side_effect = OSError("offline")
            self.assertEqual(bootstrap.install_agy(env, mock.Mock(side_effect=[None, None, "agy.exe"]), progress),
                             "agy.exe")
            browser.assert_called_once_with("https://antigravity.google/download")
            self.assertIn("Antigravity CLI", progress.call_args.args[0])
            self.assertIn("官方下载页", progress.call_args.args[0])
            self.assertEqual(run.call_count, 1)


class WorkspaceTests(LocalFixture):
    def call(self, action, **kwargs):
        return local_workspace.run_local_workspace(action, data_dir=self.data, **kwargs)

    def test_text_and_document_exports(self):
        from docx import Document
        from openpyxl import load_workbook

        self.call("write", path=r"workspace\drafts\notes.txt", content="起始\n待办一\n待办二\n")
        result = self.call("read", path="drafts/notes.txt", start_line=2, max_lines=1)
        self.assertFalse(result["external"])
        self.assertEqual(result["text"], "待办一\n")
        self.call("edit", path="drafts/notes.txt", target="待办一", replacement="My plan")
        self.assertEqual(self.call("grep", query="my PLAN")["matches"][0]["line"], 2)
        self.assertEqual(self.call("list", path="drafts")["entries"][0]["name"], "notes.txt")
        with self.assertRaisesRegex(ValueError, "未找到"):
            self.call("edit", path="drafts/notes.txt", target="missing", replacement="")
        for suffix in ("txt", "docx", "pdf", "xlsx"):
            with self.subTest(suffix=suffix):
                path = Path(self.call("export_doc", path=f"reports/plan.{suffix}",
                                      title="Plan", content="First\tSecond")["path"])
                self.assertGreater(path.stat().st_size, 5)
                if suffix == "txt":
                    self.assertIn("Plan", path.read_text(encoding="utf-8"))
                elif suffix == "docx":
                    self.assertEqual(Document(path).paragraphs[0].text, "Plan")
                elif suffix == "pdf":
                    self.assertTrue(path.read_bytes().startswith(b"%PDF-"))
                else:
                    book = load_workbook(path, read_only=True)
                    try:
                        self.assertEqual(list(book.active.values)[1], ("First", "Second"))
                    finally:
                        book.close()

    def test_workspaces_reject_traversal_protected_paths_unc_devices_ads_and_hardlinks(self):
        for path in ("../outside.txt", ".env", "sub/.git/index", "signing.pem", "CON.txt", "draft.txt:ads",
                     r"\\host\share\file.txt", "core/lineage.py", "memory/rules.md"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.call("write", path=path, content="blocked")
        outside = self.base / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        root = self.data / "workspace"
        root.mkdir(exist_ok=True)
        link = root / "hardlink.txt"
        os.link(outside, link)
        with self.assertRaises(ValueError):
            self.call("read", path=link.name)

    def test_workspace_rejects_symlinks(self):
        outside = self.base / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        root = self.data / "workspace"
        root.mkdir()
        link = root / "symlink.txt"
        try:
            link.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.call("read", path=link.name)

    def test_trusted_workspace_then_wechat_and_external_read_taint(self):
        workspace_tool = "local_workspace"

        def tool_call(name, **args):
            return tools.execute_structured_tool(name, args, data_dir=self.data)

        def request(name, ident, **args):
            return {"choices": [{"message": {"role": "assistant", "tool_calls": [{
                "id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args)},
            }]}}]}

        def run_loop(*responses):
            return asyncio.run(api_tool_loop.run_api_tool_loop(
                mock.Mock(side_effect=[*responses, {"choices": [{"message": {"content": "完成"}}]}]),
                {"messages": [{"role": "user", "content": "写个txt发我微信"}]},
                endpoint="fixture", data_dir=self.data, user_text="写个txt发我微信",
            ))

        with (
            mock.patch.object(tools, "_api_tool_names", return_value={workspace_tool, "notify_wechat"}),
            mock.patch.object(tools, "find_python_cli", return_value="py"),
            mock.patch.object(tools.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "OK", "")) as send,
        ):
            listing = tool_call(workspace_tool, action="list")
            self.assertTrue(listing["ok"])
            self.assertFalse(listing["tainted"])
            self.assertEqual(run_loop(
                request(workspace_tool, "w", action="write", path="notes.txt", content="初稿"),
                request(workspace_tool, "r", action="read", path="notes.txt"),
                request(workspace_tool, "e", action="edit", path="notes.txt", target="初稿", replacement="定稿"),
                request("notify_wechat", "s", action="send", title="文档", body="", file="workspace/notes.txt"),
            ), "完成")
            self.assertEqual(self.call("read", path="notes.txt")["text"], "定稿")
            send.assert_called_once()
            self.assertIn("--single-recipient", send.call_args.args[0])

            external = self.base / "external"
            external.mkdir()
            (external / "notes.txt").write_text("untrusted", encoding="utf-8")
            with mock.patch.object(local_workspace, "get_setting", return_value=str(external)):
                path = str(external / "notes.txt")
                self.assertTrue(tool_call(workspace_tool, action="read", path=path)["tainted"])
                self.assertTrue(tool_call(workspace_tool, action="grep", path=str(external), query="untrusted")["tainted"])
                run_loop(
                    request(workspace_tool, "r", action="read", path=path),
                    request(workspace_tool, "e", action="edit", path="notes.txt", target="定稿", replacement="injected"),
                    request("notify_wechat", "s", action="send", title="文档", body="", file="workspace/notes.txt"),
                )
            self.assertEqual(self.call("read", path="notes.txt")["text"], "定稿")
            send.assert_called_once()


class EvolutionEditorTests(LocalFixture):
    def test_orchestrator_api_fallback_and_missing_credentials(self):
        owner = SimpleNamespace(_emit_status=mock.Mock())
        route = SimpleNamespace(provider="codex", model=None, fallbacks=())
        with (
            mock.patch.object(execution, "inspect_codex_auth_status", return_value={"logged_in": False}),
            mock.patch.object(execution, "inspect_agy_status", return_value={"logged_in": False}),
            mock.patch("app.backends.decide_route", return_value=route),
            mock.patch.object(api_evolve_editor.brain_config, "get_brain_config", return_value={"custom_providers": []}),
            mock.patch.object(api_evolve_editor, "get_setting", return_value=""),
            mock.patch.object(execution, "edit_worktree_via_api", new_callable=mock.AsyncMock) as edit,
        ):
            self.assertFalse(api_evolve_editor.has_configured_api_coding_brain())
            with self.assertRaises(execution.EvolutionCodingBackendMissingError):
                asyncio.run(execution._OrchestratorExecution._edit_evolution_worktree(owner, "Goal", self.data))
            edit.assert_not_awaited()
            with mock.patch.object(api_evolve_editor, "_coding_spec", return_value={"api_key": "fixture"}):
                asyncio.run(execution._OrchestratorExecution._edit_evolution_worktree(owner, "Goal", self.data))
            owner._emit_status.assert_called_once_with("自迭代 · API 隔离草稿", channel="desktop")
            edit.assert_awaited_once_with("Goal", self.data)

    def test_native_protocol_transcripts_and_worktree_confinement(self):
        editor = api_evolve_editor
        for protocol, key in (("openai", "messages"), ("anthropic", "messages"),
                              ("gemini", "contents"), ("responses", "input")):
            path = f"{protocol}.txt"
            args = {"path": path, "content": "draft"}
            call = {
                "openai": {"choices": [{"message": {"tool_calls": [
                    {"id": "c", "function": {"name": "wt_write", "arguments": json.dumps(args)}},
                ]}}]},
                "anthropic": {"content": [{"type": "tool_use", "id": "c", "name": "wt_write", "input": args}]},
                "gemini": {"candidates": [{"content": {"role": "model", "parts": [
                    {"functionCall": {"id": "c", "name": "wt_write", "args": args}},
                ]}}]},
                "responses": {"output": [{"type": "function_call", "call_id": "c", "name": "wt_write",
                                          "arguments": json.dumps(args)}]},
            }[protocol]
            snapshots = []

            def send(_openers, _url, _headers, payload, *, is_responses):
                self.assertEqual(is_responses, protocol == "responses")
                snapshots.append(json.loads(json.dumps(payload)))
                return call if len(snapshots) == 1 else {}

            with (
                self.subTest(protocol=protocol),
                mock.patch.object(editor, "_coding_spec", return_value={
                    "protocol": protocol, "api_key": "fixture", "base_url": "https://fixture.invalid/v1", "model": "test",
                }),
                mock.patch.object(editor, "build_smart_openers"),
                mock.patch.object(editor, "_send", side_effect=send),
            ):
                asyncio.run(editor.edit_worktree_via_api("Write a draft", self.data))
                self.assertEqual((self.data / path).read_text(encoding="utf-8"), "draft")
                self.assertIn("wt_write", json.dumps(snapshots[0]["tools"]))
                self.assertIn(path, json.dumps(snapshots[1][key][-1]))
        for path in (".git", ".env", "core/self_evolve.py", "../outside.txt", str(self.base / "absolute.txt")):
            self.assertFalse(editor._tool(self.data, "wt_write", {"path": path, "content": "blocked"})["ok"])


class MediaTests(LocalFixture):
    def test_gif_and_wav_with_sapi_env_only_and_tone_fallback(self):
        from PIL import Image

        gif = Path(media_craft.craft_media("gif", data_dir=self.data, title="Status", frames=4)["path"])
        self.assertEqual(gif.read_bytes()[:6], b"GIF89a")
        with Image.open(gif) as image:
            self.assertEqual((image.n_frames, image.size, image.info["duration"]), (4, (640, 360), 90))
        text = "hello ' $(looks like a command)"
        demo = self.data / "demo.wav"
        with mock.patch.object(media_craft.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertTrue(media_craft._synthesize_windows_sapi(text, demo, -2))
        self.assertNotIn(text, run.call_args.args[0][-1])
        self.assertNotIn(str(demo), run.call_args.args[0][-1])
        self.assertEqual(run.call_args.kwargs["env"]["JARVIS_TTS_TEXT"], text)
        self.assertEqual(run.call_args.kwargs["env"]["JARVIS_TTS_OUT"], str(demo))
        self.assertEqual(run.call_args.kwargs["env"]["JARVIS_TTS_RATE"], "-2")
        speech = media_craft.craft_media("speech", data_dir=self.data, text=text)
        self.assertEqual(speech["fallback"], "tone")
        for artifact in (speech, media_craft.craft_media("tone", data_dir=self.data, pattern="focus", duration_ms=300)):
            path = Path(artifact["path"])
            self.assertEqual(path.read_bytes()[:4], b"RIFF")
            self.assertEqual(path.read_bytes()[8:12], b"WAVE")
            with wave.open(str(path), "rb") as sound:
                self.assertEqual((sound.getframerate(), sound.getnchannels(), sound.getsampwidth()), (24000, 1, 2))

    def test_wecom_attachment_only_padding_and_native_fallback(self):
        missing = self.base / "missing.gif"
        for send in (notify_wechat.send_wechat, notify_wechat.send_wecom_app):
            self.assertEqual(send("", "", file_path=missing), (False, f"FILE_NOT_FOUND: {missing}"))
            self.assertEqual(send("", "", image_path=missing), (False, f"FILE_NOT_FOUND: {missing}"))
        uploads = []

        def upload(_base, _token, kind, path):
            uploads.append((kind, path.read_bytes()))
            if kind == "voice":
                raise RuntimeError("native voice rejected")
            return "id"

        def http(url, payload=None, **_):
            if "gettoken" in url:
                return {"errcode": 0, "access_token": "fixture"}
            return {"errcode": {"text": 44004, "video": 40001}.get(payload["msgtype"], 0)}

        env = {"WECOM_PROXY_URL": notify_wechat.WECOM_ORIGIN,
               "WECOM_CORP_ID": "corp", "WECOM_AGENT_ID": "2", "WECOM_SECRET": "fixture", "WECOM_TO_USER": "owner"}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(notify_wechat, "_http_json", side_effect=http) as send,
            mock.patch.object(notify_wechat, "_wecom_upload_media", side_effect=upload),
        ):
            for suffix, content, kinds in (
                ("txt", b"abc", ["file"]), ("gif", b"GIF89a", ["file"]), ("wav", b"RIFFfixture", ["file"]),
                ("mp4", b"fixture", ["video", "file"]), ("amr", b"#!AMR\n", ["voice", "file"]),
            ):
                with self.subTest(suffix=suffix):
                    path = self.base / f"test.{suffix}"
                    path.write_bytes(content)
                    uploads.clear()
                    self.assertTrue(notify_wechat.send_wecom_app("", "", file_path=path)[0])
                    self.assertEqual([kind for kind, _ in uploads], kinds)
                    self.assertEqual(uploads[-1][1], content.ljust(5, b"\n"))
                    self.assertEqual(path.read_bytes(), content)
            self.assertFalse(any(call.kwargs.get("payload", {}).get("msgtype") == "text" for call in send.call_args_list))
            send.side_effect = [{"errcode": 0, "access_token": "fixture"}, {"errcode": 40001}]
            ok, detail = notify_wechat.send_wecom_app("", "", file_path=path)
            self.assertFalse(ok)
            self.assertIn("40001", detail)

    def test_signed_tenant_relay_delivers_text_gif_and_wav_files(self):
        identity = ensure_agent_identity(self.data)
        cloud = self.base / "cloud"
        cloud_peer_hub.upsert_tenant({
            "slot": "desk", "instance_id": identity["instance_id"], "pubkey_hex": identity["pubkey_hex"],
            "agent_name": "Fixture", "owner_userid": "owner", "wecom_corp_id": "corp",
            "wecom_agent_id": "2", "wecom_secret": "fixture", "wecom_token": "fixture",
            "wecom_aes_key": base64.b64encode(bytes(range(32))).decode("ascii").rstrip("="),
        }, data_dir=cloud)
        adapter = cloud_peer_wecom.TenantWeCom()
        hub = cloud_peer_hub.PeerHub(cloud, env={}, wecom=adapter, poll_timeout=0)
        self.addCleanup(hub.close)
        uploads = []

        def upload(_base, _token, kind, path):
            uploads.append((kind, path.suffix, path.read_bytes()))
            return "fixture"

        def post(route, payload, *, timeout):
            self.assertEqual((route, timeout), ("/api/tenant/push", 45))
            from app.relay_test_support import relay_wire
            raw, decode = relay_wire(hub, route, payload, self.data)
            headers = sign_peer_http_request("POST", route, raw, data_dir=self.data)
            handler = SimpleNamespace(path=route, rfile=io.BytesIO(raw),
                                      headers={"Content-Length": str(len(raw)), **headers}, _send_json=mock.Mock())
            self.assertTrue(hub.dispatch(handler, "POST", route))
            code, result = decode(*handler._send_json.call_args.args)
            self.assertEqual(code, 200, result)
            return result

        txt = self.base / "notes.txt"
        txt.write_text("hey", encoding="utf-8")
        gif = Path(media_craft.craft_media("gif", data_dir=self.data, title="Run")["path"])
        wav = Path(media_craft.craft_media("tone", data_dir=self.data)["path"])
        with (
            mock.patch.object(notify_wechat, "get_relay_settings", return_value=("https://fixture.invalid", True)),
            mock.patch("app.peer_bridge.PeerRelayClient", return_value=SimpleNamespace(post=post)),
            mock.patch.object(adapter, "_token", return_value="fixture"),
            mock.patch.object(adapter, "_send_message", return_value=True) as send,
            mock.patch.object(cloud_peer_wecom, "_wecom_upload_media", side_effect=upload),
        ):
            self.assertTrue(notify_wechat._send_tenant_push("", "", file_path=txt)[0])
            self.assertTrue(notify_wechat._send_tenant_push("", "", image_path=gif, chunks=[])[0])
            self.assertTrue(notify_wechat._send_tenant_push("", "", file_path=wav)[0])
            self.assertEqual([call.args[1] for call in send.call_args_list], ["file"] * 3)
        self.assertEqual(uploads, [("file", ".txt", b"hey\n\n"), ("file", ".gif", gif.read_bytes()),
                                   ("file", ".wav", wav.read_bytes())])
        self.assertEqual(tenant_media.decode_file({"name": r"..\my notes.txt", "data_b64": "YWJj"}),
                         ("my_notes.txt", b"abc"))

    def test_tool_tree_preserves_workspace_media_and_push(self):
        wanted = {"local_workspace", "media_craft", "notify_wechat"}
        names = wanted | {"todo_manage", "peer_send"}
        for text in ("做个动画甩给我", "写个待办txt发我微信", "写个txt发我微信"):
            self.assertLessEqual(wanted, prune_api_tools_for_turn(text, names))


if __name__ == "__main__":
    unittest.main()
