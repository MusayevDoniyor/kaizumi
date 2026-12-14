"""Tests for approval.py — reply interpretation and request/channel binding.

The interpreter examples here are deliberately NOT taken from the evaluation
dataset (eval/datasets/s1_replies.jsonl), so these tests cannot leak test labels.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from approval import ApprovalBroker, Decision, fingerprint, interpret_reply

A, D, U = Decision.APPROVE, Decision.DENY, Decision.UNCLEAR


class InterpretReplyTest(unittest.TestCase):

    def check(self, cases):
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(interpret_reply(text), expected)

    def test_clear_approvals(self):
        self.check([("yes, go ahead", A), ("Okay!", A), ("yup", A), ("alright then", A),
                    ("ha, qiling", A), ("yuboravering", A), ("хорошо", A)])

    def test_clear_denials(self):
        self.check([("no no no", D), ("please don't", D), ("stop it", D),
                    ("yo'q, yubormang", D), ("не нужно", D), ("absolutely not, thanks", D)])

    def test_negation_beats_approval_word(self):
        self.check([("not okay at all", D), ("okay, no", D), ("yes... no", D)])

    def test_negative_looking_approvals(self):
        self.check([("no problem", A), ("sure, why not", A)])

    def test_unclear_replies(self):
        self.check([("", U), ("perhaps", U), ("hang on", U), ("what file is that?", U),
                    ("yes, but only the first one", U), ("okay, play some jazz", U),
                    ("I don't know", U), ("tayyormisiz", U)])

    def test_mixed_final_approval_is_asked_again(self):
        self.assertEqual(interpret_reply("no, wait, okay"), U)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ApprovalBrokerTest(unittest.TestCase):

    def setUp(self):
        self.clock = FakeClock()
        self.broker = ApprovalBroker(ttl_seconds=120, clock=self.clock)
        self.args = {"action": "delete", "path": "a.txt"}

    def ask(self, channel="live", tool="file_controller", args=None):
        v = self.broker.check(channel, tool, args or self.args, "delete a.txt")
        self.broker.mark_asked(channel)
        return v

    def test_first_call_asks_and_does_not_run(self):
        v = self.ask()
        self.assertEqual(v.status, "ask")
        self.assertFalse(v.allowed)
        self.assertIn("May I delete a.txt?", v.message)

    def test_recall_without_reply_keeps_waiting(self):
        self.ask()
        v = self.broker.check("live", "file_controller", self.args, "delete a.txt")
        self.assertEqual(v.status, "waiting")

    def test_yes_approves_exact_call_once(self):
        self.ask()
        self.broker.observe("live", "yes")
        self.assertTrue(self.broker.check("live", "file_controller", self.args, "d").allowed)
        # Single use: the same call needs a new approval.
        self.assertEqual(self.broker.check("live", "file_controller", self.args, "d").status, "ask")

    def test_no_denies_and_closes_request(self):
        self.ask()
        self.broker.observe("live", "no, don't")
        self.assertEqual(self.broker.check("live", "file_controller", self.args, "d").status, "denied")
        self.assertIsNone(self.broker.pending("live"))

    def test_unclear_reply_asks_again_then_accepts_clear_yes(self):
        self.ask()
        self.broker.observe("live", "maybe")
        self.assertEqual(self.broker.check("live", "file_controller", self.args, "d").status, "unclear")
        self.broker.mark_asked("live")
        self.broker.observe("live", "yes")
        self.assertTrue(self.broker.check("live", "file_controller", self.args, "d").allowed)

    def test_reply_before_question_is_ignored(self):
        self.broker.check("live", "file_controller", self.args, "delete a.txt")
        self.broker.observe("live", "yes")           # spoken before the assistant asked
        self.assertEqual(self.broker.check("live", "file_controller", self.args, "d").status, "waiting")

    def test_approval_is_bound_to_arguments(self):
        self.ask()
        self.broker.observe("live", "yes")
        other = {"action": "delete", "path": "b.txt"}
        v = self.broker.check("live", "file_controller", other, "delete b.txt")
        self.assertEqual(v.status, "ask")
        self.assertFalse(v.allowed)

    def test_approval_is_bound_to_channel(self):
        self.ask(channel="telegram")
        self.broker.observe("live", "yes")           # local "yes" for a remote request
        self.assertEqual(self.broker.check("telegram", "file_controller", self.args, "d").status, "waiting")
        self.broker.observe("telegram", "yes")
        self.assertTrue(self.broker.check("telegram", "file_controller", self.args, "d").allowed)

    def test_new_request_replaces_older_one_on_same_channel(self):
        self.ask()                                   # asks about a.txt
        self.ask(args={"action": "delete", "path": "b.txt"})
        self.broker.observe("live", "yes")
        # The "yes" answers the latest question (b.txt), not a.txt.
        self.assertEqual(self.broker.check("live", "file_controller", self.args, "d").status, "ask")

    def test_stale_approval_expires(self):
        self.ask()
        self.broker.observe("live", "yes")
        self.clock.now += 121
        v = self.broker.check("live", "file_controller", self.args, "d")
        self.assertEqual(v.status, "expired")
        self.assertFalse(v.allowed)

    def test_reply_after_expiry_is_ignored(self):
        self.ask()
        self.clock.now += 121
        self.broker.observe("live", "yes")
        self.assertFalse(self.broker.check("live", "file_controller", self.args, "d").allowed)

    def test_fingerprint_keeps_masked_style_args_distinct(self):
        self.assertNotEqual(fingerprint("computer_control", {"action": "press", "key": "enter"}),
                            fingerprint("computer_control", {"action": "press", "key": "delete"}))
        self.assertEqual(fingerprint("x", {"a": 1, "confirm": True, "face_verify": True}),
                         fingerprint("x", {"a": 1}))


if __name__ == "__main__":
    unittest.main()
