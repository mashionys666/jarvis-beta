"""Phase A foundation acceptance tests: paths / settings / bootstrap / i18n / cold start / dynamic data dir / export.

Run: py -3 -m unittest app.test_phase_a_foundation -v   (from the repo root)

Safety notes:
- Every test runs against temporary directories; the real memory / dashboard files are never read or written.
- Sensitive tokens (author IP, private paths, phone, mailbox) are only ever built by string concatenation.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import tomllib
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Import the heavy modules once under the real environment (module-level constants are resolved here).
from app.context_ledger import ContextLedger  # noqa: E402
from app.memory_tree import MemoryTreeEngine  # noqa: E402
from core import bootstrap, i18n, paths, settings  # noqa: E402
from scripts import blackbox_trim, export_public_repo, heartbeat, memory_guard, memory_index  # noqa: E402
from scripts import pc_ctl, privacy_scan, wake_sentinel  # noqa: E402

_BS = chr(92)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
_PROXY_KEYS = ("WECOM_PROXY_URL", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
LANGS = ("zh-CN", "en")


def _tmpdir() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="jarvis_phase_a_", ignore_cleanup_errors=True)


def _flatten(node: dict, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    for k, v in node.items():
        if isinstance(v, dict):
            out.update(_flatten(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def _lines(p: Path) -> int:
    return len(p.read_text(encoding="utf-8").splitlines())


def _stat_sig(p: Path):
    try:
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


class EnvIsolatedCase(unittest.TestCase):
    """Strip all JARVIS_* / proxy variables for the duration of every test."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in list(os.environ):
            if key.upper().startswith("JARVIS_") or key.upper() in _PROXY_KEYS:
                del os.environ[key]
        self._tmp = _tmpdir()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()


# ---------------------------------------------------------------------------
# core.paths
# ---------------------------------------------------------------------------
class PathsTests(EnvIsolatedCase):
    def test_env_override_wins_over_instance(self) -> None:
        fake_root = self.tmp / "root"
        (fake_root / "instance").mkdir(parents=True)
        (fake_root / "instance" / ".initialized").touch()
        override = self.tmp / "custom_data"
        os.environ["JARVIS_DATA_DIR"] = str(override)
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            self.assertEqual(paths.get_data_dir(), override.resolve())
        self.assertFalse(override.exists(), "no auto-bootstrap unless JARVIS_AUTO_BOOTSTRAP=1")

    def test_env_override_optional_auto_bootstrap(self) -> None:
        override = self.tmp / "auto_data"
        os.environ["JARVIS_DATA_DIR"] = str(override)
        os.environ["JARVIS_AUTO_BOOTSTRAP"] = "1"
        self.assertEqual(paths.get_data_dir(), override.resolve())
        self.assertTrue(paths.is_instance_initialized(override))
        self.assertTrue((override / "memory" / "profile.md").is_file())

    def test_initialized_instance_preferred_over_private_repo_layout(self) -> None:
        fake_root = self.tmp / "root"
        (fake_root / "instance").mkdir(parents=True)
        (fake_root / "instance" / ".initialized").touch()
        (fake_root / "memory").mkdir()
        (fake_root / "memory" / "profile.md").write_text("x", encoding="utf-8")
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            self.assertEqual(paths.get_data_dir(), fake_root / "instance")

    def test_private_repo_mode_does_not_create_instance(self) -> None:
        fake_root = self.tmp / "root"
        (fake_root / "memory").mkdir(parents=True)
        (fake_root / "memory" / "profile.md").write_text("x", encoding="utf-8")
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            for auto in (True, False):
                self.assertEqual(paths.get_data_dir(auto_bootstrap=auto), fake_root)
        self.assertFalse((fake_root / "instance").exists())

    def test_clean_checkout_auto_initializes_instance(self) -> None:
        fake_root = self.tmp / "root"
        # A clean checkout includes the shipped templates, never the user's instance.
        shutil.copytree(ROOT_DIR / "templates" / "zh-CN", fake_root / "templates" / "zh-CN")
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            inst = paths.get_data_dir(auto_bootstrap=False)
            self.assertEqual(inst, fake_root / "instance")
            self.assertFalse(inst.exists(), "auto_bootstrap=False must not create anything")
            inst = paths.get_data_dir()
            self.assertEqual(inst, fake_root / "instance")
            self.assertTrue(paths.is_instance_initialized(inst))
            for rel in ("memory/profile.md", "memory/rules.md", "memory/vault/INDEX.md",
                        "dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "config.toml"):
                self.assertTrue((inst / rel).is_file(), rel)
            self.assertEqual((inst / "memory/profile.md").read_text(encoding="utf-8"),
                             (fake_root / "templates/zh-CN/profile.md").read_text(encoding="utf-8"))
            self.assertEqual(paths.get_data_dir(), inst)

    def test_dir_helpers_follow_data_dir(self) -> None:
        d = self.tmp / "d"
        self.assertEqual(paths.get_dashboard_dir(d), d / "dashboard")
        self.assertEqual(paths.get_memory_dir(d), d / "memory")
        self.assertEqual(paths.get_vault_dir(d), d / "memory" / "vault")
        self.assertEqual(paths.get_blackbox_dir(d), d / "logs" / "blackbox")

    # --- python discovery ---
    def _fake_venv(self, root: Path, name: str) -> Path:
        if sys.platform == "win32":
            p = root / ".venv" / "Scripts" / name
        else:
            p = root / ".venv" / "bin" / name.replace(".exe", "")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ-fake")
        return p

    def test_find_python_cli_env_override(self) -> None:
        exe = self.tmp / "my_python.exe"
        exe.write_bytes(b"x")
        os.environ["JARVIS_PYTHON_EXE"] = str(exe)
        self.assertEqual(paths.find_python_cli(), str(exe))

    def test_find_python_cli_ignores_missing_env_target(self) -> None:
        os.environ["JARVIS_PYTHON_EXE"] = str(self.tmp / "does_not_exist.exe")
        found = paths.find_python_cli()
        self.assertTrue(found)
        self.assertNotEqual(found, os.environ["JARVIS_PYTHON_EXE"])

    def test_find_python_cli_venv_override_and_env_priority(self) -> None:
        fake_root = self.tmp / "root"
        venv_py = self._fake_venv(fake_root, "python.exe")
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            self.assertEqual(paths.find_python_cli(), str(venv_py))
            exe = self.tmp / "env_python.exe"
            exe.write_bytes(b"x")
            os.environ["JARVIS_PYTHON_EXE"] = str(exe)
            self.assertEqual(paths.find_python_cli(), str(exe))

    def test_find_python_cli_dynamic_discovery(self) -> None:
        fake_root = self.tmp / "root"
        fake_root.mkdir()
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            found = paths.find_python_cli()
        self.assertTrue(found)
        self.assertNotIn("windowsapps", found.lower())
        self.assertRegex(Path(found).name.lower(), r"^(py|python)")

    def test_find_pythonw_gui(self) -> None:
        fake_root = self.tmp / "root"
        fake_root.mkdir()
        with mock.patch.object(paths, "ROOT_DIR", fake_root):
            found = paths.find_pythonw_gui()
            self.assertTrue(found)
            self.assertNotIn("windowsapps", found.lower())

            exe = self.tmp / "my_pythonw.exe"
            exe.write_bytes(b"x")
            os.environ["JARVIS_PYTHONW_EXE"] = str(exe)
            self.assertEqual(paths.find_pythonw_gui(), str(exe))
            del os.environ["JARVIS_PYTHONW_EXE"]

            if sys.platform == "win32":
                venv_pyw = self._fake_venv(fake_root, "pythonw.exe")
                self.assertEqual(paths.find_pythonw_gui(), str(venv_pyw))
            else:
                self.assertEqual(paths.find_pythonw_gui(), paths.find_python_cli())


# ---------------------------------------------------------------------------
# core.settings
# ---------------------------------------------------------------------------
class SettingsTests(EnvIsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.blank = self.tmp / "blank_data"
        self.blank.mkdir()
        os.environ["JARVIS_DATA_DIR"] = str(self.blank)
        self.enterContext(mock.patch.object(settings, "ROOT_DIR", self.tmp / "engine"))
        for name in ("_DOTENV_MTIMES", "_DOTENV_VALUES", "_DOTENV_MANAGED_KEYS"):
            self.enterContext(mock.patch.object(settings, name, {}))

    def test_blank_instance_strings_are_empty(self) -> None:
        self.assertEqual(settings.get_cloud_host(), "")
        self.assertEqual(settings.get_cloud_base_url(), "")
        self.assertEqual(settings.get_portal_url(), "")
        self.assertEqual(settings.get_proxy_url(), "")
        self.assertEqual(settings.get_cloud_port(), 18443)

    def test_blank_instance_paths_are_none(self) -> None:
        for fn in (settings.get_thesis_dir, settings.get_worker_root, settings.get_sandbox_dir,
                   settings.get_ssh_key_path, settings.get_proxy_client_exe, settings.get_uu_exe):
            self.assertIsNone(fn(), fn.__name__)

    def test_proxy_client_setting_reads_existing_config(self) -> None:
        old_name = "v" "pn"
        cfg = self.tmp / "tools.toml"
        cfg.write_text(f'[tools]\n{old_name}_exe = "old-client.exe"\n', encoding="utf-8")
        self.assertEqual(settings.get_proxy_client_exe(config_file=cfg), Path("old-client.exe"))

        env_key = f"JARVIS_{old_name.upper()}_EXE"
        env = self.tmp / "tools.env"
        env.write_text(f"{env_key}=configured-client.exe\n", encoding="utf-8")
        previous_getter = getattr(settings, f"get_{old_name}_exe")
        self.assertEqual(previous_getter(env_file=env, config_file=cfg), Path("configured-client.exe"))

        os.environ["JARVIS_PROXY_CLIENT_EXE"] = "local-client.exe"
        self.assertEqual(settings.get_proxy_client_exe(env_file=env, config_file=cfg), Path("local-client.exe"))

    def test_env_file_does_not_pollute_os_environ(self) -> None:
        env = self.tmp / "custom.env"
        env.write_text(
            "JARVIS_CLOUD_HOST=env.example.com\n"
            "export JARVIS_THESIS_DIR='thesis_dir_x'\n"
            "JARVIS_PROXY_URL=http://127.0.0.1:7890\n",
            encoding="utf-8",
        )
        before = dict(os.environ)
        self.assertEqual(settings.get_cloud_host(env_file=env), "env.example.com")
        self.assertEqual(settings.get_thesis_dir(env_file=env), Path("thesis_dir_x"))
        self.assertEqual(settings.get_proxy_url(env_file=env), "http://127.0.0.1:7890")
        self.assertEqual(dict(os.environ), before)
        for k in ("JARVIS_CLOUD_HOST", "JARVIS_THESIS_DIR", "JARVIS_PROXY_URL"):
            self.assertNotIn(k, os.environ)

    def test_data_dir_dotenv_refreshes_desktop_settings(self) -> None:
        (self.blank / ".env").write_text("JARVIS_CLOUD_HOST=dotenv.example.com\n", encoding="utf-8")
        self.assertEqual(settings.get_cloud_host(), "dotenv.example.com")
        self.assertEqual(os.environ["JARVIS_CLOUD_HOST"], "dotenv.example.com")

    def test_priority_environ_over_dotenv_over_toml(self) -> None:
        env = self.tmp / "p.env"
        cfg = self.tmp / "p.toml"
        env.write_text("JARVIS_CLOUD_HOST=env.example.com\n", encoding="utf-8")
        cfg.write_text('[cloud]\nhost = "toml.example.com"\n', encoding="utf-8")
        kw = {"env_file": env, "config_file": cfg}

        self.assertEqual(settings.get_cloud_host(**kw), "env.example.com")

        env.write_text("# nothing here\n", encoding="utf-8")
        self.assertEqual(settings.get_cloud_host(**kw), "toml.example.com")

        env.write_text("JARVIS_CLOUD_HOST=env.example.com\n", encoding="utf-8")
        os.environ["JARVIS_CLOUD_HOST"] = "environ.example.com"
        self.assertEqual(settings.get_cloud_host(**kw), "environ.example.com")

        os.environ["JARVIS_CLOUD_HOST"] = ""
        self.assertEqual(settings.get_cloud_host(**kw), "", "an explicitly empty environ value still wins")

    def test_toml_only_and_derived_urls(self) -> None:
        cfg = self.tmp / "c.toml"
        cfg.write_text('[cloud]\nhost = "cloud.example.com"\nport = "18443"\n'
                       '[worker]\npublic_base_url = "https://pub.example.com/"\n', encoding="utf-8")
        kw = {"env_file": self.tmp / "none.env", "config_file": cfg}
        self.assertEqual(settings.get_cloud_base_url(**kw), "http://cloud.example.com:18443")
        self.assertEqual(settings.get_portal_url(**kw), "https://pub.example.com/check")
        os.environ["JARVIS_CLOUD_SCHEME"] = "https"
        os.environ["JARVIS_CLOUD_PORT"] = "443"
        self.assertEqual(settings.get_cloud_base_url(**kw), "https://cloud.example.com")
        os.environ["JARVIS_CLOUD_BASE_URL"] = "https://explicit.example.com/"
        self.assertEqual(settings.get_cloud_base_url(**kw), "https://explicit.example.com")

    def test_ssh_key_name_resolves_under_home(self) -> None:
        os.environ["JARVIS_SSH_KEY_NAME"] = "demo_key"
        self.assertEqual(settings.get_ssh_key_path(), Path.home() / ".ssh" / "demo_key")


# ---------------------------------------------------------------------------
# core.bootstrap + templates
# ---------------------------------------------------------------------------
class BootstrapTests(EnvIsolatedCase):
    REQUIRED = (
        "dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "memory/profile.md", "memory/rules.md",
        "memory/vault/INDEX.md", "memory/persona_model.md", "memory/inbox.md", "config.toml",
        ".jarvis_lang", ".initialized",
    )

    def test_template_sets_are_aligned(self) -> None:
        sets = {}
        for lang in LANGS:
            base = ROOT_DIR / "templates" / lang
            sets[lang] = {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}
            self.assertTrue(sets[lang], lang)
        self.assertEqual(sets["zh-CN"], sets["en"])

    def test_bilingual_initialization_complete_and_within_budget(self) -> None:
        for lang in LANGS:
            with self.subTest(lang=lang):
                target = self.tmp / f"inst_{lang}"
                self.assertEqual(bootstrap.ensure_instance_initialized(target, lang), target.resolve())
                for rel in self.REQUIRED:
                    self.assertTrue((target / rel).is_file(), rel)
                for d in ("memory/drawers", "logs/blackbox", "memory/vault"):
                    self.assertTrue((target / d).is_dir(), d)
                self.assertEqual((target / ".jarvis_lang").read_text(encoding="utf-8").strip(), lang)
                tomllib.loads((target / "config.toml").read_text(encoding="utf-8"))

                today = _lines(target / "dashboard" / "TODAY.md")
                core = _lines(target / "memory" / "profile.md") + _lines(target / "memory" / "rules.md")
                index = _lines(target / "memory" / "vault" / "INDEX.md")
                self.assertLessEqual(today, 100)
                self.assertLessEqual(core, 120)
                self.assertLessEqual(index, 25)
                self.assertLessEqual(today + core + index, 245)

    def test_language_follows_jarvis_lang_env(self) -> None:
        os.environ["JARVIS_LANG"] = "en-US"
        target = bootstrap.ensure_instance_initialized(self.tmp / "env_lang")
        self.assertEqual((target / ".jarvis_lang").read_text(encoding="utf-8").strip(), "en")
        self.assertFalse(_CJK_RE.search((target / "memory" / "rules.md").read_text(encoding="utf-8")))

    def test_second_call_is_idempotent_and_never_overwrites(self) -> None:
        target = bootstrap.ensure_instance_initialized(self.tmp / "idem", "zh-CN")
        edits = {
            "memory/profile.md": "# my custom profile\n",
            "dashboard/TODAY.md": "# my custom today\n- [ ] keep me\n",
            "memory/inbox.md": "pending item\n",
            "config.toml": 'lang = "zh-CN"\n# edited\n',
        }
        for rel, txt in edits.items():
            (target / rel).write_text(txt, encoding="utf-8")
        (target / "memory" / "rules.md").unlink()  # missing files are regenerated, existing ones untouched
        bootstrap.ensure_instance_initialized(target, "en")
        for rel, txt in edits.items():
            self.assertEqual((target / rel).read_text(encoding="utf-8"), txt, rel)
        self.assertTrue((target / "memory" / "rules.md").is_file())
        self.assertEqual((target / ".jarvis_lang").read_text(encoding="utf-8").strip(), "zh-CN")


# ---------------------------------------------------------------------------
# core.i18n + locales
# ---------------------------------------------------------------------------
class I18nTests(EnvIsolatedCase):
    def _load(self, lang: str, name: str) -> dict:
        return tomllib.loads((ROOT_DIR / "locales" / lang / name).read_text(encoding="utf-8"))

    def test_ui_toml_keys_fully_aligned(self) -> None:
        zh = _flatten(self._load("zh-CN", "ui.toml"))
        en = _flatten(self._load("en", "ui.toml"))
        self.assertEqual(set(zh) - set(en), set(), "keys missing in en")
        self.assertEqual(set(en) - set(zh), set(), "keys missing in zh-CN")
        for k in zh:
            self.assertTrue(str(zh[k]).strip() and str(en[k]).strip(), k)
            self.assertEqual(set(_PLACEHOLDER_RE.findall(str(zh[k]))),
                             set(_PLACEHOLDER_RE.findall(str(en[k]))), f"placeholder mismatch: {k}")

    def test_prompt_keys_aligned(self) -> None:
        zh = _flatten(self._load("zh-CN", "prompts.toml"))
        en = _flatten(self._load("en", "prompts.toml"))
        self.assertEqual(set(zh), set(en))
        self.assertTrue(all(isinstance(v, str) and v.strip() for v in en.values()))

    def test_english_persona_describes_a_candid_peer(self) -> None:
        en = _flatten(self._load("en", "prompts.toml"))
        style = str(en["cold_start_style"])
        self.assertIn("{owner_title}", style)
        self.assertIn("as a peer", style)
        self.assertIn("name risks directly", style)
        banned = ("awesome!", "i'd be happy to help", "sure thing", "great question", "absolutely!",
                  "no problem!", "oops", "hey there")
        for key, val in en.items():
            low = str(val).lower()
            self.assertFalse(_CJK_RE.search(low), f"CJK leaked into en prompt: {key}")
            self.assertNotIn("!", low, key)
            for phrase in banned:
                self.assertIsNone(re.search(r"\b" + re.escape(phrase), low), f"{key}: {phrase}")

    def test_english_ui_has_no_cjk_or_exclamations(self) -> None:
        en = _flatten(self._load("en", "ui.toml"))
        for key, val in en.items():
            if key.endswith("lang_toggle"):
                continue  # the language-toggle label is intentionally in the other language
            self.assertFalse(_CJK_RE.search(str(val)), key)
            self.assertNotIn("!", str(val), key)

    def test_set_lang_get_lang_roundtrip(self) -> None:
        data = bootstrap.ensure_instance_initialized(self.tmp / "i18n", "zh-CN")
        os.environ["JARVIS_DATA_DIR"] = str(data)
        self.assertEqual(i18n.get_lang(), "zh-CN")
        self.assertEqual(i18n.set_lang("en"), "en")
        self.assertEqual(i18n.get_lang(), "en")
        self.assertRegex((data / "config.toml").read_text(encoding="utf-8"), r'(?m)^lang = "en"$')
        self.assertEqual(i18n.set_lang("en-GB", data), "en")
        self.assertEqual(i18n.set_lang("fr", data), "zh-CN", "unsupported languages fall back to zh-CN")
        self.assertEqual(i18n.get_lang(data), "zh-CN")

    def test_env_overrides_persisted_language(self) -> None:
        data = bootstrap.ensure_instance_initialized(self.tmp / "i18n_env", "zh-CN")
        os.environ["JARVIS_DATA_DIR"] = str(data)
        os.environ["JARVIS_LANG"] = "en"
        self.assertEqual(i18n.get_lang(), "en")
        self.assertEqual(i18n.t("cockpit.topbar.refresh"), "Refresh")
        os.environ["JARVIS_LANG"] = "zh-CN"
        self.assertEqual(i18n.t("cockpit.topbar.refresh"), self._load("zh-CN", "ui.toml")["cockpit"]["topbar"]["refresh"])

    def test_t_switching_and_fallbacks(self) -> None:
        zh = self._load("zh-CN", "ui.toml")["cockpit"]["topbar"]["refresh"]
        self.assertEqual(i18n.t("cockpit.topbar.refresh", "en"), "Refresh")
        self.assertEqual(i18n.t("cockpit.topbar.refresh", "zh-CN"), zh)
        self.assertEqual(i18n.t("no.such.key", "en"), "no.such.key")
        with mock.patch.object(i18n, "_load", side_effect=lambda lang, name: {} if lang == "en" else self._load(lang, name)):
            self.assertEqual(i18n.t("cockpit.topbar.refresh", "en"), zh, "missing en key falls back to zh-CN")
        with mock.patch.object(i18n, "_load", return_value={"x": {"y": "Hello {name}"}}):
            self.assertEqual(i18n.t("x.y", "en", name="Sir"), "Hello Sir")
            self.assertEqual(i18n.t("x.y", "en"), "Hello {name}")
            self.assertEqual(i18n.t("x.y", "en", other="z"), "Hello {name}")

    def test_get_persona_prompt_switching_and_fallbacks(self) -> None:
        en = i18n.get_persona_prompt("cold_start_style", "en")
        zh = i18n.get_persona_prompt("cold_start_style", "zh-CN")
        self.assertTrue(en and zh)
        self.assertNotEqual(en, zh)
        self.assertTrue(_CJK_RE.search(zh))
        self.assertFalse(_CJK_RE.search(en))
        self.assertEqual(i18n.get_persona_prompt("no_such_prompt", "en"), "")
        os.environ["JARVIS_LANG"] = "en"
        self.assertEqual(i18n.get_persona_prompt("cold_start_style"), en)
        with mock.patch.object(i18n, "_load", side_effect=lambda lang, name: {} if lang == "en" else self._load(lang, name)):
            self.assertEqual(i18n.get_persona_prompt("cold_start_style", "en"), zh, "fallback to zh-CN")
        with mock.patch.object(i18n, "_load", return_value={"p": "Good day, {who}."}):
            self.assertEqual(i18n.get_persona_prompt("p", "en", who="Sir"), "Good day, Sir.")


# ---------------------------------------------------------------------------
# AGENTS.md + app.config.build_cold_start_sections
# ---------------------------------------------------------------------------
class AgentsAndColdStartTests(EnvIsolatedCase):
    def test_agents_md_has_no_private_paths_or_identifiers(self) -> None:
        text = (ROOT_DIR / "AGENTS.md").read_text(encoding="utf-8")
        for n, line in enumerate(text.splitlines(), 1):
            self.assertEqual(privacy_scan._scan_line(line, set(), []), [], f"AGENTS.md:{n}")
        low = text.lower()
        for tok in ("d:" + _BS + "c" + "gn", "users" + _BS + "c" + "gn", "d:/c" + "gn"):
            self.assertNotIn(tok, low)

    def _make_root(self, with_local: str | None) -> Path:
        root = self.tmp / "fake_root"
        root.mkdir(exist_ok=True)
        (root / "AGENTS.md").write_text("# Charter\nRule one.\n", encoding="utf-8")
        if with_local is not None:
            (root / "AGENTS.local.md").write_text(with_local, encoding="utf-8")
        return root

    def test_local_rules_are_overlaid_and_deduplicated(self) -> None:
        import app.config as cfg

        root = self._make_root("LOCAL-RULE-ALPHA\n")
        data = bootstrap.ensure_instance_initialized(root, "zh-CN")  # data dir == root -> same local file twice
        os.environ["JARVIS_DATA_DIR"] = str(data)
        with mock.patch.object(cfg, "ROOT_DIR", root):
            static, semi = cfg.build_cold_start_sections()
        self.assertIn("Rule one.", static)
        self.assertEqual(static.count("--- AGENTS.local.md ---"), 1)
        self.assertEqual(static.count("LOCAL-RULE-ALPHA"), 1)
        self.assertTrue(static.index("--- AGENTS.md ---") < static.index("--- AGENTS.local.md ---"))
        self.assertIn("memory/profile.md", semi)

    def test_distinct_instance_local_rules_both_applied(self) -> None:
        import app.config as cfg

        root = self._make_root("LOCAL-RULE-ALPHA\n")
        data = bootstrap.ensure_instance_initialized(self.tmp / "inst", "zh-CN")
        (data / "AGENTS.local.md").write_text("LOCAL-RULE-BETA\n", encoding="utf-8")
        os.environ["JARVIS_DATA_DIR"] = str(data)
        with mock.patch.object(cfg, "ROOT_DIR", root):
            static, _ = cfg.build_cold_start_sections()
        self.assertEqual(static.count("--- AGENTS.local.md ---"), 2)
        self.assertEqual(static.count("LOCAL-RULE-ALPHA"), 1)
        self.assertEqual(static.count("LOCAL-RULE-BETA"), 1)

    def test_no_local_file_is_fine_and_include_agents_false(self) -> None:
        import app.config as cfg

        root = self._make_root(None)
        data = bootstrap.ensure_instance_initialized(self.tmp / "inst", "zh-CN")
        os.environ["JARVIS_DATA_DIR"] = str(data)
        with mock.patch.object(cfg, "ROOT_DIR", root):
            static, _ = cfg.build_cold_start_sections()
            self.assertNotIn("AGENTS.local.md", static)
            static2, _ = cfg.build_cold_start_sections(include_agents=False)
            self.assertNotIn("--- AGENTS.md ---", static2)

    def test_language_switch_in_cold_start(self) -> None:
        import app.config as cfg

        root = self._make_root(None)
        data = bootstrap.ensure_instance_initialized(self.tmp / "inst", "zh-CN")
        os.environ["JARVIS_DATA_DIR"] = str(data)
        with mock.patch.object(cfg, "ROOT_DIR", root):
            os.environ["JARVIS_LANG"] = "en"
            en_static, _ = cfg.build_cold_start_sections()
            os.environ["JARVIS_LANG"] = "zh-CN"
            zh_static, _ = cfg.build_cold_start_sections()
        self.assertIn(i18n.get_persona_prompt("cold_start_header", "en"), en_static)
        self.assertIn("favor evidence over agreement", en_static)
        self.assertNotIn("运行态人格", en_static)
        self.assertIn("运行态人格", zh_static)
        self.assertNotEqual(en_static, zh_static)


# ---------------------------------------------------------------------------
# Dynamic JARVIS_DATA_DIR: every component reads/writes the temp instance only
# ---------------------------------------------------------------------------
class DynamicDataDirTests(EnvIsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.inst = bootstrap.ensure_instance_initialized(self.tmp / "inst", "zh-CN")
        os.environ["JARVIS_DATA_DIR"] = str(self.inst)
        self._watch = [ROOT_DIR / "memory" / "profile.md", ROOT_DIR / "memory" / "rules.md",
                       ROOT_DIR / "dashboard" / "TODAY.md"]
        self._before = {p: _stat_sig(p) for p in self._watch}
        self._root_instance_existed = (ROOT_DIR / "instance").exists()

    def tearDown(self) -> None:
        # Zero pollution of the main repo
        for p in self._watch:
            self.assertEqual(_stat_sig(p), self._before[p], f"main repo file touched: {p.name}")
        self.assertEqual((ROOT_DIR / "instance").exists(), self._root_instance_existed)

    def test_memory_guard(self) -> None:
        engine = MemoryTreeEngine()
        self.addCleanup(engine.close)
        (self.inst / "dashboard" / "TODAY.md").write_text(
            "# TODAY\n\n## Deadlines\n- [x] finished task\n- [ ] open task\n", encoding="utf-8")
        res = memory_guard.run_memory_guard(sweep_done_today=True, tree_engine=engine)
        self.assertIsInstance(res, dict)
        self.assertEqual(res["alerts"], [])
        today = (self.inst / "dashboard" / "TODAY.md").read_text(encoding="utf-8")
        self.assertNotIn("finished task", today)
        self.assertIn("open task", today)
        self.assertLessEqual(_lines(self.inst / "memory" / "vault" / "INDEX.md"), 25)
        self.assertEqual(memory_guard._today_file(), self.inst / "dashboard" / "TODAY.md")
        self.assertLessEqual(res["cold_start_lines"], 245)

    def test_memory_guard_default_engine_path(self) -> None:
        res = memory_guard.run_memory_guard(sweep_done_today=False)
        self.assertEqual(res["alerts"], [])

    def test_memory_index(self) -> None:
        card = self.inst / "memory" / "vault" / "travel.md"
        card.write_text("# Travel\nBooked quokkaflight ticket for spring.\n", encoding="utf-8")
        stats = memory_index.sync_index(force=True)
        self.assertIsInstance(stats, dict)
        self.assertTrue((self.inst / "memory" / ".memory_fts.db").is_file())
        hits = memory_index.search_memory("quokkaflight")
        self.assertTrue(any(h[0] == "travel.md" for h in hits), hits)

    def test_blackbox_trim_and_append(self) -> None:
        bb = self.inst / "logs" / "blackbox"
        out = blackbox_trim.append_blackbox("phase-a probe", "- detail: ok")
        self.assertEqual(out.parent, bb)
        self.assertIn("phase-a probe", out.read_text(encoding="utf-8"))
        self.assertIsInstance(blackbox_trim.trim_blackbox(), dict)

    def test_context_ledger(self) -> None:
        ledger = ContextLedger()
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.db_path, self.inst / "memory" / "context_ledger.db")
        seq, uid = ledger.append_turn(origin="desktop", channel="desktop", engine="test", model="m",
                                      user_text="hello", assistant_text="good day, Sir")
        self.assertEqual(seq, ledger.latest_seq())
        self.assertTrue(uid)
        self.assertTrue(ledger.db_path.is_file())

    def test_memory_tree_engine(self) -> None:
        engine = MemoryTreeEngine()
        self.addCleanup(engine.close)
        self.assertEqual(engine.db_path, self.inst / "memory" / "memory_tree.db")
        self.assertEqual(engine.drawers_dir, self.inst / "memory" / "drawers")
        rec = engine.record_entry("finance", "coffee beans", event_date="2026-12-01", amount=30)
        self.assertIsInstance(rec, dict)
        self.assertTrue(engine.list_drawers())
        res = engine.query_drawer("coffee", drawer="finance")
        self.assertIsInstance(res, dict)
        self.assertTrue(any(self.inst in p.parents for p in engine.drawers_dir.rglob("*") if p.is_file()))

    def test_wake_sentinel_skips_unconfigured_proxy_client(self) -> None:
        launched: list = []
        res = wake_sentinel.execute_wake_full(
            port_check_fn=lambda host, port, timeout=0.4: True,
            proc_check_fn=lambda name: False,
            popen_fn=lambda cmd, cwd=None: launched.append(cmd),
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["steps"][settings.LEGACY_PROXY_NAME], "skipped_unconfigured")
        self.assertEqual(launched, [])

    def test_pc_ctl_proxy_client_unconfigured(self) -> None:
        with mock.patch.object(pc_ctl, "_is_port_open", return_value=False):
            st = pc_ctl.proxy_control("status")
        self.assertIs(st["configured"], False)
        self.assertFalse(st[f"{settings.LEGACY_PROXY_NAME}_client_running"])
        off = pc_ctl.proxy_control("on")
        self.assertIs(off["ok"], False)

    def test_heartbeat_dynamic_resolution(self) -> None:
        today_file = self.inst / "dashboard" / "TODAY.md"
        self.assertEqual(heartbeat._today_file(), today_file)
        self.assertEqual(heartbeat._life_vault(), self.inst / "memory" / "vault" / "life.md")
        self.assertEqual(heartbeat._finance_vault(), self.inst / "memory" / "vault" / "finance.md")
        self.assertEqual([p for _, p in heartbeat._tracked_files()][0], today_file)

        today_file.write_text("# TODAY\n\n## 近期待办\n1. [ ] 提交 alpha draft 2026-12-05 [tier:hard]\n",
                              encoding="utf-8")
        alerts = heartbeat.scan_smart_deadlines(today=date(2026, 12, 3))
        self.assertEqual([a.due_date for a in alerts], [date(2026, 12, 5)])

        # switching JARVIS_DATA_DIR in-process is honoured immediately
        other = bootstrap.ensure_instance_initialized(self.tmp / "inst2", "zh-CN")
        (other / "dashboard" / "TODAY.md").write_text(
            "# TODAY\n\n## 近期待办\n1. [ ] 提交 beta draft 2026-12-04 [tier:hard]\n", encoding="utf-8")
        os.environ["JARVIS_DATA_DIR"] = str(other)
        self.assertEqual(heartbeat._today_file(), other / "dashboard" / "TODAY.md")
        alerts = heartbeat.scan_smart_deadlines(today=date(2026, 12, 3))
        self.assertEqual([a.due_date for a in alerts], [date(2026, 12, 4)])
        os.environ["JARVIS_DATA_DIR"] = str(self.inst)

        # unittest.mock.patch of module attributes also wins
        patched = self.tmp / "patched_today.md"
        patched.write_text("## 近期待办\n1. [ ] 提交 gamma draft 2026-12-06 [tier:hard]\n", encoding="utf-8")
        with mock.patch.object(heartbeat, "TODAY_FILE", patched):
            self.assertEqual(heartbeat._today_file(), patched)
            alerts = heartbeat.scan_smart_deadlines(today=date(2026, 12, 3))
            self.assertEqual([a.due_date for a in alerts], [date(2026, 12, 6)])
        with mock.patch.object(heartbeat, "LIFE_VAULT", self.tmp / "life_patched.md"):
            self.assertEqual(heartbeat._life_vault(), self.tmp / "life_patched.md")
            self.assertEqual(heartbeat._tracked_files()[1][1], self.tmp / "life_patched.md")

    def test_heartbeat_add_todo_writes_temp_instance(self) -> None:
        handwritten = self.inst / "dashboard" / "TODAY.md"
        before = handwritten.read_bytes()
        added = heartbeat._add_todo_item("ship the quarterly report", due="2026-12-20", tier="soft")
        self.assertIn("2026-12-20", added)
        text = (self.inst / "dashboard" / "todos.md").read_text(encoding="utf-8")
        self.assertIn("ship the quarterly report", text)
        self.assertEqual(handwritten.read_bytes(), before)
        self.assertIn("ship the quarterly report", heartbeat.build_morning_brief(date(2026, 12, 20)))
        self.assertTrue(any((self.inst / "logs" / "blackbox").glob("*.md")))


# ---------------------------------------------------------------------------
# Launch scripts
# ---------------------------------------------------------------------------
class LaunchScriptTests(unittest.TestCase):
    def _scripts(self) -> list[Path]:
        found = [
            ROOT_DIR / "launchers/setup.bat",
            ROOT_DIR / "app" / "start_jarvis.vbs",
            ROOT_DIR / "app" / "start_sentinel.vbs",
            ROOT_DIR / "app" / "wake_jarvis.vbs",
            ROOT_DIR / "worker" / "start_worker.vbs",
            ROOT_DIR / "launchers/hud.vbs",
            ROOT_DIR / "launchers/overview.vbs",
        ]
        return found

    def test_launch_scripts_exist(self) -> None:
        for p in self._scripts():
            self.assertTrue(p.is_file(), p)

    def test_pure_ascii_and_no_hardcoded_drive(self) -> None:
        drive_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]")
        for p in self._scripts():
            raw = p.read_bytes()
            self.assertTrue(all(b < 128 for b in raw), f"non-ASCII bytes in {p.name}")
            text = raw.decode("ascii")
            self.assertIsNone(drive_re.search(text), f"hard-coded drive letter in {p.name}")
            self.assertNotIn("c" + "gn", text.lower())


# ---------------------------------------------------------------------------
# privacy_scan + export_public_repo
# ---------------------------------------------------------------------------
class PrivacyAndExportTests(unittest.TestCase):
    def test_scan_rules_catch_constructed_tokens(self) -> None:
        ip = "192.0.2.41"
        sample_path = "D:" + _BS + "sample-account" + _BS
        cases = {
            "author_ip": f"host = {ip}",
            "personal_path": sample_path + "notes",
            "public_ip_url": "see http://" + ".".join(("8", "130", "5", "9")) + "/x",
            "email": "mail boss" + "@" + "gmail" + ".com",
            "phone": "call 138" + "00138000 now",
            "secret": "key " + "sk" + "-" + "A" * 24,
        }
        for rule, line in cases.items():
            with self.subTest(rule=rule):
                hits = privacy_scan._scan_line(line, {ip}, [sample_path.lower()])
                self.assertIn(rule, {r for r, _ in hits})
        self.assertEqual(privacy_scan._scan_line(
            "plain text, see http://127.0.0.1:8080 and a@example.com", {ip}, [sample_path.lower()]
        ), [])

    def test_public_files_have_no_blocking_findings(self) -> None:
        with _tmpdir() as td:
            exported = export_public_repo.export_public_repo(Path(td) / "public", strict_scan=True)
            self.assertTrue(exported["ok"], exported)
            self.assertEqual(exported["privacy_scan"]["blocking_findings"], [])
            self.assertEqual(exported["privacy_scan"]["deferred_warnings"], [])

    def test_export_clean_overwrite_and_readme(self) -> None:
        with _tmpdir() as td:
            target = Path(td) / "public"
            rep = export_public_repo.export_public_repo(target)
            self.assertTrue(rep["ok"], rep["privacy_scan"]["blocking_findings"][:10])
            self.assertEqual(rep["privacy_scan"]["blocking_findings"], [])
            self.assertGreater(rep["files_copied"], 20)

            readme = (target / "README.md").read_text(encoding="utf-8")
            self.assertIn("## English", readme)
            self.assertIn("## 简体中文", readme)
            for rel in ("AGENTS.md", "templates/.env.example", "core/paths.py", "templates/en/config.toml",
                        "templates/zh-CN/config.toml", "locales/en/ui.toml", "locales/zh-CN/ui.toml",
                        "scripts/export_public_repo.py", "app/test_phase_a_foundation.py"):
                self.assertTrue((target / rel).is_file(), rel)

            # every private artifact is stripped
            rels = {p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()}
            for rel in rels:
                parts = rel.split("/")
                self.assertFalse({"memory", "logs", "instance", "workspace", "__pycache__", ".attachments"}
                                 & set(parts[:-1]), rel)
                self.assertFalse(parts[-1] == ".env" or (parts[-1].startswith(".env.") and parts[-1] != ".env.example"), rel)
                self.assertNotEqual(parts[-1], "AGENTS.local.md", rel)
                self.assertFalse(rel.lower().endswith((".bin", ".db", ".pyc", ".log", ".tmp", ".sqlite3")), rel)
            for rel in ("dashboard/TODAY.md", "dashboard/HEARTBEAT.md", "app/.brain_config.json",
                        "app/.model_catalog.json", "app/.cockpit_auth.json", "app/.eq_state.json"):
                self.assertNotIn(rel, rels)

            # independent re-scan of the exported tree
            self.assertTrue(privacy_scan.run_privacy_scan(target)["ok"])

            # non-empty target without overwrite is refused
            refused = export_public_repo.export_public_repo(target)
            self.assertFalse(refused["ok"])
            self.assertIn("error", refused)

            # overwrite cleans stale residue but preserves .git
            (target / "stale_dir" / "deep").mkdir(parents=True)
            (target / "stale_dir" / "deep" / "old.txt").write_text("old", encoding="utf-8")
            (target / "stale_file.txt").write_text("old", encoding="utf-8")
            (target / "core" / "obsolete_module.py").write_text("x = 1\n", encoding="utf-8")
            (target / ".git").mkdir()
            (target / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            rep2 = export_public_repo.export_public_repo(target, overwrite=True)
            self.assertTrue(rep2["ok"])
            self.assertFalse((target / "stale_dir").exists())
            self.assertFalse((target / "stale_file.txt").exists())
            self.assertFalse((target / "core" / "obsolete_module.py").exists())
            self.assertEqual((target / ".git" / "HEAD").read_text(encoding="utf-8"), "ref: refs/heads/main\n")
            rels2 = {p.relative_to(target).as_posix() for p in target.rglob("*")
                     if p.is_file() and not p.relative_to(target).as_posix().startswith(".git/")}
            self.assertEqual(rels2, rels)

    def test_export_refuses_same_target_as_source(self) -> None:
        rep = export_public_repo.export_public_repo(ROOT_DIR, overwrite=True)
        self.assertFalse(rep["ok"])


if __name__ == "__main__":
    unittest.main()
