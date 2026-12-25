"""Phase B/C acceptance tests: 12-node skill tree, tool pruning, daemon gating and bilingual end-to-end.

Run: py -3 -m unittest app.test_skill_tree_and_bilingual -v   (from the repo root)

Safety notes:
- Every test is isolated (temp dirs + patched os.environ) and fully offline; no network, no agy/codex inference.
- Sensitive-looking tokens (mailbox, API keys) are only ever built by string concatenation.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app.backends as backends  # noqa: E402
import app.brain_config as brain_config  # noqa: E402
import app.eq as eq  # noqa: E402
import app.jarvis_hud as jarvis_hud  # noqa: E402
import app.memory_tree as memory_tree  # noqa: E402
import app.router as router  # noqa: E402
import app.tools as tools  # noqa: E402
from app.config import HudSettings  # noqa: E402
from core import daemons, skill_nodes, skill_registry  # noqa: E402
from scripts import privacy_scan  # noqa: E402

_ENV_KEEP = ("SystemRoot", "PATH", "PATHEXT", "COMSPEC", "USERPROFILE", "HOME", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA")
_EXPECTED_IDS = [
    "core.brain",
    "notify.push",
    "mail.sentinel",
    "feishu.hub",
    "net.proxy",
    "brain.orchestra",
    "memory.sync",
    "jarvis.worker",
    "cloud.relay",
    "wechat.duplex",
    "cloud.standby",
    "mobile.gateway",
]
_EXPECTED_TIERS = {
    "core.brain": 0,
    "notify.push": 1, "mail.sentinel": 1, "feishu.hub": 1, "net.proxy": 1,
    "brain.orchestra": 1, "memory.sync": 1, "jarvis.worker": 1,
    "cloud.relay": 2, "wechat.duplex": 2, "cloud.standby": 2, "mobile.gateway": 2,
}
_EXPECTED_DEPS = {
    "brain.orchestra": ["core.brain"],
    "wechat.duplex": ["cloud.relay"],
    "cloud.standby": ["cloud.relay"],
}
_PERIPHERAL = ("notify_wechat", "feishu_doc", "feishu_send_or_drive", "worker_ctl", "memory_sync")
_BASE_TOOLS = ("todo_manage", "timer_remind", "memory_recall", "memory_drawer", "session_ctl", "pc_control", "skill_forge", "capability_scout", "theme_customize", "persona_customize", "local_workspace", "media_craft", "special_dates", "butler_name")


def _reachable_pages(lang, schema):
    from app.work_manual import cli_pages
    groups = [row.split(":", 1)[0][2:] for row in schema.splitlines() if row.startswith("- group.")]
    return "\n".join([schema, *(cli_pages([group], lang) for group in groups)])

# Secrets / identities are assembled so that no literal sensitive token lives in this source file.
_SECRET_A = "sk-test-" + "A1b2C3d4E5f6G7h8"
_SECRET_B = "sk-test-" + "Z9y8X7w6V5u4T3s2"
_MAIL_USER = "boss" + "@" + "163" + ".com"
_MAIL_PASS = "authcode" + "Q1w2E3r4"
_FEISHU_SECRET = "fs" + "Secret" + "9988776655"
_WECOM_SECRET = "wc" + "Secret" + "1122334455"
_AES_KEY = "a" * 43
_MOBILE_TOKEN = "mobiletoken" + "0123456789"
_WORKER_TOKEN = "workertoken" + "0123"


class IsolatedCase(unittest.TestCase):
    """Per-test temp data dir + a clean environment (clean-clone semantics, CLI detection disabled)."""

    lang = "zh-CN"

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="jarvis_skill_test_", ignore_cleanup_errors=True)
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name).resolve()
        self.env_file = self.tmp / ".env"
        self.state_file = self.tmp / ".skills_state.json"
        base = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
        base.update(
            {
                "JARVIS_DATA_DIR": str(self.tmp),
                "JARVIS_ENV_FILE": str(self.env_file),
                "JARVIS_SKILLS_STATE_FILE": str(self.state_file),
                "JARVIS_LANG": self.lang,
                "JARVIS_DISABLE_CLI_DETECT": "1",
                "JARVIS_ASSUME_CLEAN_CLONE": "1",
                "JARVIS_TEST_MODE": "1",
            }
        )
        p = mock.patch.dict(os.environ, base, clear=True)
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(skill_nodes, "detect_cli_brains", return_value={"agy": False, "codex": False})
        p2.start()
        self.addCleanup(p2.stop)

    def write_env(self, text: str) -> None:
        self.env_file.write_text(text, encoding="utf-8", newline="\n")

    def boss_env(self) -> None:
        worker_dir = self.tmp / "worker_home"
        worker_dir.mkdir(exist_ok=True)
        (worker_dir / "daemon.py").write_text("# stub\n", encoding="utf-8")
        key_file = self.tmp / "relay_key"
        key_file.write_text("stub", encoding="utf-8")
        proxy_client = self.tmp / "proxy-client.exe"
        proxy_client.write_text("stub", encoding="utf-8")
        self.write_env(
            "# Boss env (test fixture)\n"
            f"DOMESTIC_API_KEY={_SECRET_A}\n"
            f"OPENAI_API_KEY={_SECRET_B}\n"
            f"MAIL_USER={_MAIL_USER}\n"
            f"MAIL_AUTH_CODE={_MAIL_PASS}\n"
            "WECOM_CORP_ID=ww123456\n"
            "WECOM_AGENT_ID=1000002\n"
            "WECOM_TO_USER=owner\n"
            f"WECOM_SECRET={_WECOM_SECRET}\n"
            "WECOM_CALLBACK_TOKEN=cbtoken123\n"
            f"WECOM_ENCODING_AES_KEY={_AES_KEY}\n"
            "FEISHU_APP_ID=cli_test123\n"
            f"FEISHU_APP_SECRET={_FEISHU_SECRET}\n"
            "JARVIS_CLOUD_HOST=relay.example.com\n"
            "JARVIS_CLOUD_SCHEME=https\n"
            f"JARVIS_SSH_KEY_PATH={key_file}\n"
            f"JARVIS_MOBILE_TOKEN={_MOBILE_TOKEN}\n"
            f"WORKER_CONTROL_TOKEN={_WORKER_TOKEN}\n"
            f"JARVIS_WORKER_ROOT={worker_dir}\n"
            f"JARVIS_PROXY_CLIENT_EXE={proxy_client}\n"
            "MEMORY_SYNC_ENABLED=1\n"
        )

    @staticmethod
    def states() -> dict[str, str]:
        return {s["id"]: s["state"] for s in skill_registry.list_skills("en")}


# ---------------------------------------------------------------------------
# 1. brain_config
# ---------------------------------------------------------------------------


class BrainConfigTests(IsolatedCase):
    def test_no_hardcoded_author_ip_when_unconfigured(self) -> None:
        self.write_env("DOMESTIC_API_KEY=" + _SECRET_A + "\n")
        with (
            mock.patch.object(brain_config, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(
                brain_config,
                "inspect_agy_credential_metadata",
                return_value={"exists": False, "has_refresh_token": False, "last_written": 0.0},
            ),
        ):
            state = brain_config.get_masked_cockpit_state(config_path=self.tmp / "bc.json", env_path=self.env_file)
        self.assertEqual(state["ecs_host"], "")
        self.assertNotIn(_SECRET_A, json.dumps(state, ensure_ascii=False))

    def test_config_path_private_repo_vs_instance(self) -> None:
        rp = brain_config.resolve_brain_config_path
        explicit = self.tmp / "explicit.json"
        self.assertEqual(rp(explicit), explicit)
        # clean instance / JARVIS_DATA_DIR mode
        self.assertEqual(rp(), self.tmp / "brain_config.json")
        # private repo mode keeps app/.brain_config.json
        with mock.patch.object(brain_config, "get_data_dir", return_value=brain_config.ROOT_DIR):
            self.assertEqual(rp(), brain_config.APP_DIR / ".brain_config.json")
        # patched module constant keeps priority (legacy test hook)
        patched = self.tmp / "patched.json"
        with mock.patch.object(brain_config, "BRAIN_CONFIG_FILE", patched):
            self.assertEqual(rp(), patched)

    def test_save_and_get_roundtrip_in_instance_dir(self) -> None:
        cfg = brain_config.get_brain_config()
        cfg = dict(cfg)
        cfg["active_preset"] = "custom"
        brain_config.save_brain_config(cfg)
        self.assertTrue((self.tmp / "brain_config.json").is_file())
        self.assertEqual(brain_config.get_brain_config().get("active_preset"), "custom")


# ---------------------------------------------------------------------------
# 2-3. 12-node skill tree (declarations + clean clone)
# ---------------------------------------------------------------------------


class SkillNodeDeclarationTests(IsolatedCase):
    def test_exact_ids_tiers_deps_and_guides_in_both_languages(self) -> None:
        for lang in ("zh-CN", "en"):
            skills = skill_registry.list_skills(lang)
            self.assertEqual([s["id"] for s in skills], _EXPECTED_IDS)
            for s in skills:
                self.assertEqual(s["tier"], _EXPECTED_TIERS[s["id"]], s["id"])
                self.assertEqual(s["depends_on"], _EXPECTED_DEPS.get(s["id"], []), s["id"])
                self.assertEqual(len(s["guide_steps"]), 3, s["id"])
                self.assertTrue(all(isinstance(x, str) and x for x in s["guide_steps"]))
                self.assertIn(s["state"], skill_registry.VALID_SKILL_STATES)
                self.assertIsInstance(s["lit"], bool)
                self.assertTrue(s["title"] and s["summary"])
                for f in s["fields"]:
                    self.assertEqual(
                        set(f), {"key", "aliases", "label", "placeholder", "secret", "required", "configured", "value_masked"}
                    )
        zh = {s["id"]: s["title"] for s in skill_registry.list_skills("zh-CN")}
        en = {s["id"]: s["title"] for s in skill_registry.list_skills("en")}
        self.assertNotEqual(zh, en)
        self.assertTrue(re.search(r"[\u4e00-\u9fff]", zh["core.brain"]))
        self.assertFalse(re.search(r"[\u4e00-\u9fff]", en["core.brain"]))

    def test_exposed_tools_and_detail_lookup(self) -> None:
        by_id = {s["id"]: s for s in skill_registry.list_skills("en")}
        self.assertEqual(by_id["notify.push"]["exposed_tools"], ["notify_wechat"])
        self.assertEqual(by_id["feishu.hub"]["exposed_tools"], ["feishu_doc", "feishu_send_or_drive"])
        self.assertEqual(by_id["jarvis.worker"]["exposed_tools"], ["worker_ctl"])
        self.assertEqual(by_id["memory.sync"]["exposed_tools"], ["memory_sync"])
        self.assertEqual(by_id["core.brain"]["exposed_tools"], [])
        detail = skill_registry.get_skill_detail("cloud.relay", "en")
        self.assertEqual(detail["id"], "cloud.relay")
        self.assertIsNone(skill_registry.get_skill_detail("nope.nope"))
        self.assertEqual(skill_registry.BASE_LOCAL_TOOLS, frozenset(_BASE_TOOLS))

    def test_fields_are_always_masked(self) -> None:
        self.boss_env()
        blob = json.dumps(
            [skill_registry.list_skills("zh-CN"), skill_registry.list_skills("en")], ensure_ascii=False
        )
        for secret in (_SECRET_A, _SECRET_B, _MAIL_USER, _MAIL_PASS, _FEISHU_SECRET, _WECOM_SECRET, _AES_KEY,
                       _MOBILE_TOKEN, _WORKER_TOKEN, "relay.example.com", str(self.tmp)):
            self.assertNotIn(secret, blob)
        feishu = skill_registry.get_skill_detail("feishu.hub", "en")
        sec = next(f for f in feishu["fields"] if f["key"] == "FEISHU_APP_SECRET")
        self.assertTrue(sec["configured"])
        self.assertEqual(sec["value_masked"], "****")
        self.assertTrue(sec["secret"])


class CleanCloneTests(IsolatedCase):
    def test_blocked_probes_never_contact_provider_or_poison_recovery(self):
        for sid in ("wechat.duplex", "cloud.standby", "brain.orchestra"):
            node = next(n for n in skill_nodes.SKILL_NODES if n.id == sid)
            with mock.patch.object(node, "probe") as network:
                result = skill_registry.probe_skill(sid, "en")
                network.assert_not_called()
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"], "BLOCKED")
            self.assertEqual(result["skill"]["missing_deps"], list(node.depends_on))
            self.assertIsNone(result["skill"]["last_probe"])
            self.assertFalse(result["steps"][0]["ok"])

    def test_everything_dark_and_tier2_blocked(self) -> None:
        for sid in _EXPECTED_IDS:
            self.assertFalse(skill_registry.is_skill_lit(sid), sid)
        states = self.states()
        self.assertTrue(all(st in ("DORMANT", "BLOCKED") for st in states.values()), states)
        by_id = {s["id"]: s for s in skill_registry.list_skills("en")}
        for sid in ("wechat.duplex", "cloud.standby"):
            self.assertEqual(by_id[sid]["state"], "BLOCKED")
            self.assertEqual(by_id[sid]["missing_deps"], ["cloud.relay"])
        self.assertEqual(by_id["brain.orchestra"]["state"], "BLOCKED")
        self.assertEqual(by_id["core.brain"]["state"], "DORMANT")
        self.assertEqual(skill_registry.get_exposed_tool_names(), set(_BASE_TOOLS))

    def test_tool_schema_keeps_base_and_prunes_peripherals(self) -> None:
        for lang in ("zh-CN", "en"):
            schema = tools.render_tool_schema(lang)
            reachable = _reachable_pages(lang, schema)
            for name in _BASE_TOOLS:
                self.assertIn(f"- {name}:", reachable)
            for name in _PERIPHERAL:
                self.assertNotIn(f"- {name}:", reachable)
            self.assertNotIn("systemd-run", schema)
        self.assertNotIn("- notify_wechat:", tools.render_tool_schema())

    def test_daemon_gates_all_false(self) -> None:
        gates = daemons.get_daemon_gates()
        self.assertTrue(gates)
        self.assertFalse(any(gates.values()), gates)
        self.assertFalse(daemons.should_start_mobile_gateway())
        self.assertFalse(daemons.should_start_ssh_tunnel())
        self.assertFalse(daemons.should_start_wake_sentinel())
        self.assertFalse(daemons.should_start_memory_sync())
        self.assertFalse(daemons.should_push_notifications())

    def test_unlit_hint_states_requirements_without_scripting_the_reply(self) -> None:
        en = tools.build_unlit_skill_hint("please send this to my WeChat", "en")
        zh = tools.build_unlit_skill_hint("把这个发到我微信", "zh-CN")
        self.assertIn("Skill Matrix", en)
        self.assertIn("credentials", en)
        self.assertIn("Probe", en)
        self.assertNotIn("3 steps", en)
        self.assertIn("能力矩阵", zh)
        self.assertIn("探测", zh)
        self.assertNotIn("3 步", zh)
        self.assertIn("Feishu", tools.build_unlit_skill_hint("create a feishu doc", "en"))
        self.assertIn("Worker", tools.build_unlit_skill_hint("dispatch the worker", "en"))
        self.assertEqual(tools.build_unlit_skill_hint("what is the weather today", "en"), "")
        self.assertEqual(tools.build_unlit_skill_hint("", "en"), "")

    def test_net_proxy_lit_by_successful_probe(self) -> None:
        node = next(n for n in skill_nodes.SKILL_NODES if n.id == "net.proxy")
        self.assertFalse(skill_registry.is_skill_lit("net.proxy"))
        ok_probe = (True, [{"name": "tcp_7890", "ok": True, "ms": 1, "detail": "listening"}], "found")
        with mock.patch.object(node, "probe", return_value=ok_probe):
            res = skill_registry.probe_skill("net.proxy", "en")
        self.assertTrue(res["ok"])
        self.assertTrue(skill_registry.is_skill_lit("net.proxy"))
        self.assertEqual(res["state"], "LIT")


# ---------------------------------------------------------------------------
# 4. Existing Boss .env compatibility
# ---------------------------------------------------------------------------


class BossEnvCompatibilityTests(IsolatedCase):
    def test_all_twelve_nodes_lit(self) -> None:
        self.boss_env()
        states = self.states()
        self.assertEqual(states, {sid: "LIT" for sid in _EXPECTED_IDS})
        for sid in _EXPECTED_IDS:
            self.assertTrue(skill_registry.is_skill_lit(sid), sid)

    def test_peripheral_tools_exposed_and_rendered(self) -> None:
        self.boss_env()
        exposed = skill_registry.get_exposed_tool_names()
        self.assertTrue(set(_PERIPHERAL) <= exposed)
        self.assertTrue(set(_BASE_TOOLS) <= exposed)
        for lang in ("zh-CN", "en"):
            schema = tools.render_tool_schema(lang)
            reachable = _reachable_pages(lang, schema)
            for name in _PERIPHERAL + _BASE_TOOLS:
                self.assertIn(f"- {name}:", reachable)
            self.assertIn("systemd-run", schema)
        self.assertIn("Send the boss", tools.render_tool_schema("en"))
        self.assertEqual(tools.build_unlit_skill_hint("message me on wechat", "en"), "")

    def test_daemon_gates_open(self) -> None:
        self.boss_env()
        with mock.patch.object(daemons.shutil, "which", return_value="ssh"):
            gates = daemons.get_daemon_gates()
        self.assertTrue(all(gates.values()), gates)


# ---------------------------------------------------------------------------
# 5. save_skill_config / probe_skill
# ---------------------------------------------------------------------------


class SaveAndProbeTests(IsolatedCase):
    def test_save_preserves_comments_and_ignores_masked_values(self) -> None:
        self.write_env("# top comment\nOTHER_KEY=keep-me\n\nFEISHU_APP_SECRET=" + _FEISHU_SECRET + "\n# tail\n")
        res = skill_registry.save_skill_config(
            "feishu.hub",
            {
                "FEISHU_APP_ID": "cli_new123",
                "FEISHU_APP_SECRET": "****",
                "FEISHU_FOLDER_TOKEN": "__KEEP__",
                "FEISHU_RECEIVE_ID": "abc****def",
                "NOT_A_FIELD": "ignored",
            },
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["updated_keys"], ["FEISHU_APP_ID"])
        text = self.env_file.read_text(encoding="utf-8")
        self.assertIn("# top comment", text)
        self.assertIn("# tail", text)
        self.assertIn("OTHER_KEY=keep-me", text)
        self.assertIn("FEISHU_APP_SECRET=" + _FEISHU_SECRET, text)
        self.assertIn("FEISHU_APP_ID=cli_new123", text)
        self.assertNotIn("NOT_A_FIELD", text)
        self.assertNotIn("FEISHU_FOLDER_TOKEN", text)
        self.assertNotIn("FEISHU_RECEIVE_ID", text)
        self.assertEqual(os.environ["FEISHU_APP_ID"], "cli_new123")
        self.assertEqual(res["state"], "LIT")
        self.assertTrue(res["lit"])
        self.assertEqual(res["skill"]["id"], "feishu.hub")
        self.assertNotIn(_FEISHU_SECRET, json.dumps(res, ensure_ascii=False))
        # line order preserved
        keys = [ln.split("=", 1)[0] for ln in text.splitlines() if "=" in ln]
        self.assertEqual(keys, ["OTHER_KEY", "FEISHU_APP_SECRET", "FEISHU_APP_ID"])

    def test_save_updates_existing_environ_key(self) -> None:
        os.environ["FEISHU_APP_ID"] = "old"
        skill_registry.save_skill_config("feishu.hub", {"FEISHU_APP_ID": "cli_fresh"})
        self.assertEqual(os.environ["FEISHU_APP_ID"], "cli_fresh")
        skill_registry.save_skill_config("feishu.hub", {"FEISHU_APP_ID": ""})
        self.assertEqual(os.environ["FEISHU_APP_ID"], "")

    def test_state_file_fingerprint_and_probe_state_machine(self) -> None:
        self.boss_env()
        res = skill_registry.save_skill_config("feishu.hub", {"FEISHU_APP_ID": "cli_other"})
        self.assertTrue(res["lit"])
        st = json.loads(self.state_file.read_text(encoding="utf-8"))
        fp = st["nodes"]["feishu.hub"]["fingerprint"]
        self.assertRegex(fp, r"^[0-9a-f]{64}$")
        self.assertIn("saved_at", st["nodes"]["feishu.hub"])

        node = next(n for n in skill_nodes.SKILL_NODES if n.id == "feishu.hub")
        bad = (False, [{"name": "tenant_access_token", "ok": False, "ms": 5, "detail": "key=" + _FEISHU_SECRET}],
               "denied for " + _FEISHU_SECRET)
        with mock.patch.object(node, "probe", return_value=bad):
            res_bad = skill_registry.probe_skill("feishu.hub", "en")
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["state"], "DEGRADED")
        self.assertFalse(skill_registry.is_skill_lit("feishu.hub"))
        self.assertNotIn(_FEISHU_SECRET, json.dumps(res_bad, ensure_ascii=False))
        self.assertNotIn(_FEISHU_SECRET, self.state_file.read_text(encoding="utf-8"))
        self.assertIn("****", res_bad["message"])
        self.assertEqual(set(res_bad), {"ok", "state", "latency_ms", "steps", "message", "skill"})
        self.assertEqual(set(res_bad["steps"][0]), {"name", "ok", "ms", "detail"})
        probe_rec = json.loads(self.state_file.read_text(encoding="utf-8"))["nodes"]["feishu.hub"]["last_probe"]
        self.assertEqual(set(probe_rec), {"ok", "state", "latency_ms", "steps", "message", "ts", "config_fingerprint"})
        self.assertEqual(probe_rec["config_fingerprint"], fp)

        good = (True, [{"name": "tenant_access_token", "ok": True, "ms": 5, "detail": "code=0"}], "ok")
        with mock.patch.object(node, "probe", return_value=good):
            res_ok = skill_registry.probe_skill("feishu.hub", "en")
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["state"], "LIT")
        self.assertTrue(skill_registry.is_skill_lit("feishu.hub"))

    def test_changed_credentials_clear_stale_failed_probe(self) -> None:
        self.boss_env()
        node = next(n for n in skill_nodes.SKILL_NODES if n.id == "feishu.hub")
        with mock.patch.object(node, "probe", return_value=(False, [], "nope")):
            skill_registry.probe_skill("feishu.hub", "en")
        self.assertEqual(self.states()["feishu.hub"], "DEGRADED")
        skill_registry.save_skill_config("feishu.hub", {"FEISHU_APP_SECRET": "fresh" + "Secret" + "7766554433"})
        detail = skill_registry.get_skill_detail("feishu.hub", "en")
        self.assertEqual(detail["state"], "LIT")
        self.assertIsNone(detail["last_probe"])

    def test_slow_probe_is_capped_by_wall_clock_timeout(self) -> None:
        self.assertLessEqual(skill_registry.PROBE_TIMEOUT_SEC, 8.0)
        self.boss_env()
        node = next(n for n in skill_nodes.SKILL_NODES if n.id == "feishu.hub")

        def slow(_lang: str):
            time.sleep(1.2)
            return True, [], "late"

        with (
            mock.patch.object(skill_registry, "PROBE_TIMEOUT_SEC", 0.25),
            mock.patch.object(node, "probe", side_effect=slow),
        ):
            t0 = time.monotonic()
            res = skill_registry.probe_skill("feishu.hub", "en")
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertLessEqual(elapsed, 8.0)
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["message"])
        self.assertEqual(res["state"], "DEGRADED")

    def test_probe_exception_never_leaks(self) -> None:
        self.boss_env()
        node = next(n for n in skill_nodes.SKILL_NODES if n.id == "feishu.hub")
        with mock.patch.object(node, "probe", side_effect=RuntimeError("boom " + _FEISHU_SECRET)):
            res = skill_registry.probe_skill("feishu.hub", "en")
        self.assertFalse(res["ok"])
        self.assertNotIn(_FEISHU_SECRET, json.dumps(res, ensure_ascii=False))

    def test_unknown_skill_is_handled(self) -> None:
        self.assertFalse(skill_registry.save_skill_config("nope", {"A": "b"})["ok"])
        self.assertFalse(skill_registry.probe_skill("nope")["ok"])
        self.assertFalse(skill_registry.is_skill_lit("nope"))


# ---------------------------------------------------------------------------
# 6. Bilingual router
# ---------------------------------------------------------------------------


class BilingualRouterTests(IsolatedCase):
    def test_english_standalone_switch_variants(self) -> None:
        p = router.parse_standalone_switch
        self.assertEqual(p("switch to sonnet high"), ("sonnet", "high"))
        self.assertEqual(p("switch to claude sonnet 5.5 high"), ("sonnet", "high"))
        self.assertEqual(p("use opus low"), ("claude", "low"))
        self.assertEqual(p("use gpt xhigh"), ("gpt", "xhigh"))
        self.assertEqual(p("switch to gemini"), ("gemini", None))
        self.assertEqual(p("switch to deepseek"), ("domestic", None))
        self.assertEqual(p("switch to orchestra"), ("orchestra", None))
        self.assertEqual(p("Jarvis, switch to sonnet high please"), ("sonnet", "high"))
        # Chinese rules keep working side by side
        self.assertEqual(p("切Claude sonnet 高"), ("sonnet", "high"))
        self.assertEqual(p("/sonnet high"), ("sonnet", "high"))

    def test_english_auto_restore_variants(self) -> None:
        for phrase in (
            "back to auto", "switch back to auto", "go back to auto", "default model", "default mode",
            "auto mode", "restore default model", "unlock model",
        ):
            self.assertEqual(router.parse_standalone_switch(phrase), ("auto", None), phrase)
        self.assertEqual(router.parse_standalone_switch("改回日常聊天模型"), ("auto", None))

    def test_task_sentences_are_never_standalone_switches(self) -> None:
        for phrase in (
            "switch to sonnet high and rewrite this abstract",
            "use opus low to review my code",
            "what is the default model in pytorch",
            "I want to switch to gemini because the answers were slow yesterday",
        ):
            self.assertEqual(router.parse_standalone_switch(phrase), (None, None), phrase)
        self.assertEqual(router.extract_explicit_mode("use opus low to review my code"), "claude")
        self.assertEqual(router.extract_explicit_effort("use opus low to review my code"), "low")

    def test_english_model_status_query(self) -> None:
        for q in ("what model are you using", "which model are you on", "what brain are you using",
                  "current model", "model status", "which engine is running"):
            self.assertTrue(router.is_model_status_query(q), q)
        self.assertFalse(router.is_model_status_query("what model are you using to train my classifier on this dataset"))
        self.assertTrue(router.is_model_status_query("当前用的什么模型？"))

    def test_english_new_topic_intent(self) -> None:
        for q in ("new topic", "clean slate", "wipe the slate clean", "start fresh", "fresh start", "start over",
                  "change of subject", "reset session", "clear context", "Sir, new topic"):
            self.assertEqual(router.parse_new_topic_intent(q), (True, ""), q)
        self.assertEqual(
            router.parse_new_topic_intent("Clean slate, check tomorrow's schedule"),
            (True, "check tomorrow's schedule"),
        )
        self.assertEqual(router.parse_new_topic_intent("don't start a new topic"), (False, ""))
        self.assertEqual(router.parse_new_topic_intent("what does clean slate mean"), (False, ""))
        self.assertEqual(router.parse_new_topic_intent("翻篇，帮我查下明早天气"), (True, "帮我查下明早天气"))

    def test_labels_and_replies_per_language(self) -> None:
        self.assertEqual(router.get_mode_label("auto", "en"), "AUTO Smart Routing")
        self.assertEqual(router.get_mode_label("orchestra", "en"), "Orchestra Dual-Brain")
        self.assertEqual(router.get_mode_label("auto", "zh-CN"), "AUTO 智能调度")
        self.assertEqual(router.get_mode_label("auto"), "AUTO 智能调度")  # JARVIS_LANG=zh-CN
        probe = router.RouteDecision(provider="agy", model="Claude Sonnet 5.5 (High)", effort="high", tag="Sonnet", reason="t")
        self.assertEqual(
            router.format_switch_reply("sonnet", "high", probe, "en"),
            "Switched to Claude Sonnet · Claude Sonnet 5.5 (High), Sir.",
        )
        self.assertEqual(router.format_switch_reply("claude", "low", None, "en"), "Switched to Claude Opus · LOW, Sir.")
        self.assertEqual(router.format_switch_reply("auto", None, None, "en"), "Back on AUTO smart routing, Sir.")
        self.assertEqual(router.format_switch_reply("auto", lang="zh-CN"), "已切回 AUTO 智能调度模式。")
        self.assertTrue(router.format_switch_reply("sonnet", "high", probe, "zh-CN").startswith("已锁定切换至 Claude Sonnet · Claude Sonnet 5.5 (High)"))
        self.assertEqual(router.format_reset_reply("en"), "Consider it wiped, Sir.")
        self.assertEqual(router.format_reset_reply("zh-CN"), "好，翻篇了。")
        self.assertEqual(router.format_reset_reply(), "好，翻篇了。")
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            self.assertEqual(router.format_reset_reply(), "Consider it wiped, Sir.")
            self.assertEqual(router.get_mode_label("gpt"), "GPT")
            self.assertEqual(router.get_mode_label("auto"), "AUTO Smart Routing")


# ---------------------------------------------------------------------------
# 7. Bilingual memory tree
# ---------------------------------------------------------------------------


class BilingualMemoryTreeTests(IsolatedCase):
    REF = date(2026, 12, 2)  # a Wednesday
    MONDAY = REF - timedelta(days=REF.weekday())

    def test_english_single_dates(self) -> None:
        m = memory_tree._match_single_date_in_text
        ref = self.REF
        self.assertEqual(m("today", ref)[0], ref)
        self.assertEqual(m("see you tonight", ref)[0], ref)
        self.assertEqual(m("this morning", ref)[0], ref)
        self.assertEqual(m("yesterday", ref)[0], ref - timedelta(days=1))
        self.assertEqual(m("last night", ref)[0], ref - timedelta(days=1))
        self.assertEqual(m("the day before yesterday", ref)[0], ref - timedelta(days=2))
        self.assertEqual(m("day before yesterday", ref)[0], ref - timedelta(days=2))
        self.assertEqual(m("tomorrow", ref)[0], ref + timedelta(days=1))
        self.assertEqual(m("the day after tomorrow", ref)[0], ref + timedelta(days=2))
        self.assertEqual(m("3 days ago", ref)[0], ref - timedelta(days=3))
        self.assertEqual(m("three days ago", ref)[0], ref - timedelta(days=3))
        self.assertEqual(m("1 day ago", ref)[0], ref - timedelta(days=1))
        names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        for idx, name in enumerate(names):
            self.assertEqual(m(f"last {name}", ref)[0], self.MONDAY - timedelta(days=7) + timedelta(days=idx), name)
            self.assertEqual(m(f"this {name}", ref)[0], self.MONDAY + timedelta(days=idx), name)
            self.assertEqual(m(f"next {name}", ref)[0], self.MONDAY + timedelta(days=7 + idx), name)
            bare = self.MONDAY + timedelta(days=idx)
            if bare > ref:
                bare -= timedelta(days=7)
            self.assertEqual(m(name, ref)[0], bare, name)
        self.assertEqual(m("last sat", ref)[0], self.MONDAY - timedelta(days=2))
        self.assertIsNone(m("sat", ref)[0])  # bare short forms must never match
        self.assertIsNone(m("sun", ref)[0])
        self.assertIsNone(m("I sat down", ref)[0])
        self.assertEqual(m("Nov 28", ref)[0], date(2026, 11, 28))
        self.assertEqual(m("November 28th", ref)[0], date(2026, 11, 28))
        self.assertEqual(m("Dec 1, 2026", ref)[0], date(2026, 12, 1))
        # Chinese expressions are untouched
        self.assertEqual(m("前天", ref)[0], ref - timedelta(days=2))

    def test_english_ranges(self) -> None:
        r = memory_tree.resolve_date_range
        ref = self.REF
        self.assertEqual(r("this week", reference_date=ref)[:2], (self.MONDAY.isoformat(), (self.MONDAY + timedelta(days=6)).isoformat()))
        self.assertEqual(
            r("last week", reference_date=ref)[:2],
            ((self.MONDAY - timedelta(days=7)).isoformat(), (self.MONDAY - timedelta(days=1)).isoformat()),
        )
        self.assertEqual(r("this month", reference_date=ref)[:2], ("2026-12-01", "2026-12-31"))
        self.assertEqual(r("last month", reference_date=ref)[:2], ("2026-11-01", "2026-11-30"))
        self.assertEqual(r("next month", reference_date=ref)[:2], ("2027-01-01", "2027-01-31"))
        self.assertEqual(r("this year", reference_date=ref)[:2], ("2026-01-01", "2026-12-31"))
        self.assertEqual(r("last year", reference_date=ref)[:2], ("2025-01-01", "2025-12-31"))
        self.assertEqual(r("past 7 days", reference_date=ref)[:2], ("2026-11-26", "2026-12-02"))
        self.assertEqual(r("last 3 days", reference_date=ref)[:2], ("2026-11-30", "2026-12-02"))
        s, e, _lbl, _tok = r("from Nov 25 to Nov 28", reference_date=ref)
        self.assertEqual((s, e), ("2026-11-25", "2026-11-28"))
        self.assertEqual(r("yesterday", reference_date=ref)[:2], ("2026-12-01", "2026-12-01"))
        self.assertEqual(r("本月", reference_date=ref)[:2], ("2026-12-01", "2026-12-31"))
        self.assertEqual(r("nothing temporal here", reference_date=ref)[:2], (None, None))

    def _engine(self) -> memory_tree.MemoryTreeEngine:
        eng = memory_tree.MemoryTreeEngine(db_path=self.tmp / "tree.db", drawers_dir=self.tmp / "drawers")
        self.addCleanup(eng.close)
        return eng

    def test_multi_currency_ledger_extraction(self) -> None:
        eng = self._engine()
        cases = (
            ("spent $18.5 on lunch", 18.5, "expense", "USD", "2026-12-02"),
            ("earned $200", 200.0, "income", "USD", "2026-12-02"),
            ("coffee 4.5 usd", 4.5, "expense", "USD", "2026-12-02"),
            ("dinner £32 yesterday", 32.0, "expense", "GBP", "2026-12-01"),
            ("前天早饭包子 12.5", 12.5, "expense", "CNY", "2026-11-30"),
            ("午饭 30元", 30.0, "expense", "CNY", "2026-12-02"),
            ("收到工资 +5000", 5000.0, "income", "CNY", "2026-12-02"),
        )
        for text, amt, direction, cur, day in cases:
            res = eng.record_entry("ledger", text, reference_date=self.REF)
            self.assertEqual(res["amount"], amt, text)
            self.assertEqual(res["direction"], direction, text)
            self.assertEqual(res["currency"], cur, text)
            self.assertEqual(res["event_date"], day, text)
        # public helper + backward-compatible signature
        self.assertEqual(memory_tree.extract_ledger_money("spent $18.5 on lunch"), (18.5, "expense", "USD"))
        self.assertEqual(memory_tree.extract_ledger_money("paid 20 pounds for a taxi"), (20.0, "expense", "GBP"))
        self.assertEqual(memory_tree.extract_ledger_money("got paid 100 usd"), (100.0, "income", "USD"))
        self.assertEqual(memory_tree.extract_ledger_amount_and_direction("spent $18.5 on lunch"), (18.5, "expense"))
        self.assertEqual(memory_tree.extract_ledger_amount_and_direction("今天午饭 25元"), (25.0, "expense"))

    def test_query_formatting_per_language_and_currency_symbols(self) -> None:
        eng = self._engine()
        eng.record_entry("ledger", "dinner £32 yesterday", reference_date=self.REF)
        eng.record_entry("ledger", "spent $18.5 on lunch", reference_date=self.REF)
        eng.record_entry("ledger", "前天早饭包子 12.5", reference_date=self.REF)
        res_en = eng.query_drawer("how much did I spend yesterday", reference_date=self.REF, lang="en")
        self.assertEqual(res_en["drawer"], "ledger")
        self.assertEqual(res_en["count"], 1)
        self.assertIn("Drawer search", res_en["formatted"])
        self.assertIn("£32.00", res_en["formatted"])
        self.assertIn("Spent", res_en["formatted"])
        self.assertEqual(res_en["items"][0]["currency"], "GBP")
        res_zh = eng.query_drawer("昨天我的账", reference_date=self.REF, lang="zh-CN")
        self.assertIn("抽屉检索", res_zh["formatted"])
        self.assertIn("总支出", res_zh["formatted"])
        self.assertIn("£32.00", res_zh["formatted"])
        month = eng.query_drawer("expenses this month", reference_date=self.REF, lang="en")
        self.assertIn("$18.50", month["formatted"])
        self.assertIn("£32.00", month["formatted"])
        self.assertEqual(set(month["totals_by_currency"]), {"GBP", "USD"})
        empty = eng.query_drawer("ledger last year", reference_date=self.REF, lang="en")
        self.assertIn("0 matches", empty["formatted"])
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            auto_en = eng.query_drawer("expenses yesterday", reference_date=self.REF)
        self.assertIn("Drawer search", auto_en["formatted"])
        notes = eng.record_entry("notes", "buy milk", reference_date=self.REF)
        self.assertEqual(notes["currency"], "CNY")

    def test_currency_column_auto_migrates_legacy_db(self) -> None:
        legacy = self.tmp / "legacy.db"
        conn = sqlite3.connect(str(legacy))
        conn.executescript(
            """
            CREATE TABLE drawer_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE NOT NULL, drawer TEXT NOT NULL,
                event_date TEXT NOT NULL, year_month TEXT NOT NULL, content TEXT NOT NULL, amount REAL,
                direction TEXT NOT NULL DEFAULT 'note', category TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL
            );
            INSERT INTO drawer_entries (uid, drawer, event_date, year_month, content, amount, direction, created_at)
            VALUES ('u1', 'ledger', '2026-11-30', '2026-11', '旧账 10元', 10.0, 'expense', 0);
            """
        )
        conn.commit()
        conn.close()
        eng = memory_tree.MemoryTreeEngine(db_path=legacy, drawers_dir=self.tmp / "legacy_drawers")
        self.addCleanup(eng.close)
        cols = {r[1]: r for r in eng._conn.execute("PRAGMA table_info(drawer_entries)").fetchall()}
        self.assertIn("currency", cols)
        row = eng._conn.execute("SELECT currency FROM drawer_entries WHERE uid='u1'").fetchone()
        self.assertEqual(row["currency"], "CNY")
        res = eng.record_entry("ledger", "spent $5 on tea", reference_date=self.REF)
        self.assertEqual(res["currency"], "USD")


# ---------------------------------------------------------------------------
# eq.py
# ---------------------------------------------------------------------------


class EqBilingualTests(IsolatedCase):
    def test_time_context_and_greeting(self) -> None:
        now = datetime(2026, 12, 2, 9, 5)
        self.assertEqual(eq.build_time_context(now, "en"), "2026-12-02 09:05 (Wed)")
        self.assertEqual(eq.build_time_context(now, "zh-CN"), "2026-12-02 09:05（周三）")
        self.assertEqual(eq.build_time_context(now), "2026-12-02 09:05（周三）")
        text, tag = eq.build_eq_greeting(now, dry_run=True, lang="en")
        self.assertEqual(text, "Good morning, Sir. All systems nominal — at your disposal.")
        self.assertTrue(tag.startswith("09:05"))
        self.assertIn("早上好", eq.build_eq_greeting(now, dry_run=True, lang="zh-CN")[0])
        for hour, word in ((3, "late"), (13, "Good afternoon"), (21, "Good evening")):
            self.assertIn(word, eq.build_eq_greeting(datetime(2026, 12, 2, hour, 0), dry_run=True, lang="en")[0])
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            self.assertIn("(Wed)", eq.build_time_context(now))

    def test_state_file_isolated_per_data_dir(self) -> None:
        self.assertEqual(eq._state_file(), self.tmp / ".eq_state.json")
        self.assertEqual(eq._today_file(), self.tmp / "dashboard" / "TODAY.md")
        self.assertEqual(eq._life_vault(), self.tmp / "memory" / "vault" / "life.md")
        with mock.patch.object(eq, "get_data_dir", return_value=eq.ROOT_DIR):
            self.assertEqual(eq._state_file(), eq.STATE_FILE)

    def test_upcoming_events_read_from_instance_dashboard(self) -> None:
        (self.tmp / "dashboard").mkdir(parents=True, exist_ok=True)
        soon = (date.today() + timedelta(days=2)).isoformat()
        (self.tmp / "dashboard" / "TODAY.md").write_text(f"- [ ] {soon}: dentist visit\n", encoding="utf-8")
        events = eq._scan_upcoming_events(date.today())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], 2)
        text, _tag = eq.build_eq_greeting(datetime.now(), dry_run=True, lang="en")
        self.assertIn("dentist", text)


# ---------------------------------------------------------------------------
# 8. backends (0-token replies, status localisation, brain onboarding) & HUD
# ---------------------------------------------------------------------------

_TIERS_STUB = {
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


class _FailingRunner:
    is_alive = False

    async def ask(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("synthetic runner failure")

    async def destroy(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


class BackendsBilingualTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        patches = [
            mock.patch.object(brain_config, "BRAIN_CONFIG_FILE", self.tmp / "empty_brain_cfg.json"),
            mock.patch.object(router, "get_model_tiers", return_value=_TIERS_STUB),
            mock.patch.object(backends, "get_model_tiers", return_value=_TIERS_STUB),
            mock.patch.object(router, "_is_overseas_reachable", return_value=True),
            mock.patch.object(backends, "is_fullscreen_or_game_active", return_value=(False, "")),
            mock.patch.object(backends, "is_agy_auth_tripped", return_value=(False, "")),
            mock.patch.object(backends, "append_blackbox", lambda *a, **k: None),
            # never let the real repo .env leak into os.environ during the test
            mock.patch.object(backends, "load_dotenv", return_value={}),
            mock.patch.object(brain_config, "load_dotenv", return_value={}),
            mock.patch("app.config.load_dotenv", return_value={}),
            mock.patch("app.policy.load_dotenv", return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.statuses: list[str] = []
        self.orch = backends.SessionOrchestrator(
            HudSettings(mode="auto"),
            on_status=self.statuses.append,
            ledger_path=self.tmp / "ledger.db",
            enable_cloud_sync=False,
        )
        self.addCleanup(self.orch.shutdown)

        async def _noop_guard(sweep_done_today: bool = False) -> dict:
            return {"alerts": []}

        self.orch._safe_memory_guard = _noop_guard  # type: ignore[method-assign]

    def ask(self, text: str, channel: str = "desktop") -> tuple[str, str]:
        evt = threading.Event()
        box: dict[str, str] = {}
        self.orch.submit(
            text,
            on_done=lambda r: (box.setdefault("done", r), evt.set()),
            on_error=lambda e: (box.setdefault("error", e), evt.set()),
            channel=channel,
        )
        self.assertTrue(evt.wait(timeout=15.0), "orchestrator did not answer in time")
        return box.get("done", ""), box.get("error", "")

    def test_zero_token_replies_in_chinese(self) -> None:
        done, err = self.ask("切Claude sonnet 高")
        self.assertEqual(err, "")
        self.assertTrue(done.startswith("已锁定切换至 Claude Sonnet"), done)
        done, _ = self.ask("切回自动")
        self.assertEqual(done, "已切回 AUTO 智能调度模式。")
        done, _ = self.ask("新话题")
        self.assertEqual(done, "好，翻篇了。")
        done, _ = self.ask("你现在用的什么模型")
        self.assertIn("当前运行端", done)
        self.assertTrue(any(s.startswith("在线 ·") for s in self.statuses), self.statuses)

    def test_zero_token_replies_in_english(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            done, err = self.ask("switch to sonnet high")
            self.assertEqual(err, "")
            self.assertTrue(done.startswith("Switched to Claude Sonnet"), done)
            self.assertTrue(done.endswith(", Sir."), done)
            done, _ = self.ask("back to auto")
            self.assertEqual(done, "Back on AUTO smart routing, Sir.")
            done, _ = self.ask("clean slate")
            self.assertEqual(done, "Consider it wiped, Sir.")
            done, _ = self.ask("what model are you using")
            self.assertIn("Runtime:", done)
            self.assertIn("Channel mode:", done)
        self.assertTrue(any(s.startswith("Online · AUTO Smart Routing") for s in self.statuses), self.statuses)
        self.assertTrue(any(s.startswith("New session ·") for s in self.statuses), self.statuses)
        self.assertFalse(any("在线" in s for s in self.statuses[-3:]), self.statuses)

    def test_status_localisation_helper(self) -> None:
        self.assertEqual(backends._localize_status("在线 · AUTO 智能调度"), "在线 · AUTO 智能调度")
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            self.assertEqual(backends._localize_status("在线 · AUTO 智能调度"), "Online · AUTO Smart Routing")
            self.assertEqual(backends._localize_status("新会话 · AUTO"), "New session · AUTO")
            self.assertTrue(backends._localize_status("待机 · 已自净释放").startswith("Standby · "))

    def test_unignited_brain_gets_friendly_onboarding(self) -> None:
        self.assertFalse(skill_registry.is_skill_lit("core.brain"))
        for lang, needle in (("zh-CN", "管家激活"), ("en", "Butler Activation")):
            with (
                mock.patch.dict(os.environ, {"JARVIS_LANG": lang}),
                mock.patch.object(backends._ChannelState, "get_runner", lambda self_, provider: _FailingRunner()),
            ):
                done, err = self.ask("hello there, how is it going")
            self.assertEqual(err, "", lang)
            self.assertIn(needle, done)
            self.assertIn("Ctrl+D", done)
            self.assertNotIn("Traceback", done)
            self.assertNotIn("RuntimeError", done)
            self.assertNotIn("候选模型均执行失败", done)

    def test_brain_not_ready_message_is_bilingual(self) -> None:
        self.assertIn("Butler Activation", backends.brain_not_ready_message("en"))
        self.assertIn("管家激活", backends.brain_not_ready_message("zh-CN"))
        self.assertTrue(issubclass(backends.BrainNotReadyError, RuntimeError))

    def test_failure_with_lit_brain_still_reports_error(self) -> None:
        self.write_env("DOMESTIC_API_KEY=" + _SECRET_A + "\n")
        self.assertTrue(skill_registry.is_skill_lit("core.brain"))
        with mock.patch.object(backends._ChannelState, "get_runner", lambda self_, provider: _FailingRunner()):
            done, err = self.ask("hello there, how is it going")
        self.assertEqual(done, "")
        self.assertIn("候选模型均执行失败", err)

    def test_drawer_regexes_understand_english(self) -> None:
        for q in ("how much did I spend on lunch last week", "show my expenses", "what did i note yesterday",
                  "list my notes and ideas", "what's in my ledger"):
            self.assertTrue(backends._DRAWER_TOPIC_QUERY_RE.search(q), q)
        self.assertTrue(backends._DRAWER_QUESTION_HINT_RE.search("how much did I spend"))
        self.assertTrue(backends._DRAWER_PURE_WRITE_RE.match("log an expense of 5 dollars"))
        self.assertFalse(backends._DRAWER_TOPIC_QUERY_RE.search("write me a poem about the sea"))


class HudBilingualTests(IsolatedCase):
    def _stub_hud(self) -> jarvis_hud.JarvisHUD:
        hud = object.__new__(jarvis_hud.JarvisHUD)
        hud._agent_profile = {"agent_name": "Atlas", "owner_title": "Boss"}
        self.enterContext(mock.patch("app.peer_hud.get_agent_profile", return_value=hud._agent_profile))
        hud._busy = True
        hud._busy_since_mono = time.monotonic() - 9.0
        hud._slow_hint_shown = False
        hud._ui_lang = get_lang_for_stub()
        hud._lang_poll_mono = 0.0
        hud._status_text = jarvis_hud.hud_text("status_default", hud._ui_lang)
        hud._placeholder_active = False
        hud._draw_status_badge = mock.MagicMock()
        hud._poll_theme = mock.Mock()
        for attr in ("btn_send", "btn_new", "btn_deck", "btn_bb", "btn_quit", "_tray", "input_text"):
            setattr(hud, attr, mock.MagicMock())
        hud._post_ui = mock.MagicMock()
        return hud

    def test_busy_hint_follows_language_live(self) -> None:
        hud = self._stub_hud()
        self.assertTrue(hud._refresh_busy_hint())
        self.assertEqual(hud._status_text, "稍等，正在核对细节")
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            hud2 = self._stub_hud()
            self.assertTrue(hud2._refresh_busy_hint())
            self.assertEqual(hud2._status_text, "One moment, checking the details")

    def test_reset_bubble_follows_language(self) -> None:
        for lang, expect, meta in (("zh-CN", "好，翻篇了。", "新会话"), ("en", "Consider it wiped.", "New session")):
            with mock.patch.dict(os.environ, {"JARVIS_LANG": lang}):
                hud = self._stub_hud()
                hud._bubbles = []
                hud._add_bubble = mock.MagicMock()
                hud.orchestrator = mock.MagicMock()
                hud.trigger_reset()
                args = hud._add_bubble.call_args[0]
                self.assertEqual(args[1], expect)
                self.assertIn(meta, args[2])

    def test_tray_menu_labels_per_language(self) -> None:
        zh = dict(jarvis_hud.build_tray_menu_items("zh-CN"))
        en = dict(jarvis_hud.build_tray_menu_items("en"))
        self.assertEqual(set(zh), {0, 1001, 1002, 1003, 1004, 1005, 1006})
        self.assertTrue(zh[1006].startswith("切换语言") and zh[1006].endswith("English"), zh[1006])
        self.assertTrue(en[1006].startswith("Switch language") and en[1006].endswith("中文"), en[1006])
        self.assertIn("黑匣子", zh[1003])
        self.assertIn("Blackbox", en[1003])
        self.assertNotEqual(zh[1005], en[1005])

    def test_tray_menu_reads_language_every_time_it_opens(self) -> None:
        tray = jarvis_hud._Win32TrayIcon(ico_path=self.tmp / "missing.ico", on_switch_lang=lambda: None)
        fake_user32 = mock.MagicMock()
        fake_user32.CreatePopupMenu.return_value = 1
        fake_user32.TrackPopupMenu.return_value = 0
        captured: list[list[str]] = []

        def _append(_h, _flags, cmd_id, label):
            if captured and cmd_id == 1001:
                pass
            if cmd_id == 1001:
                captured.append([])
            if cmd_id:
                captured[-1].append(label)

        fake_user32.AppendMenuW.side_effect = _append
        with mock.patch.object(jarvis_hud, "_USER32", fake_user32):
            with mock.patch.dict(os.environ, {"JARVIS_LANG": "zh-CN"}):
                tray._show_menu(99)
            with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
                tray._show_menu(99)
        self.assertEqual(len(captured), 2)
        self.assertNotEqual(captured[0], captured[1])
        self.assertTrue(any(lbl.startswith("切换语言") for lbl in captured[0]))
        self.assertTrue(any(lbl.startswith("Switch language") for lbl in captured[1]))

    def test_apply_language_updates_widgets_and_tray(self) -> None:
        hud = self._stub_hud()
        hud._busy = False
        hud.apply_language("en")
        hud.btn_send.configure.assert_called_with(text="Send ↵")
        hud.btn_new.configure.assert_called_with(text="New Topic")
        hud.btn_deck.configure.assert_called_with(text="Cockpit")
        hud.btn_bb.configure.assert_called_with(text="Blackbox")
        self.assertNotIn("btn_hide", vars(hud))
        hud.btn_quit.configure.assert_called_with(text="Quit ×")
        hud._tray.set_tooltip.assert_called_with("Atlas · Online")
        self.assertEqual(hud._status_text, "AUTO · Configured")
        hud.apply_language("zh-CN")
        hud.btn_send.configure.assert_called_with(text="发送 ↵")
        hud._tray.set_tooltip.assert_called_with("Atlas · 在线")
        self.assertEqual(hud._status_text, "AUTO · 已配置")
        self.assertEqual(jarvis_hud.hud_text("placeholder", "en"), "How may I help, Sir… (paste or drop files)")
        self.assertEqual(jarvis_hud.hud_text("placeholder", "zh-CN"), "请讲，Sir…（支持粘贴或拖入文件）")

    def test_apply_language_keeps_live_route_status(self) -> None:
        hud = self._stub_hud()
        hud._busy = False
        hud._status_text = "Sonnet High"
        hud.apply_language("en")
        self.assertEqual(hud._status_text, "Sonnet High")

    def test_ipc_lang_commands_and_polling(self) -> None:
        hud = self._stub_hud()
        hud._handle_ipc_command("LANG:EN")
        hud._post_ui.assert_called_with(hud.apply_language, "EN")
        hud._handle_ipc_command("LANG:ZH-CN")
        hud._post_ui.assert_called_with(hud.apply_language, "ZH-CN")
        hud._handle_ipc_command("LANG")
        hud._post_ui.assert_called_with(hud.apply_language, None)
        self.assertEqual(jarvis_hud.normalize_lang("EN"), "en")
        self.assertEqual(jarvis_hud.normalize_lang("ZH-CN"), "zh-CN")
        # Cockpit-driven switch (language file / env) is detected by the polling hook
        hud.apply_language = mock.MagicMock()  # type: ignore[method-assign]
        with mock.patch.dict(os.environ, {"JARVIS_LANG": "en"}):
            hud._poll_language_change()
        hud.apply_language.assert_called_once_with("en")
        hud.apply_language.reset_mock()
        hud._lang_poll_mono = time.monotonic()  # throttled: no re-poll within ~1s
        hud._poll_language_change()
        hud.apply_language.assert_not_called()

    def test_language_file_switch_is_picked_up_without_restart(self) -> None:
        with mock.patch.dict(os.environ, {"JARVIS_LANG": ""}):
            os.environ.pop("JARVIS_LANG", None)
            hud = self._stub_hud()
            hud.apply_language = mock.MagicMock()  # type: ignore[method-assign]
            (self.tmp / ".jarvis_lang").write_text("en\n", encoding="utf-8")
            hud._poll_language_change()
            hud.apply_language.assert_called_once_with("en")

    def test_blackbox_dir_follows_data_dir(self) -> None:
        hud = self._stub_hud()
        hud.root = mock.Mock()
        with mock.patch("app.blackbox_viewer.show_blackbox") as show, \
                mock.patch.object(jarvis_hud.os, "startfile", create=True) as external:
            hud.open_blackbox()
        show.assert_called_once_with(hud.root, self.tmp / "logs/blackbox", hud.THEME, hud._ui_lang)
        external.assert_not_called()
        self.assertFalse((self.tmp / "logs/blackbox").exists())


def get_lang_for_stub() -> str:
    from core.i18n import get_lang

    return get_lang()


# ---------------------------------------------------------------------------
# 9. Privacy & core/ import purity
# ---------------------------------------------------------------------------


class PrivacyAndPurityTests(unittest.TestCase):
    FILES = (
        "core/skill_registry.py",
        "core/skill_nodes.py",
        "core/daemons.py",
        "app/brain_config.py",
        "app/tools.py",
        "app/router.py",
        "app/memory_tree.py",
        "app/backends.py",
        "app/jarvis_hud.py",
        "app/eq.py",
        "app/test_skill_tree_and_bilingual.py",
    )

    def test_no_private_literals_in_touched_files(self) -> None:
        offenders: list[str] = []
        author_ips, path_tokens, _ = privacy_scan._compile_rule_pack(None)
        for rel in self.FILES:
            text = (ROOT_DIR / rel).read_text(encoding="utf-8")
            for no, line in enumerate(text.splitlines(), 1):
                for kind, _ in privacy_scan._scan_line(line, author_ips, path_tokens):
                    offenders.append(f"{rel}:{no}:{kind}")
        self.assertEqual(offenders, [])

    def test_core_modules_never_import_app_or_worker(self) -> None:
        pat = re.compile(r"^\s*(?:from|import)\s+(app|worker)\b", re.MULTILINE)
        for rel in ("core/skill_registry.py", "core/skill_nodes.py", "core/daemons.py"):
            text = (ROOT_DIR / rel).read_text(encoding="utf-8")
            self.assertEqual(pat.findall(text), [], rel)
            self.assertFalse(text.startswith("\ufeff"), rel)

    def test_core_modules_only_use_stdlib_and_core(self) -> None:
        stdlib = set(sys.stdlib_module_names)
        pat = re.compile(r"^(?:from|import)\s+([A-Za-z_][\w]*)", re.MULTILINE)
        for rel in ("core/skill_registry.py", "core/skill_nodes.py", "core/daemons.py"):
            text = (ROOT_DIR / rel).read_text(encoding="utf-8")
            for mod in pat.findall(text):
                self.assertTrue(mod in stdlib or mod in ("core", "__future__"), f"{rel}: {mod}")

    def test_probe_code_never_spawns_llm_clis(self) -> None:
        text = (ROOT_DIR / "core/skill_nodes.py").read_text(encoding="utf-8")
        self.assertNotIn("run_agy", text)
        self.assertNotIn("chat/completions", text)
        for call in re.findall(r"_run\(\s*\[([^\]]*)\]", text):
            self.assertNotRegex(call, r"agy|codex")


if __name__ == "__main__":
    unittest.main()
