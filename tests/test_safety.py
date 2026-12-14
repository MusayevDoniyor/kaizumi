"""Tests for safety.py — risk classification, confirmation gate, sanitization.

Run: python -m unittest tests.test_safety -v
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import safety


class RiskClassificationTest(unittest.TestCase):

    def test_low_risk_read_only(self):
        self.assertEqual(safety.classify("web_search", {}), safety.Risk.LOW)
        self.assertEqual(safety.classify("system_status", {}), safety.Risk.LOW)

    def test_file_delete_is_high(self):
        self.assertEqual(
            safety.classify("file_controller", {"action": "delete", "name": "x.txt"}),
            safety.Risk.HIGH,
        )

    def test_file_read_not_high(self):
        self.assertNotEqual(
            safety.classify("file_controller", {"action": "read", "name": "x.txt"}),
            safety.Risk.HIGH,
        )

    def test_terminal_is_high(self):
        self.assertEqual(safety.classify("cmd_control", {"command": "dir"}), safety.Risk.HIGH)

    def test_gmail_send_high_read_low(self):
        self.assertEqual(safety.classify("gmail", {"action": "send"}), safety.Risk.HIGH)
        self.assertEqual(safety.classify("gmail", {"action": "read"}), safety.Risk.LOW)

    def test_task_manager_kill_high(self):
        self.assertEqual(safety.classify("task_manager", {"action": "kill"}), safety.Risk.HIGH)

    def test_open_app_medium(self):
        self.assertEqual(safety.classify("open_app", {"app_name": "Chrome"}), safety.Risk.MEDIUM)

    def test_unknown_tool_defaults_to_medium(self):
        self.assertEqual(safety.classify("totally_unknown_tool", {}), safety.Risk.MEDIUM)


class RequiresApprovalTest(unittest.TestCase):
    """Only HIGH-risk calls need the user's approval. Request binding, single
    use and expiry are enforced by approval.ApprovalBroker (tests/test_approval.py)."""

    def test_high_requires_approval(self):
        self.assertTrue(safety.requires_approval("cmd_control", {"command": "dir"}))

    def test_low_does_not_require_approval(self):
        self.assertFalse(safety.requires_approval("web_search", {"query": "x"}))

    def test_model_supplied_confirm_flag_changes_nothing(self):
        self.assertTrue(safety.requires_approval(
            "cmd_control", {"command": "dir", "confirm": True, "confirm_token": "x"}))


class E4RiskLevelTest(unittest.TestCase):
    """Owner-approved E4 levels (2026-12-14)."""

    def level(self, name, args):
        return safety.classify(name, args)

    def test_send_message_is_high(self):
        self.assertEqual(self.level("send_message", {"receiver": "Aziz", "message_text": "hi",
                                                     "platform": "WhatsApp"}), safety.Risk.HIGH)

    def test_dev_agent_and_agent_task_are_high(self):
        self.assertEqual(self.level("dev_agent", {"description": "x"}), safety.Risk.HIGH)
        self.assertEqual(self.level("agent_task", {"goal": "x"}), safety.Risk.HIGH)

    def test_computer_control_per_action(self):
        H, M, L = safety.Risk.HIGH, safety.Risk.MEDIUM, safety.Risk.LOW
        expected = {
            "hotkey": H, "press": H, "screen_click": H,
            "type": M, "smart_type": M, "click": M, "left_click": M,
            "screenshot": L, "wait": L, "list_windows": L, "windows": L,
            "what_is_open": L, "screen_size": L,
            "some_future_action": M,
        }
        for action, risk in expected.items():
            with self.subTest(action=action):
                self.assertEqual(self.level("computer_control", {"action": action}), risk)

    def test_typing_with_newline_is_high(self):
        self.assertEqual(self.level("computer_control", {"action": "type", "text": "del x\n"}),
                         safety.Risk.HIGH)
        self.assertEqual(self.level("computer_control", {"action": "type", "text": "hello"}),
                         safety.Risk.MEDIUM)

    def test_send_message_description_shows_everything(self):
        desc = safety.describe("send_message", {"receiver": "Aziz", "platform": "Telegram",
                                                "message_text": "I'll be late"})
        for part in ("Telegram", "Aziz", "I'll be late"):
            self.assertIn(part, desc)

    def test_hotkey_description_names_keys(self):
        self.assertIn("alt+f4", safety.describe("computer_control",
                                                {"action": "hotkey", "keys": "alt+f4"}))


class DescribeTest(unittest.TestCase):

    def test_delete_description(self):
        desc = safety.describe("file_controller", {"action": "delete", "name": "notes.txt"})
        self.assertIn("delete notes.txt", desc)

    def test_command_description(self):
        desc = safety.describe("cmd_control", {"command": "dir"})
        self.assertIn("dir", desc)


class SanitizeTest(unittest.TestCase):

    def test_api_key_masked(self):
        out = safety.sanitize("api_add_key", {"key": "AIzaSyB-...", "note": "hi"})
        self.assertEqual(out["key"], "***")
        self.assertEqual(out["note"], "hi")

    def test_token_masked(self):
        out = safety.sanitize("any", {"access_token": "abc123", "path": "C:/x"})
        self.assertEqual(out["access_token"], "***")
        self.assertEqual(out["path"], "C:/x")


class CodeHelperAutoClassificationTest(unittest.TestCase):
    """code_helper resolves action='auto' (or no action) to a concrete intent at
    run time; the gate must classify that resolved intent, not 'auto'."""

    def setUp(self):
        fd, self.script = tempfile.mkstemp(suffix=".py")
        os.close(fd)

    def tearDown(self):
        os.remove(self.script)

    def test_auto_resolving_to_run_is_high(self):
        args = {"action": "auto", "description": "run it", "file_path": self.script}
        self.assertEqual(safety.classify("code_helper", args), safety.Risk.HIGH)
        self.assertTrue(safety.requires_approval("code_helper", args))

    def test_missing_action_resolving_to_run_is_high(self):
        args = {"description": "execute this script", "file_path": self.script}
        self.assertEqual(safety.classify("code_helper", args), safety.Risk.HIGH)

    def test_auto_resolving_to_build_is_high(self):
        args = {"action": "auto", "description": "build a small flask app"}
        self.assertEqual(safety.classify("code_helper", args), safety.Risk.HIGH)

    def test_auto_resolving_to_explain_or_write_is_not_high(self):
        explain = {"action": "auto", "description": "explain this file", "file_path": self.script}
        write = {"action": "auto", "description": "write a script that prints hello"}
        self.assertEqual(safety.classify("code_helper", explain), safety.Risk.MEDIUM)
        self.assertEqual(safety.classify("code_helper", write), safety.Risk.MEDIUM)

    def test_describe_names_resolved_action(self):
        args = {"action": "auto", "description": "run it", "file_path": self.script}
        self.assertEqual(safety.describe("code_helper", args), f"run code for {self.script}")


if __name__ == "__main__":
    unittest.main()