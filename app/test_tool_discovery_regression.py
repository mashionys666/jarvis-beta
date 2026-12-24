"""Isolated regressions for first-round tool discovery."""
import unittest
from unittest.mock import patch

from app import tools, work_manual


class DiscoveryRegressionTests(unittest.TestCase):
    def test_manual_covers_unopened_tools_for_any_wording_and_protocol(self):
        available = {"timer_remind", "memory_drawer", "local_workspace", "pc_control", "session_ctl"}
        texts = ("解释一下这是什么", "Explain quantum mechanics, and open my application",
                 "What is a prism?", "unfamiliar wording", "提醒我，并解释原理")
        with patch.object(tools, "_api_tool_names", return_value=available), \
             patch.object(tools, "_paired_peer_aliases", return_value=()):
            for protocol in ("openai", "responses", "openai_responses", "anthropic", "gemini"):
                for text in texts:
                    with self.subTest(protocol=protocol, text=text):
                        schemas = tools.get_api_tool_schemas("en", format=protocol, user_text=text,
                                                             opened=set(), allow_guides=False)
                        entries = [s.get("function", s) for s in schemas]
                        by_name = {s["name"]: s for s in entries}
                        manual = by_name[work_manual.LOOKUP]
                        params = manual.get("parameters", manual.get("input_schema"))
                        listed = set(params["properties"]["ids"]["items"]["enum"])
                        self.assertEqual(listed | (set(by_name) - {work_manual.LOOKUP}), available)
                        self.assertLess(len(by_name), len(available) + 1)

    def test_manual_never_lists_disabled_or_opened_tools(self):
        with patch.object(tools, "_api_tool_names", return_value={"timer_remind", "pc_control"}), \
             patch.object(tools, "_paired_peer_aliases", return_value=()):
            schemas = tools.get_api_tool_schemas("en", format="gemini", user_text="What is this?",
                                                 opened={"timer_remind", "notify_wechat"}, allow_guides=False)
        by_name = {s["name"]: s for s in schemas}
        self.assertEqual(set(by_name), {"work_manual", "timer_remind"})
        self.assertEqual(by_name["work_manual"]["parameters"]["properties"]["ids"]["items"]["enum"],
                         ["pc_control"])


if __name__ == "__main__":
    unittest.main()
