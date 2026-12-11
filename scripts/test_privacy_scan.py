"""Unit tests for privacy_scan and export_public_repo (temp dirs only)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import export_public_repo as exp  # noqa: E402
import privacy_scan as ps  # noqa: E402

BS = chr(92)
SAMPLE_IP = "93.184." + "216.34"
SAMPLE_PATH = "C:" + BS + "Users" + BS + "alice_dev" + BS + "secret"
V_STORE = "voucher" + "_store"
P_PRE = "paper" + "_precheck"
SAMPLE_RULES = {
    "author_ips": [SAMPLE_IP],
    "path_tokens": [SAMPLE_PATH],
    "strict_terms": ["internal_codename", V_STORE],
    "strict_words": ["privtag"],
}


def _w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class IsolatedRuleTests(unittest.TestCase):
    def setUp(self):
        self.rules_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for scanner in (ps, sys.modules[exp.run_privacy_scan.__module__]):
            self.enterContext(patch.object(scanner, "ROOT_DIR", self.rules_dir))


class PrivacyScanTests(IsolatedRuleTests):
    def test_self_scan_clean(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for n in ("privacy_scan.py", "export_public_repo.py", "test_privacy_scan.py"):
                _w(root, "scripts/" + n, (Path(__file__).parent / n).read_text(encoding="utf-8"))
            rep = ps.run_privacy_scan(root, strict=True)
            self.assertEqual(rep["blocking_findings"], [], rep)

    def test_detects_violations(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _w(root, "core/a.py", f'URL = "http://{SAMPLE_IP}:1/x"\nP = r"{SAMPLE_PATH}"\n')
            _w(root, "core/b.py", 'X = "http://8.8.' + '4.4/a"\nY = "http://127.0.0.1/a"\nM = "bob@' + 'example.net"\n')
            _w(root, "core/c.py", 'T = "sk' + '-' + 'A' * 24 + '"\nN = "138' + '00138000"\nF = "sk-test-' + 'A' * 24 + '"\n')
            rep = ps.run_privacy_scan(root, extra_rules=SAMPLE_RULES)
            rules = {f["rule"] for f in rep["blocking_findings"]}
            self.assertTrue({"author_ip", "personal_path", "public_ip_url", "email", "secret", "phone"} <= rules)
            self.assertFalse(any(f["match"] == "127.0.0.1" for f in rep["blocking_findings"]))
            self.assertEqual(rep["rc"], 1)

    def test_excludes_and_env_example(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _w(root, ".env", SAMPLE_IP)
            _w(root, "memory/p.md", SAMPLE_IP)
            _w(root, "AGENTS.local.md", SAMPLE_PATH)
            _w(root, "instance/x.md", SAMPLE_IP)
            self.assertTrue(ps.run_privacy_scan(root, extra_rules=SAMPLE_RULES)["ok"])
            _w(root, ".env.example", "HOST=" + SAMPLE_IP)
            self.assertFalse(ps.run_privacy_scan(root, extra_rules=SAMPLE_RULES)["ok"])

    def test_deferred_vs_strict(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _w(root, "app/router.py", SAMPLE_IP)
            lax = ps.run_privacy_scan(root, extra_rules=SAMPLE_RULES)
            self.assertTrue(lax["ok"])
            self.assertEqual(len(lax["deferred_warnings"]), 1)
            self.assertFalse(ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["ok"])

    def test_strict_business_and_identity_terms(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for term in SAMPLE_RULES["strict_terms"]:
                with self.subTest(term=term):
                    _w(root, "public.md", "prefix_" + term.swapcase() + "_suffix")
                    self.assertTrue(ps.run_privacy_scan(root, extra_rules=SAMPLE_RULES)["ok"])
                    hits = ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["blocking_findings"]
                    self.assertEqual([hit["rule"] for hit in hits], ["private_name"])
            _w(root, "public.md", "")
            _w(root, V_STORE + ".md", "")
            self.assertFalse(ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["ok"])

    def test_allowed_emails(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            _w(root, "a.md", "a@example.com noreply@github.com x@users.noreply.github.com")
            self.assertTrue(ps.run_privacy_scan(root)["ok"])
            _w(root, "a.md", "project-team@" + "example.net")
            self.assertEqual(ps.run_privacy_scan(root)["blocking_findings"][0]["rule"], "email")

    def test_strict_whole_words_and_scanner_exception(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for term in SAMPLE_RULES["strict_words"]:
                _w(root, "public.md", "prefix_" + term + "_suffix")
                self.assertTrue(ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["ok"])
                _w(root, "public.md", "[" + term.upper() + "]")
                self.assertFalse(ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["ok"])
            _w(root, "public.md", "")
            _w(root, "scripts/privacy_scan.py", V_STORE + "\n" + SAMPLE_IP)
            hits = ps.run_privacy_scan(root, strict=True, extra_rules=SAMPLE_RULES)["blocking_findings"]
            self.assertEqual([hit["rule"] for hit in hits], ["author_ip"])


class ExportTests(IsolatedRuleTests):
    def test_export_excludes_private(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "out"
            _w(src, "core/m.py", "x = 1\n")
            _w(src, "core/__pycache__/m.pyc", "z")
            _w(src, "memory/profile.md", "private")
            _w(src, "memory/.env", "SECRET=1")
            _w(src, ".env", "SECRET=1")
            _w(src, "templates/.env.example", "A=\n")
            _w(src, "AGENTS.md", "# rules\n")
            _w(src, "AGENTS.local.md", "local")
            _w(src, "dashboard/TODAY.md", "private")
            _w(src, "app/.brain_config.json", "{}")
            _w(src, "app/voice_aliases_private.py", "BRAND_ALIASES = {}\n")
            _w(src, "app/x.log", "log")
            _w(src, "instance/a.md", "i")
            rep = exp.export_public_repo(dst, source_dir=src)
            self.assertTrue(rep["ok"], rep)
            for rel in ("core/m.py", "templates/.env.example", "AGENTS.md", "README.md"):
                self.assertTrue((dst / rel).is_file(), rel)
            for rel in ("memory", ".env", "AGENTS.local.md", "dashboard", "instance",
                        "app/.brain_config.json", "app/voice_aliases_private.py", "app/x.log", "core/__pycache__"):
                self.assertFalse((dst / rel).exists(), rel)
            readme = (dst / "README.md").read_text(encoding="utf-8")
            self.assertIn("English", readme)
            self.assertIn("简体中文", readme)
            for section in readme.split("\n---\n"):
                for fragment in ("(worker/)", "worker/pipelines/custom_template.py", "Apache-2.0"):
                    self.assertIn(fragment, section)
            license_text = (dst / "LICENSE").read_text(encoding="utf-8")
            self.assertIn("END OF TERMS AND CONDITIONS", license_text)
            self.assertIn("Copyright 2026 mashionys", license_text)
            self.assertNotIn("[yyyy]", license_text)

    def test_prunes_business_paths_before_inspection(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "out"
            private = [p if Path(p).suffix else p + "/SKILL.md" for p in exp.BUSINESS_EXCLUSIONS]
            private.append("orders/README.md")
            for rel in private:
                _w(src, rel, "internal")
            _w(src, "worker/daemon.py", "# public")
            with patch.object(exp, "is_link", wraps=exp.is_link) as top, patch.object(
                sys.modules[exp.public_files.__module__],
                "is_link", wraps=exp.is_link,
            ) as nested:
                self.assertTrue(exp.export_public_repo(dst, source_dir=src, strict_scan=True)["ok"])
            inspected = {call.args[0] for call in top.call_args_list + nested.call_args_list}
            for rel in private:
                self.assertNotIn(src / rel, inspected)
                self.assertFalse((dst / rel).exists())
            self.assertTrue((dst / "worker/daemon.py").exists())
            self.assertTrue(all(line.startswith("#") for line in
                                (dst / exp.EXCLUSION_MANIFEST).read_text(encoding="utf-8").splitlines()))

    def test_nested_build_target_scanned(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d)
            _w(self.rules_dir, ps.LOCAL_RULES_FILE, json.dumps({"strict_terms": [P_PRE]}))
            _w(src, "worker/daemon.py", "# " + P_PRE)
            result = exp.export_public_repo(src / "build" / "beta", source_dir=src, strict_scan=True)
            self.assertFalse(result["ok"])
            self.assertEqual(result["privacy_scan"]["blocking_findings"][0]["file"], "worker/daemon.py")
            self.assertFalse(exp.export_public_repo(src / "worker", source_dir=src, overwrite=True)["ok"])

    def test_refuses_nonempty_and_same(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "out"
            _w(src, "core/m.py", "x")
            _w(dst, "keep.txt", "k")
            self.assertFalse(exp.export_public_repo(dst, source_dir=src)["ok"])
            self.assertTrue(exp.export_public_repo(dst, source_dir=src, overwrite=True)["ok"])
            self.assertFalse(exp.export_public_repo(src, source_dir=src, overwrite=True)["ok"])

    def test_export_fails_on_violation(self):
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "out"
            _w(src, "core/m.py", 'H = "http://93.184.' + '216.34:8080"\n')
            rep = exp.export_public_repo(dst, source_dir=src)
            self.assertFalse(rep["ok"])
            self.assertTrue(rep["privacy_scan"]["blocking_findings"])


if __name__ == "__main__":
    unittest.main()
