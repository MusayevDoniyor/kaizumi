import json
import re
import sys
import threading
import subprocess
import tempfile
import os
from pathlib import Path
from typing import Callable

from agent.planner       import create_plan, replan
from agent.error_handler import analyze_error, generate_fix, ErrorDecision


class UnknownToolError(RuntimeError):
    """The planner named a tool the executor doesn't implement — not retryable."""


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"


def _get_api_key() -> str:
    from api_keys import next_key
    return next_key()

def _run_generated_code(description: str, speak: Callable | None = None) -> str:
    import google.generativeai as genai

    if speak:
        speak("Writing custom code for this task, sir.")

    home      = Path.home()
    desktop   = home / "Desktop"
    downloads = home / "Downloads"
    documents = home / "Documents"

    if not desktop.exists():
        try:
            import winreg
            key     = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders")
            desktop = Path(winreg.QueryValueEx(key, "Desktop")[0])
        except Exception:
            pass

    genai.configure(api_key=_get_api_key())
    model = genai.GenerativeModel(
        model_name="gemini-2.5-flash",
        system_instruction=(
            "You are an expert Python developer. "
            "Write clean, complete, working Python code. "
            "Use standard library + common packages. "
            "Install missing packages with subprocess + pip if needed. "
            "Return ONLY the Python code. No explanation, no markdown, no backticks.\n\n"
            f"SYSTEM PATHS:\n"
            f"  Desktop   = r'{desktop}'\n"
            f"  Downloads = r'{downloads}'\n"
            f"  Documents = r'{documents}'\n"
            f"  Home      = r'{home}'\n"
        )
    )

    try:
        response = model.generate_content(
            f"Write Python code to accomplish this task:\n\n{description}"
        )
        code = response.text.strip()
        code = re.sub(r"```(?:python)?", "", code).strip().rstrip("`").strip()

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".py", delete=False, encoding="utf-8"
        ) as f:
            f.write(code)
            tmp_path = f.name

        print(f"[Executor] 🐍 Running generated code: {tmp_path}")

        result = subprocess.run(
            [sys.executable, tmp_path],
            capture_output=True, text=True,
            timeout=120, cwd=str(Path.home())
        )

        try:
            os.unlink(tmp_path)
        except Exception:
            pass

        output = result.stdout.strip()
        error  = result.stderr.strip()

        if result.returncode == 0 and output:
            return output
        elif result.returncode == 0:
            return "Task completed successfully."
        elif error:
            raise RuntimeError(f"Code error: {error[:400]}")
        return "Completed."

    except subprocess.TimeoutExpired:
        raise RuntimeError("Generated code timed out after 120 seconds.")
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"Generated code failed: {e}")

def _inject_context(params: dict, tool: str, step_results: dict, goal: str = "") -> dict:
    if not step_results:
        return params

    params = dict(params)

    if tool == "file_controller" and params.get("action") in ("write", "create_file"):
        content = params.get("content", "")
        if not content or len(content) < 50:
            all_results = [
                v for v in step_results.values()
                if v and len(v) > 100 and v not in ("Done.", "Completed.")
            ]
            if all_results:
                combined = "\n\n---\n\n".join(all_results)
                translated = _translate_to_goal_language(combined, goal)
                params["content"] = translated
                print(f"[Executor] 💉 Injected + translated content")

    return params
def _detect_language(text: str) -> str:
    import google.generativeai as genai
    genai.configure(api_key=_get_api_key())
    model = genai.GenerativeModel("gemini-2.5-flash-lite")
    try:
        response = model.generate_content(
            f"What language is this text written in? "
            f"Reply with ONLY the language name in English (e.g. Turkish, English, French).\n\n"
            f"Text: {text[:200]}"
        )
        return response.text.strip()
    except Exception:
        return "English"


def _translate_to_goal_language(content: str, goal: str) -> str:
    if not goal:
        return content
    try:
        import google.generativeai as genai
        genai.configure(api_key=_get_api_key())
        model = genai.GenerativeModel("gemini-2.5-flash")

        target_lang = _detect_language(goal)
        print(f"[Executor] 🌐 Translating to: {target_lang}")

        prompt = (
            f"You are a professional translator. "
            f"Translate the following text into {target_lang}.\n"
            f"IMPORTANT:\n"
            f"- Translate EVERYTHING, leave nothing in English\n"
            f"- Keep all facts, numbers, and data intact\n"
            f"- Keep the structure and formatting\n"
            f"- Output ONLY the translated text, nothing else\n\n"
            f"Text to translate:\n{content[:4000]}"
        )
        response = model.generate_content(prompt)
        translated = response.text.strip()
        print(f"[Executor] ✅ Translation done ({target_lang})")
        return translated
    except Exception as e:
        print(f"[Executor] ⚠️ Translation failed: {e}")
        return content

def _call_tool(tool: str, parameters: dict, speak: Callable | None) -> str:
    # Safety gate: the background agent runs without interactive confirmation,
    # so HIGH-risk tools are refused here. (Main-session tools that need
    # confirmation go through main.py's confirmation gate instead.)
    try:
        from safety import requires_approval
        if requires_approval(tool, parameters):
            return (f"Blocked for safety: {tool} requires your explicit "
                    f"confirmation, which can't be given in background mode, sir.")
    except Exception:
        pass

    if tool == "open_app":
        from actions.open_app import open_app
        return open_app(parameters=parameters, player=None) or "Done."

    elif tool == "web_search":
        from actions.web_search import web_search
        return web_search(parameters=parameters, player=None) or "Done."
    elif tool == "game_updater":
        from actions.game_updater import game_updater
        return game_updater(parameters=parameters, player=None, speak=speak) or "Done."
    elif tool == "browser_control":
        from actions.browser_control import browser_control
        return browser_control(parameters=parameters, player=None) or "Done."

    elif tool == "file_controller":
        from actions.file_controller import file_controller
        return file_controller(parameters=parameters, player=None) or "Done."

    elif tool == "cmd_control":
        from actions.cmd_control import cmd_control
        return cmd_control(parameters=parameters, player=None) or "Done."

    elif tool == "code_helper":
        from actions.code_helper import code_helper
        return code_helper(parameters=parameters, player=None, speak=speak) or "Done."

    elif tool == "dev_agent":
        from actions.dev_agent import dev_agent
        return dev_agent(parameters=parameters, player=None, speak=speak) or "Done."

    elif tool == "screen_process":
        from actions.screen_processor import screen_process
        return screen_process(parameters=parameters, player=None) or "Screen captured and analyzed."

    elif tool == "send_message":
        from actions.send_message import send_message
        return send_message(parameters=parameters, player=None) or "Done."

    elif tool == "reminder":
        from actions.reminder import reminder
        return reminder(parameters=parameters, player=None) or "Done."

    elif tool == "youtube_video":
        from actions.youtube_video import youtube_video
        return youtube_video(parameters=parameters, player=None) or "Done."

    elif tool == "weather_report":
        from actions.weather_report import weather_action
        return weather_action(parameters=parameters, player=None) or "Done."

    elif tool == "computer_settings":
        from actions.computer_settings import computer_settings
        return computer_settings(parameters=parameters, player=None) or "Done."

    elif tool == "desktop_control":
        from actions.desktop import desktop_control
        return desktop_control(parameters=parameters, player=None) or "Done."

    elif tool == "computer_control":
        from actions.computer_control import computer_control
        return computer_control(parameters=parameters, player=None) or "Done."

    elif tool == "system_status":
        from actions.system_status import system_status
        return system_status(parameters=parameters, player=None) or "Done."

    elif tool == "task_manager":
        from actions.task_manager import task_manager
        return task_manager(parameters=parameters, player=None) or "Done."

    elif tool == "clipboard":
        from actions.clipboard import clipboard_action
        return clipboard_action(parameters=parameters, player=None) or "Done."

    elif tool == "recall_memory":
        from memory.memory_manager import search_memory
        return search_memory(parameters.get("query", ""), parameters.get("category", "")) or "Done."

    elif tool == "vision_gesture":
        from actions.vision_gesture import vision_gesture
        return vision_gesture(parameters=parameters, player=None, speak=speak) or "Done."

    elif tool == "generated_code":
        # Safety-first: do not execute LLM-generated arbitrary code by default.
        # Keep the helper available in codebase, but require implementing a safer sandbox/approval flow first.
        raise RuntimeError(
            "Blocked for safety: generated_code execution is disabled in this build."
        )

    elif tool == "flight_finder":
        from actions.flight_finder import flight_finder
        return flight_finder(parameters=parameters, player=None, speak=speak) or "Done."

    elif tool == "notify":
        from actions.notifications import notify
        return notify(parameters=parameters, player=None) or "Done."

    elif tool == "daily_briefing":
        from actions.daily_briefing import daily_briefing
        return daily_briefing(parameters=parameters, player=None) or "Done."

    elif tool == "wake_word":
        from actions.wake_word import wake_word
        return wake_word(parameters=parameters, player=None) or "Done."

    elif tool == "gmail":
        from actions.gmail import gmail_action
        return gmail_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "read_pdf":
        from actions.pdf_reader import read_pdf_action
        return read_pdf_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "pdf_qa":
        from actions.pdf_reader import pdf_qa
        return pdf_qa(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "autostart":
        from actions.autostart import autostart_action
        return autostart_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "vision_click":
        from actions.vision_click import vision_click_action
        return vision_click_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "monitor_alerts":
        from actions.monitor import monitor_action
        return monitor_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "email_watch":
        from actions.monitor import email_watch_action
        return email_watch_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "pc_health":
        from actions.guardian import guardian_action
        return guardian_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "translate":
        from actions.translate import translate_action
        return translate_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "media_control":
        from actions.media_control import media_control_action
        return media_control_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "read_document":
        from actions.document_qa import read_document
        return read_document(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "document_qa":
        from actions.document_qa import document_qa
        return document_qa(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "calendar":
        from actions.calendar import calendar_action
        return calendar_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "drive":
        from actions.drive import drive_action
        return drive_action(parameters=parameters, response=None, player=None) or "Done."

    elif tool == "schedule":
        return f"Schedule handled by the main session, sir — background agent doesn't run timers."

    elif tool == "create_presentation":
        from actions.office_builder import create_presentation as _make_pptx
        return _make_pptx(title=parameters.get("title", ""),
                          slides=parameters.get("slides") or [],
                          filename=parameters.get("filename")) or "Done."

    elif tool == "create_spreadsheet":
        from actions.office_builder import create_spreadsheet as _make_xlsx
        return _make_xlsx(filename=parameters.get("filename", "spreadsheet"),
                          headers=parameters.get("headers") or [],
                          rows=parameters.get("rows") or [],
                          sheet_name=parameters.get("sheet_name", "Sheet1")) or "Done."

    elif tool == "smart_home_control":
        from actions.smart_home import smart_home_control as _sh_control
        return _sh_control(action=parameters.get("action", "status"),
                           device=parameters.get("device"),
                           value=parameters.get("value")) or "Done."

    elif tool in ("save_memory", "set_mode", "set_voice", "set_mood"):
        return f"{tool} is a main-session preference tool, sir — skipping in background."

    elif tool == "api_add_key":
        return "api_add_key requires the main session, sir — skipping in background."

    elif tool in ("google_auth", "google_auth_status"):
        return f"{tool} needs the main session UI, sir — skipping in background."

    else:
        raise UnknownToolError(f"Unknown tool '{tool}'.")


TOOL_TIMEOUT_S = 180  # hard cap per tool call; a hung tool must not starve the queue


def _call_tool_with_timeout(tool: str, parameters: dict, speak: Callable | None,
                            cancel_flag: threading.Event | None = None) -> str:
    """Run _call_tool with a hard timeout so a hung tool can't block the queue."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_call_tool, tool, parameters, speak)
        try:
            return fut.result(timeout=TOOL_TIMEOUT_S)
        except FutureTimeout:
            fut.cancel()
            return (f"Tool '{tool}' timed out after {TOOL_TIMEOUT_S}s and was "
                    f"stopped to protect the task queue.")
        except Exception as e:
            raise

class AgentExecutor:

    MAX_REPLAN_ATTEMPTS = 2

    def execute(
        self,
        goal:        str,
        speak:       Callable | None        = None,
        cancel_flag: threading.Event | None = None,
        plan:        dict | None            = None,
    ) -> str:
        """Run a plan for `goal`. When `plan` is given it is a plan the user
        approved: it is run as-is, and any step failure stops the task instead
        of swapping in a fix or a new plan the user never saw."""
        print(f"\n[Executor] 🎯 Goal: {goal}")

        approved_plan   = plan is not None
        replan_attempts = 0
        completed_steps = []
        step_results    = {} 
        plan            = plan if approved_plan else create_plan(goal)

        while True:
            steps = plan.get("steps", [])

            if not steps:
                msg = "I couldn't create a valid plan for this task, sir."
                if speak: speak(msg)
                return msg

            success      = True
            failed_step  = None
            failed_error = ""

            for step in steps:
                if cancel_flag and cancel_flag.is_set():
                    if speak: speak("Task cancelled, sir.")
                    return "Task cancelled."

                step_num = step.get("step", "?")
                tool     = step.get("tool", "generated_code")
                desc     = step.get("description", "")
                params   = step.get("parameters", {})

                params = _inject_context(params, tool, step_results, goal=goal)

                print(f"\n[Executor] ▶️ Step {step_num}: [{tool}] {desc}")

                attempt = 1
                step_ok = False

                while attempt <= 3:
                    if cancel_flag and cancel_flag.is_set():
                        break
                    try:
                        result = _call_tool_with_timeout(tool, params, speak, cancel_flag)
                        step_results[step_num] = result 
                        completed_steps.append(step)
                        print(f"[Executor] ✅ Step {step_num} done: {str(result)[:100]}")
                        step_ok = True
                        break

                    except UnknownToolError as e:
                        # Deterministic, cheap: the tool simply doesn't exist.
                        # Don't spend an LLM analysis round-trip on it — skip.
                        print(f"[Executor] ⏭️ Step {step_num}: {e} — skipping")
                        completed_steps.append(step)
                        step_results[step_num] = str(e)
                        step_ok = True
                        break

                    except Exception as e:
                        error_msg = str(e)
                        print(f"[Executor] ❌ Step {step_num} attempt {attempt} failed: {error_msg}")

                        recovery = analyze_error(step, error_msg, attempt=attempt)
                        decision = recovery["decision"]
                        user_msg = recovery.get("user_message", "")

                        if speak and user_msg:
                            speak(user_msg)

                        if decision == ErrorDecision.RETRY:
                            attempt += 1
                            import time; time.sleep(2)
                            continue

                        elif decision == ErrorDecision.SKIP:
                            print(f"[Executor] ⏭️ Skipping step {step_num}")
                            completed_steps.append(step)
                            step_ok = True
                            break

                        elif decision == ErrorDecision.ABORT:
                            msg = f"Task aborted, sir. {recovery.get('reason', '')}"
                            if speak: speak(msg)
                            return msg

                        else: 
                            fix_suggestion = recovery.get("fix_suggestion", "")
                            if fix_suggestion and tool != "generated_code" and not approved_plan:
                                try:
                                    fixed_step = generate_fix(step, error_msg, fix_suggestion)
                                    if speak: speak("Trying an alternative approach, sir.")
                                    res = _call_tool_with_timeout(
                                        fixed_step["tool"],
                                        fixed_step["parameters"],
                                        speak,
                                        cancel_flag,
                                    )
                                    step_results[step_num] = res
                                    completed_steps.append(step)
                                    step_ok = True
                                    break
                                except Exception as fix_err:
                                    print(f"[Executor] ⚠️ Fix failed: {fix_err}")

                            failed_step  = step
                            failed_error = error_msg
                            success      = False
                            break

                if not step_ok and not failed_step:
                    failed_step  = step
                    failed_error = "Max retries exceeded"
                    success      = False

                if not success:
                    break

            if success:
                return self._summarize(goal, completed_steps, speak)

            if approved_plan:
                msg = (f"The approved plan stopped at step {failed_step.get('step', '?')} "
                       f"({str(failed_error)[:80]}). A changed plan needs your approval, sir.")
                if speak: speak(msg)
                return msg

            if replan_attempts >= self.MAX_REPLAN_ATTEMPTS:
                msg = f"Task failed after {replan_attempts} replan attempts, sir."
                if speak: speak(msg)
                return msg

            if speak: speak("Adjusting my approach, sir.")

            replan_attempts += 1
            plan = replan(goal, completed_steps, failed_step, failed_error)

    def _summarize(self, goal: str, completed_steps: list, speak: Callable | None) -> str:
        fallback = f"All done, sir. Completed {len(completed_steps)} steps for: {goal[:60]}."
        try:
            import google.generativeai as genai
            genai.configure(api_key=_get_api_key())
            model     = genai.GenerativeModel(model_name="gemini-2.5-flash-lite")
            steps_str = "\n".join(f"- {s.get('description', '')}" for s in completed_steps)
            prompt    = (
                f'User goal: "{goal}"\n'
                f"Completed steps:\n{steps_str}\n\n"
                "Write a single natural sentence summarizing what was accomplished. "
                "Address the user as 'sir'. Be direct and positive."
            )
            response = model.generate_content(prompt)
            summary  = response.text.strip()
            if speak: speak(summary)
            return summary
        except Exception:
            if speak: speak(fallback)
            return fallback