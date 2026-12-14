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


class ConfirmationTest(unittest.TestCase):

    def test_high_needs_confirmation(self):
        self.assertTrue(safety.needs_confirmation("cmd_control", {"command": "dir"}))

    def test_low_does_not_need_confirmation(self):
        self.assertFalse(safety.needs_confirmation("web_search", {"query": "x"}))

    def test_confirm_flag_alone_does_not_bypass(self):
        # confirm=true with no valid token no longer bypasses the gate.
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "dir"}, confirm=True)
        )


class ConfirmationTokenTest(unittest.TestCase):
    """Technical enforcement: confirm=true alone is not enough; a one-time
    token issued for the exact blocked call is required."""

    def test_confirm_without_token_is_blocked(self):
        # confirm=true with no token must NOT bypass the gate.
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "dir"},
                                      confirm=True, confirm_token="")
        )
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "dir"},
                                      confirm=True, confirm_token="garbage")
        )

    def test_issued_token_works_once(self):
        tok = safety.issue_confirmation_token("cmd_control", {"command": "dir"})
        # First redeem succeeds (and consumes the token).
        self.assertFalse(
            safety.needs_confirmation("cmd_control", {"command": "dir"},
                                      confirm=True, confirm_token=tok)
        )
        # Second use fails — token is single-use.
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "dir"},
                                      confirm=True, confirm_token=tok)
        )

    def test_token_bound_to_exact_call(self):
        tok = safety.issue_confirmation_token("cmd_control", {"command": "dir"})
        # Different args -> blocked.
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "format c:"},
                                      confirm=True, confirm_token=tok)
        )
        # Different tool -> blocked.
        self.assertTrue(
            safety.needs_confirmation("desktop_control", {"action": "reset"},
                                      confirm=True, confirm_token=tok)
        )

    def test_low_risk_never_asks_for_token(self):
        self.assertFalse(
            safety.needs_confirmation("web_search", {"query": "x"},
                                      confirm=True, confirm_token="nope")
        )

    def test_token_expires_after_ttl(self):
        tok = safety.issue_confirmation_token("cmd_control", {"command": "dir"})
        # Simulate time jump past TTL
        from unittest.mock import patch
        future_time = safety.time.time() + safety._TOKEN_TTL_SECONDS + 10
        with patch("safety.time.time", return_value=future_time):
            # Expired token should be rejected
            self.assertTrue(
                safety.needs_confirmation("cmd_control", {"command": "dir"},
                                          confirm=True, confirm_token=tok)
            )

    def test_rapid_fire_tokens_pruned_to_capacity(self):
        tokens = [
            safety.issue_confirmation_token("cmd_control", {"command": f"dir_{i}"})
            for i in range(safety.MAX_PENDING_TOKENS + 50)
        ]
        # Total pending tokens must not exceed MAX_PENDING_TOKENS
        with safety._token_lock:
            self.assertLessEqual(len(safety._pending_tokens), safety.MAX_PENDING_TOKENS)
        # Oldest tokens should have been pruned
        self.assertTrue(
            safety.needs_confirmation("cmd_control", {"command": "dir_0"},
                                      confirm=True, confirm_token=tokens[0])
        )
        # Newest token is still valid
        newest = tokens[-1]
        self.assertFalse(
            safety.needs_confirmation("cmd_control", {"command": f"dir_{safety.MAX_PENDING_TOKENS + 49}"},
                                      confirm=True, confirm_token=newest)
        )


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
        self.assertTrue(safety.needs_confirmation("code_helper", args))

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