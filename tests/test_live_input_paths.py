"""Regression tests for the typed-input, voice-turn and face-verify paths in main.py.

These paths had no coverage: a missing `import re` made every typed command
and every completed voice turn raise NameError, and the face-verify branch of
_dispatch_tool referenced an undefined `vision_gesture`.

Run: python -m pytest tests/test_live_input_paths.py -v
"""

import asyncio
import sys
import threading
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import main


def _make_ui():
    ui = MagicMock()
    # MagicMock attributes are truthy by default; the live loop reads these.
    ui.muted = False
    ui.silent_mode = False
    return ui


class _FakeTextSession:
    """Records send_realtime_input calls made from _on_text_command."""

    def __init__(self):
        self.sent = []
        self.received = threading.Event()

    async def send_realtime_input(self, **kwargs):
        self.sent.append(kwargs)
        self.received.set()


class _FakeLiveSession:
    """Yields one scripted batch of server messages, then blocks like an idle socket."""

    def __init__(self, responses):
        self._responses = responses
        self._calls = 0
        self.drained = asyncio.Event()

    def receive(self):
        self._calls += 1
        return self._stream(first=self._calls == 1)

    async def _stream(self, first):
        if first:
            for response in self._responses:
                yield response
        self.drained.set()
        await asyncio.Event().wait()


def _server_message(input_text=None, output_text=None, turn_complete=False):
    return SimpleNamespace(
        data=None,
        tool_call=None,
        server_content=SimpleNamespace(
            input_transcription=SimpleNamespace(text=input_text) if input_text else None,
            output_transcription=SimpleNamespace(text=output_text) if output_text else None,
            turn_complete=turn_complete,
        ),
    )


class TypedCommandTest(unittest.TestCase):

    def setUp(self):
        self.live = main.KaizumiLive(_make_ui())
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session = _FakeTextSession()
        self.live._loop = self.loop
        self.live.session = self.session
        self.live._send_lock = asyncio.Lock()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        self.loop.close()

    def test_typed_text_is_forwarded_to_session(self):
        self.live._on_text_command("open notepad")
        self.assertTrue(self.session.received.wait(2), "typed text never reached the session")
        self.assertEqual(self.session.sent, [{"text": "open notepad"}])

    def test_typed_reply_answers_pending_question(self):
        self.live.approvals.check("live", "cmd_control", {"command": "dir"}, "run dir")
        self.live.approvals.mark_asked("live")
        self.live._on_text_command("yes, go ahead")
        self.assertTrue(self.session.received.wait(2))
        self.assertEqual(self.live.approvals.pending("live").replies, ["yes, go ahead"])


class VoiceTurnTest(unittest.TestCase):

    def test_completed_voice_turn_does_not_crash_receive_loop(self):
        ui = _make_ui()
        live = main.KaizumiLive(ui)
        live.audio_in_queue = asyncio.Queue()
        live.session = _FakeLiveSession([
            _server_message(input_text="yes please"),
            _server_message(output_text="Sure."),
            _server_message(turn_complete=True),
        ])

        async def run():
            task = asyncio.create_task(live._receive_audio())
            drained = asyncio.create_task(live.session.drained.wait())
            await asyncio.wait({task, drained}, timeout=2,
                               return_when=asyncio.FIRST_COMPLETED)
            try:
                if task.done():
                    self.fail(f"_receive_audio exited early: {task.exception()!r}")
                self.assertTrue(drained.done(), "scripted turn was not fully processed")
            finally:
                for t in (task, drained):
                    t.cancel()
                await asyncio.gather(task, drained, return_exceptions=True)

        with patch.object(main, "_update_memory_async"):
            asyncio.run(run())

        ui.write_log.assert_any_call("You: yes please")
        ui.write_log.assert_any_call("Kaizumi: Sure.")
        self.assertEqual(live._rolling_parts, ["User: yes please\nKaizumi: Sure.\n"])


class FaceVerifyDispatchTest(unittest.TestCase):

    def _dispatch_with_identity(self, identity_result):
        live = main.KaizumiLive(_make_ui())
        handler = MagicMock(return_value="opened")
        fake_module = types.ModuleType("actions.vision_gesture")
        fake_module.vision_gesture = MagicMock(return_value=identity_result)

        async def run():
            with patch.dict(sys.modules, {"actions.vision_gesture": fake_module}), \
                 patch.dict(live._tool_handlers, {"open_app": (handler, 10)}):
                return await live._dispatch_tool(
                    "open_app", {"app_name": "notepad", "face_verify": True})

        result = asyncio.run(run())
        fake_module.vision_gesture.assert_called_once_with(
            {"action": "verify_identity"}, player=live.ui)
        return result, handler

    def test_verified_identity_runs_the_tool(self):
        result, handler = self._dispatch_with_identity(
            "Identity verified: Owner (match 0.91), sir.")
        self.assertTrue(result.ok)
        self.assertEqual(result.content, "opened")
        handler.assert_called_once()

    def test_failed_identity_blocks_the_tool(self):
        result, handler = self._dispatch_with_identity("No matching face profile, sir.")
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "identity")
        handler.assert_not_called()


if __name__ == "__main__":
    unittest.main()
