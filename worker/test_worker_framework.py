"""Offline tests for discovery, dispatch and the control response boundary."""
from __future__ import annotations

import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import worker_ctl
from worker import pipelines
from worker.db import WorkerDB


class WorkerFrameworkTests(unittest.TestCase):
    def test_template_and_result_contract(self):
        self.assertIn("custom_template", pipelines.discover_pipelines())
        with tempfile.TemporaryDirectory() as tmp:
            result = pipelines.run_pipeline_by_kind(
                "custom_template", job={"payload": {"text": "one two\nthree"}}, sandbox_dir=Path(tmp)
            )
        self.assertIsInstance(result, pipelines.PipelineResult)
        self.assertEqual((result.ok, result.status), (True, "completed"))
        self.assertEqual(result.meta, {"lines": 2, "words": 3})

    def test_control_client_kind_and_response_boundary(self):
        parser = worker_ctl.build_parser()
        args = parser.parse_args(["dispatch", "--kind", "word_count"])
        self.assertEqual(args.kind, "word_count")
        for kind in ("a", "../outside", "foo.bar", "BadName", "a" * 42):
            with self.subTest(kind=kind):
                self.assertFalse(pipelines.has_pipeline(kind))
                with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
                    parser.parse_args(["dispatch", "--kind", kind])
        with self.assertRaises(worker_ctl.SchemaViolationError):
            worker_ctl.validate_worker_ctl_response({"summary_card": "untrusted text"})

    def test_daemon_without_optional_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                "JARVIS_WORKER_HOME": str(root / "home"),
                "JARVIS_SANDBOX_ROOT": str(root / "sandbox"),
                "JARVIS_WORKER_DEFAULT_PIPELINE": "",
            }
            source = Path(__file__).with_name("daemon.py")
            spec = importlib.util.spec_from_file_location("worker._framework_test_daemon", source)
            daemon_module = importlib.util.module_from_spec(spec)
            # Use fresh module globals to cover initialization with no installed chat provider.
            with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {"worker.radar_profile": None}):
                spec.loader.exec_module(daemon_module)
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(daemon_module, "load_worker_env"),
                mock.patch.object(daemon_module, "scan_text_for_leaks", return_value=[]),
                mock.patch.object(daemon_module, "_opt_radar_profile", return_value=None),
                mock.patch.object(daemon_module, "pipeline_for_role", return_value=""),
            ):
                db = WorkerDB(db_path=root / "state" / "worker.db")
                daemon = daemon_module.WorkerDaemon(db=db)
                try:
                    self.assertFalse(daemon.sync_radar_profile_to_cloud())
                    with mock.patch.object(daemon_module, "notify_boss"):
                        for item in (
                            {"msg_type": "file", "filename": "example.txt"},
                            {"text": "https://github.com/example/project/issues/1"},
                        ):
                            self.assertIn("--kind", daemon.handle_wechat_item(item))
                    self.assertIsNone(db.claim_next_queued_job())
                    bad_code, response = daemon.handle_ctl_action("dispatch", {"kind": "../unknown"})
                    self.assertEqual(bad_code, 400)
                    self.assertFalse(worker_ctl.validate_worker_ctl_response(response)["ok"])
                    code, response = daemon.handle_ctl_action("dispatch", {"payload": {"text": "hello worker"}})
                    self.assertEqual(code, 200)
                    jid = worker_ctl.validate_worker_ctl_response(response)["dispatched_job_id"]
                    job = db.claim_next_queued_job()
                    self.assertEqual((job["id"], job["kind"]), (jid, "custom_template"))
                    daemon.execute_single_job(job)
                    stored = db.get_job(jid)
                    self.assertEqual(stored["status"], "done")
                    self.assertIn("1 lines, 2 words", daemon._build_job_detail(jid))
                    self.assertTrue(Path(stored["payload"]["deliverable_files"][0]).is_file())
                    self.assertEqual(stored["payload"]["result_meta"], {"lines": 1, "words": 2})
                finally:
                    daemon.close()


if __name__ == "__main__":
    unittest.main()
