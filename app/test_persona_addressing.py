import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import router
from app.self_evolve_bridge import _read_intent
from app.voice_stt import apply_corrections, load_corrections
from core.addressing import strip_address_prefix
from core.identity import update_agent_profile
from core.lineage import parse_natural_lineage_trigger


class PersonaAddressingTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"JARVIS_DATA_DIR": directory, "JARVIS_TEST_MODE": "1"}))

    def test_rename_changes_prefixes_in_running_process(self):
        for alias in ("贾维斯，", "Jarvis,", "J.A.R.V.I.S., "):
            self.assertEqual(strip_address_prefix(alias + "帮我查天气"), "帮我查天气")
        update_agent_profile(agent_name="星桥")
        self.assertEqual(strip_address_prefix("星桥，帮我查天气"), "帮我查天气")
        self.assertTrue(router.is_model_status_query("星桥，你现在走的是哪个大脑？"))
        self.assertEqual(router.parse_new_topic_intent("星桥，换个话题，帮我查天气"), (True, "帮我查天气"))
        update_agent_profile(agent_name="Nova")
        for prefix in ("Nova, ", "nOvA, ", "sir, ", "BOSS, ", "星桥，", "Jarvis, ", "贾维斯，"):
            self.assertEqual(strip_address_prefix(prefix + "please help"), "please help")
        for prefix in ("星桥项目", "Jarvis_OS", "Jarvison, ", "贾维斯系统", "Novation, ", "siren, "):
            self.assertEqual(strip_address_prefix(prefix + "please help"), prefix + "please help")
        with patch.object(router, "match_custom_provider_in_text", return_value=None):
            self.assertEqual(router.parse_standalone_switch("Nova, please switch to GPT"), ("gpt", None))
        self.assertTrue(router.is_model_status_query("Jarvis, which model are you using?"))
        with patch("core.addressing.list_peer_target_aliases", return_value=("星桥", "Jarvis")):
            self.assertEqual(strip_address_prefix("星桥，换个话题"), "星桥，换个话题")
            self.assertFalse(router.is_model_status_query("Jarvis, which model are you using?"))

    def test_name_is_literal_in_command_grammars(self):
        update_agent_profile(agent_name="N.va+")
        self.assertEqual(strip_address_prefix("N.va+，帮我查天气"), "帮我查天气")
        self.assertEqual(strip_address_prefix("Nxva，帮我查天气"), "Nxva，帮我查天气")
        self.assertEqual(parse_natural_lineage_trigger("N.va+，是我 123456"), "123456")
        self.assertIsNone(parse_natural_lineage_trigger("Jarvis，是我 123456"))
        self.assertEqual(_read_intent("N.va+，帮我给 N.va+ 增加一个功能")[0], "wish")

    def test_dictation_reads_current_instance_name(self):
        directory = Path(os.environ["JARVIS_DATA_DIR"])
        update_agent_profile(agent_name="Nova")
        self.assertEqual(apply_corrections("hello nOvA", load_corrections(directory)), "hello Nova")
