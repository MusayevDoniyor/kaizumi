"""Tests for production hardening, audio resilience, human confirmation gate, and security."""
import unittest
import asyncio
from unittest.mock import MagicMock, patch

from actions import desktop
from safety import Risk, classify


class ProductionSafetyTest(unittest.TestCase):
    def test_cmd_control_is_high_risk(self):
        self.assertEqual(classify("cmd_control", {"command": "dir"}), Risk.HIGH)

    def test_file_controller_delete_is_high_risk(self):
        self.assertEqual(classify("file_controller", {"action": "delete", "path": "file.txt"}), Risk.HIGH)

    def test_desktop_control_exec_free(self):
        # desktop_control should handle declarative commands safely
        res = desktop.desktop_control({"action": "stats"})
        self.assertIn("Desktop stats", res)

    def test_desktop_task_dispatcher(self):
        res = desktop.desktop_control({"action": "task", "task": "show me my desktop files"})
        self.assertTrue("Desktop" in res or "Contents" in res or "Empty" in res)


class AudioHardwareResilienceTest(unittest.TestCase):
    def test_listen_audio_does_not_crash_when_sounddevice_is_none(self):
        import main
        ui_mock = MagicMock()
        live = main.KaizumiLive(ui_mock)

        # Patch sd to None and ensure _listen_audio doesn't raise
        with patch.object(main, "sd", None):
            async def run():
                task = asyncio.create_task(live._listen_audio())
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            asyncio.run(run())

    def test_play_audio_does_not_crash_when_sounddevice_is_none(self):
        import main
        ui_mock = MagicMock()
        live = main.KaizumiLive(ui_mock)
        live.audio_in_queue = asyncio.Queue()

        with patch.object(main, "sd", None):
            async def run():
                task = asyncio.create_task(live._play_audio())
                live.audio_in_queue.put_nowait(b"\x00" * 100)
                await asyncio.sleep(0.05)
                self.assertFalse(task.done())
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            asyncio.run(run())


class HumanConsentVerificationTest(unittest.TestCase):
    """The model re-calling a HIGH-risk tool is never enough: the user's own
    answer on the same channel decides (approval.ApprovalBroker)."""

    def setUp(self):
        import main
        self.live = main.KaizumiLive(MagicMock())
        self.executed = []
        self.handlers = {
            "cmd_control": (lambda a: self.executed.append("A") or "Ran A", 10),
            "file_controller": (lambda a: self.executed.append("B") or "Ran B", 10),
        }
        self.a = ("cmd_control", {"command": "dir"})
        self.b = ("file_controller", {"action": "delete", "path": "test.txt"})

    def dispatch(self, call, **extra):
        name, args = call
        async def run():
            with patch.dict(self.live._tool_handlers, self.handlers):
                return await self.live._dispatch_tool(name, {**args, **extra})
        return asyncio.run(run())

    def test_recall_with_model_confirm_flag_but_no_user_answer_is_blocked(self):
        self.dispatch(self.a)
        self.live.approvals.mark_asked("live")
        res = self.dispatch(self.a, confirm=True, confirm_token="forged")
        self.assertEqual(res.error_kind, "approval")
        self.assertEqual(self.executed, [])

    def test_user_yes_lets_exact_call_run_once(self):
        self.dispatch(self.a)
        self.live.approvals.mark_asked("live")
        self.live._note_user_input("live", "yes")
        self.assertEqual(self.dispatch(self.a).content, "Ran A")
        self.assertEqual(self.dispatch(self.a).error_kind, "approval")   # single use
        self.assertEqual(self.executed, ["A"])

    def test_yes_answers_only_the_latest_question(self):
        self.dispatch(self.a)
        self.dispatch(self.b)                       # newer question replaces A
        self.live.approvals.mark_asked("live")
        self.live._note_user_input("live", "yes")
        self.assertEqual(self.dispatch(self.a).error_kind, "approval")
        self.assertEqual(self.executed, [])


class TelegramNullCheckTest(unittest.TestCase):
    def test_telegram_loop_exits_cleanly_if_chat_id_is_none(self):
        import main
        ui_mock = MagicMock()
        live = main.KaizumiLive(ui_mock)
        live.telegram_token = "123:ABC"
        live.telegram_chat = None

        async def run():
            task = asyncio.create_task(live._telegram_loop())
            await asyncio.sleep(0.05)
            # Should have exited cleanly because chat_id is missing
            self.assertTrue(task.done())

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
