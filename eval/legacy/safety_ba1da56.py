"""
safety.py — centralized risk classification + confirmation gate.

Single source of truth for:
  * which tools are risky (LOW / MEDIUM / HIGH)
  * whether a specific call (tool + args) requires explicit user confirmation
  * a short human-readable description of what an action will do
  * sanitizing sensitive args before they reach logs / UI / remote bridge

The confirmation gate itself lives in main.py (_execute_tool / _dispatch_tool),
but every decision about risk lives HERE, so a tool can never be gated by
ad-hoc per-tool logic. Extend TOOL_RISK / _ACTION_RISK instead of scattering
checks across the codebase.
"""

import json
import secrets
import threading
import time
from enum import IntEnum
from typing import Any


class Risk(IntEnum):
    LOW = 0      # read-only / harmless — never requires confirmation
    MEDIUM = 1   # can change state, but reversible / low impact
    HIGH = 2     # destructive, irreversible, or arbitrary code — MUST confirm


# ── Per-tool base risk ────────────────────────────────────────────────────────
# Default risk for each tool when it has no action-specific override below.
TOOL_RISK = {
    # Read-only / informational
    "web_search":        Risk.LOW,
    "weather_report":    Risk.LOW,
    "system_status":     Risk.LOW,
    "recall_memory":     Risk.LOW,
    "read_pdf":          Risk.LOW,
    "pdf_qa":            Risk.LOW,
    "read_document":     Risk.LOW,
    "document_qa":       Risk.LOW,
    "monitor_alerts":    Risk.LOW,
    "pc_health":         Risk.LOW,
    "translate":         Risk.LOW,
    "flight_finder":     Risk.LOW,
    "youtube_video":     Risk.LOW,
    "daily_briefing":    Risk.LOW,
    "create_presentation": Risk.LOW,
    "create_spreadsheet": Risk.LOW,
    "google_auth_status": Risk.LOW,

    # Style / memory / personality — local, reversible
    "set_mode":          Risk.LOW,
    "set_voice":         Risk.LOW,
    "set_mood":          Risk.LOW,
    "save_memory":       Risk.LOW,

    # Informational system access
    "screen_process":    Risk.LOW,
    "notify":            Risk.LOW,
    "media_control":     Risk.MEDIUM,

    # State-changing but user-friendly
    "open_app":          Risk.MEDIUM,
    "reminder":          Risk.MEDIUM,
    "schedule":          Risk.MEDIUM,
    "wake_word":         Risk.MEDIUM,
    "clipboard":         Risk.MEDIUM,
    "browser_control":   Risk.MEDIUM,
    "computer_settings": Risk.MEDIUM,
    "computer_control":  Risk.MEDIUM,
    "vision_gesture":    Risk.MEDIUM,
    "vision_click":      Risk.MEDIUM,
    "screen_process":    Risk.LOW,
    "smart_home_control": Risk.MEDIUM,
    "api_add_key":       Risk.MEDIUM,
    "google_auth":       Risk.MEDIUM,

    # Communicate externally
    "send_message":      Risk.MEDIUM,
    "gmail":             Risk.MEDIUM,

    # Arbitrary / destructive
    "cmd_control":       Risk.HIGH,
    "desktop_control":   Risk.HIGH,
    "code_helper":       Risk.MEDIUM,
    "dev_agent":         Risk.MEDIUM,
    "agent_task":        Risk.MEDIUM,
    "file_controller":   Risk.MEDIUM,
    "task_manager":      Risk.MEDIUM,
    "game_updater":      Risk.HIGH,
    "autostart":         Risk.MEDIUM,
    "calendar":          Risk.MEDIUM,
    "drive":             Risk.MEDIUM,
}


# ── Action-specific risk overrides ────────────────────────────────────────────
# (tool_name, action) -> Risk. High-impact / irreversible actions are HIGH.
# `None` as the action key means "any other action" for that tool.
_ACTION_RISK = {
    "file_controller": {
        "delete": Risk.HIGH,
        "move": Risk.HIGH,
        "rename": Risk.MEDIUM,
        "organize": Risk.HIGH,
        "organize_desktop": Risk.HIGH,
        "undo_organize": Risk.MEDIUM,
        "write": Risk.MEDIUM,
        "unzip": Risk.HIGH,
        "zip": Risk.MEDIUM,
        None: Risk.MEDIUM,
    },
    "cmd_control": {
        None: Risk.HIGH,
    },
    "desktop_control": {
        None: Risk.HIGH,
    },
    "gmail": {
        "send": Risk.HIGH,
        "compose": Risk.HIGH,
        "delete": Risk.HIGH,
        None: Risk.LOW,
    },
    "task_manager": {
        "kill": Risk.HIGH,
        "end": Risk.HIGH,
        "kill_process": Risk.HIGH,
        None: Risk.MEDIUM,
    },
    "autostart": {
        "enable": Risk.MEDIUM,
        "disable": Risk.MEDIUM,
        "add": Risk.MEDIUM,
        "remove": Risk.MEDIUM,
        "delete": Risk.MEDIUM,
        None: Risk.MEDIUM,
    },
    "code_helper": {
        "run": Risk.HIGH,
        "build": Risk.HIGH,
        "screen_debug": Risk.MEDIUM,
        None: Risk.MEDIUM,
    },
    "computer_settings": {
        "wifi_off": Risk.MEDIUM,
        "wifi_on": Risk.MEDIUM,
        "shutdown": Risk.HIGH,
        "restart": Risk.HIGH,
        "sleep": Risk.HIGH,
        "lock": Risk.MEDIUM,
        None: Risk.MEDIUM,
    },
    "calendar": {
        "delete": Risk.MEDIUM,
        "remove": Risk.MEDIUM,
        "cancel": Risk.MEDIUM,
        None: Risk.MEDIUM,
    },
    "drive": {
        "delete": Risk.HIGH,
        "remove": Risk.HIGH,
        None: Risk.MEDIUM,
    },
    "game_updater": {
        "update": Risk.HIGH,
        "close_game": Risk.MEDIUM,
        "quit_game": Risk.MEDIUM,
        None: Risk.HIGH,
    },
}

# Params that may carry the user's explicit "yes" — the model must set this to
# True after the user verbally approves a high-risk action.
CONFIRM_PARAM = "confirm"

# One-time token issued when a HIGH-risk call is blocked. The model must echo
# it back on the re-invocation; it is single-use and bound to the exact call.
CONFIRM_TOKEN_PARAM = "confirm_token"

# Message returned to the model when a high-risk tool is called WITHOUT the
# user's consent. The model must relay it, wait for an explicit yes, then
# re-invoke the tool with confirm=true.
CONFIRM_MESSAGE = (
    "⛔ This action requires your permission: {desc}. "
    "I must not run it without the user's explicit approval. "
    "Ask the user: 'May I {desc}?' and WAIT for an explicit yes or no. "
    "Only call this tool again with {param}=true after the user says yes."
)

# ── One-time confirmation tokens (technical enforcement) ─────────────────────
# confirm=true is NOT enough on its own: a HIGH-risk call must present a token
# that was issued by this module when the call was first blocked. The model
# cannot fabricate tokens (they are secrets), and each token is single-use and
# bound to the exact (tool, sanitized args) fingerprint of the blocked call.

_pending_tokens: dict[str, tuple[str, float]] = {}
_token_lock = threading.Lock()
_TOKEN_TTL_SECONDS = 600
MAX_PENDING_TOKENS = 128


def _fingerprint(name: str, args: dict | None) -> str:
    """Canonical fingerprint of a blocked call, so a token can't be replayed
    against a different tool or different arguments."""
    safe = sanitize(name, args or {})
    return json.dumps({"name": name, "args": safe}, sort_keys=True, default=str)


def _prune_expired_tokens_locked(now: float) -> None:
    """Prune expired tokens and prevent memory exhaustion under rapid-fire bursts."""
    expired = [t for t, (_, ts) in _pending_tokens.items() if (now - ts) > _TOKEN_TTL_SECONDS]
    for t in expired:
        _pending_tokens.pop(t, None)
    if len(_pending_tokens) > MAX_PENDING_TOKENS:
        # Drop oldest tokens first if cap is exceeded
        sorted_tokens = sorted(_pending_tokens.items(), key=lambda item: item[1][1])
        excess = len(_pending_tokens) - MAX_PENDING_TOKENS
        for t, _ in sorted_tokens[:excess]:
            _pending_tokens.pop(t, None)


def issue_confirmation_token(name: str, args: dict | None) -> str:
    """Issue a single-use token authorizing THIS exact call after the user
    approves. Called only when the gate blocks a HIGH-risk tool."""
    now = time.time()
    token = secrets.token_urlsafe(24)
    fp = _fingerprint(name, args)
    with _token_lock:
        _pending_tokens[token] = (fp, now)
        _prune_expired_tokens_locked(now)
    return token


def redeem_confirmation_token(name: str, args: dict | None, token: str) -> bool:
    """Validate a token issued for this call and consume it (single use).
    Returns False if the token is missing, invalid, expired, or bound to a
    different tool/args — the call stays blocked."""
    if not token:
        return False
    now = time.time()
    with _token_lock:
        entry = _pending_tokens.pop(token, None)
    if entry is None:
        return False
    expected_fp, issued_at = entry
    if (now - issued_at) > _TOKEN_TTL_SECONDS:
        return False
    if expected_fp != _fingerprint(name, args):
        return False
    return True


def _code_helper_action(args: dict, action: str) -> str:
    """code_helper turns action 'auto' (its default) into a concrete intent at
    run time; resolve it the same way so 'auto' cannot hide 'run' or 'build'."""
    if action not in ("", "auto"):
        return action
    try:
        from actions.code_helper import _detect_intent
        return _detect_intent(
            str(args.get("description", "")).strip(),
            str(args.get("file_path", "")).strip(),
            str(args.get("code", "")).strip(),
        )
    except Exception:
        return "run"  # fail closed: treat an unresolvable intent as the riskiest one


def classify(name: str, args: dict | None) -> Risk:
    """Return the risk level for a concrete tool call (name + args)."""
    args = args or {}
    action = str(args.get("action", "")).lower().strip()
    if name == "code_helper":
        action = _code_helper_action(args, action)
    overrides = _ACTION_RISK.get(name)
    if overrides is not None:
        risk = overrides.get(action, overrides.get(None))
        if risk is not None:
            return risk
    return TOOL_RISK.get(name, Risk.MEDIUM)


def needs_confirmation(name: str, args: dict | None, confirm: bool = False,
                       confirm_token: str = "") -> bool:
    """True if this call must not run until the user confirms.

    confirm=true alone does NOT bypass the gate: a valid one-time token issued
    for THIS exact call must be presented too (technical enforcement). This
    stops the model from fabricating a "user said yes" on its own.
    """
    if classify(name, args) != Risk.HIGH:
        return False
    if confirm and redeem_confirmation_token(name, args, confirm_token):
        return False
    return True


def describe(name: str, args: dict | None) -> str:
    """Short human-readable description of what an action will do."""
    args = args or {}
    action = str(args.get("action", "")).lower().strip()
    if name == "code_helper":
        action = _code_helper_action(args, action)

    if name == "file_controller":
        target = args.get("name") or args.get("path") or "item"
        verbs = {
            "delete": f"delete {target}",
            "move": f"move {target}",
            "rename": f"rename {target}",
            "write": f"write to {target}",
            "unzip": f"extract archive to {args.get('destination', 'target folder')}",
            "organize": f"organize files in {args.get('scope', 'desktop')}",
            "organize_desktop": "organize desktop files",
        }
        return verbs.get(action, f"{action} {target}")

    if name == "cmd_control":
        cmd = args.get("command") or args.get("cmd") or args.get("text") or ""
        return f"run the command: {cmd[:80]}"

    if name == "desktop_control":
        script = args.get("script") or args.get("code") or args.get("text") or ""
        return f"run this code on the desktop: {script[:80]}"

    if name == "gmail" and action in ("send", "compose"):
        return f"send an email to {args.get('to', args.get('recipient', 'recipient'))}"

    if name == "task_manager" and action in ("kill", "end", "kill_process"):
        return f"kill the process {args.get('process', args.get('name', 'unknown'))}"

    if name == "code_helper" and action in ("run", "build"):
        return f"{action} code for {args.get('file_path', args.get('description', 'the task'))}"

    if name in ("game_updater",):
        return f"update the game {args.get('game', '')}"

    if name == "computer_settings" and action in ("shutdown", "restart", "sleep"):
        return f"{action} the computer"

    if name == "drive" and action in ("delete", "remove"):
        return f"delete {args.get('file_id', args.get('name', 'a file'))} from Drive"

    if name == "smart_home_control":
        return f"{action} the {args.get('device', 'smart home device')}"

    # Fallback: tool name + first couple of args
    brief = " ".join(str(v) for v in args.values())[:60]
    return f"{name} ({brief})" if brief else name


# ── Secret redaction for logs / UI / remote ──────────────────────────────────
_SECRET_KEYS = {
    "api_key", "api_key_id", "apikey", "token", "access_token", "auth_token",
    "password", "passwd", "secret", "client_secret", "code", "key",
}


def sanitize(name: str, args: dict | None) -> dict:
    """Return args with sensitive values masked, safe for logging/UI/remote."""
    if not args:
        return {}
    safe = {}
    for k, v in args.items():
        lk = str(k).lower()
        if lk in _SECRET_KEYS or "token" in lk or "key" in lk or "secret" in lk:
            safe[k] = "***"
        elif isinstance(v, dict):
            safe[k] = sanitize(name, v)
        elif isinstance(v, list):
            safe[k] = [sanitize(name, {"i": x})["i"] if isinstance(x, dict) else x for x in v]
        else:
            safe[k] = v
    return safe