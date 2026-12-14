"""E2/E3/E4 integration tests: one dispatcher for voice, typed and Telegram calls,
approvals bound to the user's own answer, and plan-level approval for agent_task.

Nothing here touches the network, the microphone, real files or real messaging:
tool handlers, the planner and the task queue are replaced with fakes.
"""

import asyncio
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import main
from agent import executor as executor_mod
from agent.error_handler import ErrorDecision


def _make_ui():
    ui = MagicMock()
    ui.muted = False
    ui.silent_mode = False
    return ui


def _msg(input_text=None, output_text=None, turn_complete=False, tool_call=None):
    return SimpleNamespace(
        data=None,
        tool_call=tool_call,
        server_content=None if tool_call else SimpleNamespace(
            input_transcription=SimpleNamespace(text=input_text) if input_text else None,
            output_transcription=SimpleNamespace(text=output_text) if output_text else None,
            turn_complete=turn_complete,
        ),
    )


def _call(name, args, call_id):
    return SimpleNamespace(function_calls=[SimpleNamespace(name=name, args=args, id=call_id)])


class _ScriptedLiveSession:
    """Plays scripted server messages, records tool responses, then idles."""

    def __init__(self, messages):
        self._messages = messages
        self._calls = 0
        self.tool_responses = []
        self.drained = asyncio.Event()

    def receive(self):
        self._calls += 1
        return self._stream(self._calls == 1)

    async def _stream(self, first):
        if first:
            for m in self._messages:
                yield m
        self.drained.set()
        await asyncio.Event().wait()

    async def send_tool_response(self, function_responses):
        self.tool_responses.extend(function_responses)


DELETE = {"action": "delete", "path": "notes.txt"}


class VoiceApprovalFlowTest(unittest.TestCase):
    """The timing bug: the model re-calls the tool right after the user's "yes",
    before turn_complete. The answer must already be on record by then."""

    def run_script(self, messages):
        live = main.KaizumiLive(_make_ui())
        live.audio_in_queue = asyncio.Queue()
        live.session = _ScriptedLiveSession(messages)
        handler = MagicMock(return_value="Deleted notes.txt")

        async def run():
            with patch.dict(live._tool_handlers, {"file_controller": (handler, 10)}):
                task = asyncio.create_task(live._receive_audio())
                drained = asyncio.create_task(live.session.drained.wait())
                await asyncio.wait({task, drained}, timeout=3,
                                   return_when=asyncio.FIRST_COMPLETED)
                try:
                    if task.done():
                        self.fail(f"_receive_audio exited: {task.exception()!r}")
                finally:
                    for t in (task, drained):
                        t.cancel()
                    await asyncio.gather(task, drained, return_exceptions=True)

        with patch.object(main, "_update_memory_async"):
            asyncio.run(run())
        results = [fr.response["result"] for fr in live.session.tool_responses]
        return handler, results

    def test_spoken_yes_before_turn_complete_runs_the_action(self):
        handler, results = self.run_script([
            _msg(input_text="delete notes.txt"),
            _msg(tool_call=_call("file_controller", DELETE, "c1")),
            _msg(output_text="May I delete notes.txt?"),
            _msg(turn_complete=True),
            _msg(input_text="yes"),
            _msg(tool_call=_call("file_controller", DELETE, "c2")),
        ])
        handler.assert_called_once()
        self.assertIn("needs the user's permission", results[0])
        self.assertEqual(results[1], "Deleted notes.txt")

    def test_negated_reply_does_not_run(self):
        handler, results = self.run_script([
            _msg(input_text="delete notes.txt"),
            _msg(tool_call=_call("file_controller", DELETE, "c1")),
            _msg(output_text="May I delete notes.txt?"),
            _msg(turn_complete=True),
            _msg(input_text="okay no, don't"),
            _msg(tool_call=_call("file_controller", DELETE, "c2")),
        ])
        handler.assert_not_called()
        self.assertIn("declined", results[1])

    def test_yes_inside_the_original_request_is_not_an_answer(self):
        handler, results = self.run_script([
            _msg(input_text="yes delete notes.txt"),
            _msg(tool_call=_call("file_controller", DELETE, "c1")),
            _msg(tool_call=_call("file_controller", DELETE, "c2")),   # no question asked yet
        ])
        handler.assert_not_called()
        self.assertIn("waiting", results[1].lower())


class ChannelBindingTest(unittest.TestCase):

    def test_local_yes_cannot_approve_a_telegram_request(self):
        live = main.KaizumiLive(_make_ui())
        handler = MagicMock(return_value="ran")

        async def dispatch():
            with patch.dict(live._tool_handlers, {"cmd_control": (handler, 10)}):
                return await live._dispatch_tool("cmd_control", {"command": "dir"},
                                                 channel="telegram")

        asyncio.run(dispatch())
        live.approvals.mark_asked("telegram")
        live._note_user_input("live", "yes")          # someone at the PC says yes
        self.assertEqual(asyncio.run(dispatch()).error_kind, "approval")
        live._note_user_input("telegram", "ha")       # the Telegram user answers
        self.assertEqual(asyncio.run(dispatch()).content, "ran")
        handler.assert_called_once()


class VoiceStyleToolsUseSharedPathTest(unittest.TestCase):

    def test_set_mode_and_save_memory_go_through_handlers(self):
        live = main.KaizumiLive(_make_ui())
        with patch.object(main, "update_memory") as upd:
            fr = asyncio.run(live._execute_tool(
                SimpleNamespace(name="set_mode", args={"mode": "butler"}, id="m1")))
            self.assertEqual(fr.response["result"], "Mode set to: butler.")
            live.ui.set_persona.assert_called()       # previously skipped on the voice path
            fr = asyncio.run(live._execute_tool(SimpleNamespace(
                name="save_memory", args={"category": "notes", "key": "k", "value": "v"}, id="m2")))
            self.assertEqual(fr.response, {"result": "ok", "silent": True})
        self.assertEqual(upd.call_count, 2)


class TelegramToolRoundTripTest(unittest.TestCase):
    """Gemini rejects role="tool" (400 INVALID_ARGUMENT, seen against the real API
    on 2026-12-14), which broke every Telegram request needing a second step."""

    def test_function_responses_are_sent_with_a_valid_role(self):
        live = main.KaizumiLive(_make_ui())
        first = SimpleNamespace(
            text=None,
            function_calls=[SimpleNamespace(name="weather_report", args={"city": "Tashkent"})],
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))])
        second = SimpleNamespace(text="It is sunny.", function_calls=None, candidates=[])
        seen = []

        async def fake_generate(model, contents, config=None, api_version=None):
            seen.append([c.role for c in contents])
            return first if len(seen) == 1 else second

        with patch("api_keys.aio_generate", fake_generate), \
             patch.dict(live._tool_handlers, {"weather_report": (lambda a: "sunny", 10)}), \
             patch.object(live, "_telegram_context", return_value="ctx"):
            answer = asyncio.run(live._telegram_run_command("weather in Tashkent?"))
        self.assertEqual(answer, "It is sunny.")
        self.assertNotIn("tool", seen[1])
        self.assertEqual(seen[1][-1], "user")


PLAN = {"steps": [
    {"step": 1, "tool": "web_search", "description": "find the weather", "parameters": {"query": "w"}},
    {"step": 2, "tool": "file_controller", "description": "save it to notes.txt", "parameters": {}},
]}


class AgentTaskPlanApprovalTest(unittest.TestCase):

    def test_user_approves_the_concrete_plan_and_exactly_that_plan_is_queued(self):
        live = main.KaizumiLive(_make_ui())
        queue = MagicMock()
        queue.submit.return_value = "t1"
        args = {"goal": "save today's weather to notes"}
        with patch("agent.planner.create_plan", return_value=PLAN) as planner, \
             patch("agent.task_queue.get_queue", return_value=queue):
            first = asyncio.run(live._dispatch_tool("agent_task", dict(args)))
            self.assertEqual(first.error_kind, "approval")
            self.assertIn("web_search: find the weather", first.content)
            live.approvals.mark_asked("live")
            live._note_user_input("live", "go ahead")
            second = asyncio.run(live._dispatch_tool("agent_task", dict(args)))
        self.assertIn("approved plan", second.content)
        planner.assert_called_once()                  # plan made once, not regenerated
        self.assertIs(queue.submit.call_args.kwargs["plan"], PLAN)


class ApprovedPlanExecutionTest(unittest.TestCase):

    def test_failed_step_stops_instead_of_replanning(self):
        failing = MagicMock(side_effect=RuntimeError("disk full"))
        with patch.object(executor_mod, "_call_tool_with_timeout", failing), \
             patch.object(executor_mod, "analyze_error",
                          return_value={"decision": ErrorDecision.REPLAN}), \
             patch.object(executor_mod, "create_plan") as create, \
             patch.object(executor_mod, "replan") as replan, \
             patch.object(executor_mod, "generate_fix") as fix:
            out = executor_mod.AgentExecutor().execute("goal", plan=PLAN)
        self.assertIn("approved plan stopped at step 1", out)
        create.assert_not_called()
        replan.assert_not_called()
        fix.assert_not_called()

    def test_high_risk_step_inside_approved_plan_is_still_refused(self):
        # Stub the real module so a regression could never send a real message.
        fake = types.ModuleType("actions.send_message")
        fake.send_message = MagicMock(return_value="SENT")
        with patch.dict(sys.modules, {"actions.send_message": fake}):
            out = executor_mod._call_tool("send_message",
                                          {"receiver": "Aziz", "message_text": "hi",
                                           "platform": "WhatsApp"}, speak=None)
        self.assertIn("Blocked for safety", out)
        fake.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
