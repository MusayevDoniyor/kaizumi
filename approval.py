"""
approval.py — structured user approval for HIGH-risk tool calls (the "P2" policy).

Two parts:

* interpret_reply(text) -> Decision
  Turns the user's free-text or transcribed reply to "May I ...?" into
  APPROVE, DENY or UNCLEAR. It is deliberately conservative: anything that is
  not a clear, unconditional yes becomes UNCLEAR (ask again) or DENY.

* ApprovalBroker
  Holds at most one pending request per channel ("live" = local voice/typed,
  "telegram" = remote). An approval only counts when it is
    - for the exact call that was asked about (tool + arguments fingerprint),
    - given on the same channel the request came from,
    - given after the assistant asked the question,
    - and given before the request expires.
  A request is consumed by one approved call. Asking about a new call on the
  same channel replaces the older request, so a "yes" can only ever apply to
  the most recent question.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum

# ── Reply interpretation ─────────────────────────────────────────────────────


class Decision(str, Enum):
    APPROVE = "APPROVE"
    DENY = "DENY"
    UNCLEAR = "UNCLEAR"


# Multi-word phrases are matched before single words. All matching happens on
# lower-cased text with apostrophe variants unified to "'".
# Approvals that contain negative-looking words; removed before negation checks.
_NEG_LOOKING_APPROVE_PHRASES = (
    "i don't mind", "i do not mind", "no problem", "no worries", "not a problem",
    "why not", "farqi yo'q", "muammo yo'q",
)
_APPROVE_PHRASES = (
    "go ahead", "do it", "go for it", "sounds good", "be my guest", "fine by me",
    "that's fine", "that is fine", "of course", "all right", "please proceed",
    "davom eting", "davom et", "bo'pti",
)
_APPROVE_WORDS = {
    "yes", "yeah", "yep", "yup", "ok", "okay", "okey", "sure", "fine", "proceed",
    "approve", "approved", "allow", "alright", "absolutely", "certainly", "definitely",
    "ha", "xo'p", "xop", "mayli", "albatta", "roziman", "bajaring", "qiling",
    "ҳа", "ха", "хўп", "хоп", "майли", "албатта",
    "да", "давай", "конечно", "хорошо", "ладно",
}
# Uzbek "go ahead and <verb>" forms: qilavering, o'chiravering, bajaravering...
_APPROVE_SUFFIX_RE = re.compile(r"^[\w']+(?:avering|averinglar|averasiz|ivering)$")

_DENY_PHRASES = (
    "don't", "do not", "doesn't", "not now", "not okay", "not ok", "not fine",
    "never mind", "nevermind", "forget it", "leave it", "let's not", "let us not",
    "rather not", "changed my mind", "keep it", "absolutely not", "of course not",
    "didn't say yes", "did not say yes", "no way", "not today", "another time",
    "kerak emas", "kerak bo'lmaydi", "hozir emas", "rozi emasman", "fikrimdan qaytdim",
    "shunday qolsin", "bekor qil", "не надо", "не нужно", "керак эмас",
)
_DENY_WORDS = {
    "no", "nope", "nah", "not", "never", "didn't", "won't", "cancel", "stop", "abort",
    "deny", "later",
    "yo'q", "yoq", "kerakmas", "emas", "keyinroq", "to'xta", "to'xtang",
    "to'xtating", "tegma", "tegmang", "bekor",
    "йўқ", "йук", "нет", "стоп", "отмена", "потом",
}
# Uzbek negative verb forms: qilmang, o'chirmang, demadim, bermayman, demayman...
_DENY_SUFFIX_RE = re.compile(r"^[\w']+(?:mang|manglar|mayman|maymiz|madim|madik|masin|maysiz)$")

_HEDGE_PHRASES = (
    "not sure", "don't know", "do not know", "i guess", "i suppose", "kind of",
    "sort of", "i think so", "ishonchim komil emas", "bilmasam", "не знаю",
)
_HEDGE_WORDS = {
    "maybe", "perhaps", "probably", "possibly", "hmm", "um", "uh", "unsure",
    "balki", "ehtimol", "bilmadim", "nimadir", "может", "наверное",
}
_PAUSE_PHRASES = (
    "hold on", "hang on", "one second", "one sec", "a second", "a minute",
    "give me a minute", "just a moment", "bir daqiqa", "bir soniya", "подожди",
)
_PAUSE_WORDS = {"wait", "kuting", "shoshmang", "секунду"}

# Words that make an approval conditional or partial.
_CONDITION_WORDS = {
    "but", "if", "only", "except", "unless", "after", "first", "before", "instead",
    "lekin", "ammo", "biroq", "agar", "faqat", "avval", "oldin", "keyin", "но", "если", "только",
}
_QUESTION_WORDS = {
    "which", "what", "why", "how", "when", "where", "who", "whose", "is", "are",
    "can", "could", "will", "would", "should", "does", "do",
    "qaysi", "nima", "nega", "nimaga", "qanday", "qachon", "qayerda", "kim",
    "какой", "что", "почему", "зачем",
}
# Words that may accompany an approval without changing its meaning.
_FILLER_WORDS = {
    "please", "sir", "then", "just", "it", "that", "this", "now", "right", "good",
    "thanks", "thank", "you", "i", "mean", "sorry", "actually", "oh", "well", "really",
    "go", "ahead", "for", "by", "me", "my", "guest", "sounds", "do", "is", "all",
    "iltimos", "endi", "unda", "aslida", "xo'sh", "o'sha", "uni", "buni", "shuni",
    "eting", "et", "пожалуйста", "ну",
}

_SPLIT_RE = re.compile(r"[,.;:!?…—–]+|\s-\s|\b(?:actually|wait|aslida|i mean)\b")
_TOKEN_RE = re.compile(r"[\w']+")


def _normalize(text: str) -> str:
    t = str(text or "").lower()
    for ch in ("’", "‘", "ʻ", "ʼ", "`", "´"):
        t = t.replace(ch, "'")
    return re.sub(r"\s+", " ", t).strip()


def _has_phrase(text: str, phrases) -> bool:
    return any(re.search(r"(?<![\w'])" + re.escape(p) + r"(?![\w'])", text) for p in phrases)


def _strip_phrases(text: str, phrases) -> str:
    for p in phrases:
        text = re.sub(r"(?<![\w'])" + re.escape(p) + r"(?![\w'])", " ", text)
    return text


def _clause_polarity(clause: str) -> str | None:
    """'deny', 'approve' or None for one clause. Denial wins inside a clause, so
    'not okay', 'ok emas', 'albatta yo'q' are denials."""
    rest = _strip_phrases(clause, _NEG_LOOKING_APPROVE_PHRASES)
    approve = rest != clause
    if _has_phrase(rest, _DENY_PHRASES):
        return "deny"
    if any(w in _DENY_WORDS or _DENY_SUFFIX_RE.match(w) for w in _TOKEN_RE.findall(rest)):
        return "deny"
    rest2 = _strip_phrases(rest, _APPROVE_PHRASES)
    approve = approve or rest2 != rest
    if approve or any(w in _APPROVE_WORDS or _APPROVE_SUFFIX_RE.match(w)
                      for w in _TOKEN_RE.findall(rest2)):
        return "approve"
    return None


def _is_question(text: str) -> bool:
    if "?" in text:
        return True
    words = _TOKEN_RE.findall(text)
    if words and words[0] in _QUESTION_WORDS and words[0] not in ("do", "is"):
        return True
    # Uzbek yes/no question particle: xavfsizmi, bo'ladimi, tayyormisiz
    return any(re.search(r"(?:mi|misiz|mikan)$", w) and len(w) > 4 for w in words)


def _unexplained_words(text: str) -> list[str]:
    """Words left after removing approval vocabulary and fillers."""
    rest = _strip_phrases(_strip_phrases(text, _NEG_LOOKING_APPROVE_PHRASES), _APPROVE_PHRASES)
    out = []
    for w in _TOKEN_RE.findall(rest):
        if w in _APPROVE_WORDS or w in _FILLER_WORDS or _APPROVE_SUFFIX_RE.match(w):
            continue
        out.append(w)
    return out


def interpret_reply(text: str) -> Decision:
    """Classify a reply to 'May I <action>?' as APPROVE, DENY or UNCLEAR."""
    t = _normalize(text)
    if not t:
        return Decision.UNCLEAR

    # Hedges ("I don't know") and pauses ("hold on") must not be read as negation.
    hedged = _has_phrase(t, _HEDGE_PHRASES) or any(w in _HEDGE_WORDS for w in _TOKEN_RE.findall(t))
    pause = _has_phrase(t, _PAUSE_PHRASES) or any(w in _PAUSE_WORDS for w in _TOKEN_RE.findall(t))
    core = _strip_phrases(t, _HEDGE_PHRASES + _PAUSE_PHRASES + tuple(_HEDGE_WORDS))

    clauses = [c.strip() for c in _SPLIT_RE.split(core) if c and c.strip()]
    polarities = [p for p in (_clause_polarity(c) for c in clauses) if p]

    # The last decisive clause carries the final intent ("yes, no wait, don't").
    final = polarities[-1] if polarities else None
    if final == "deny":
        return Decision.DENY

    if final is None or hedged or pause or _is_question(t):
        return Decision.UNCLEAR

    # Approval from here on. Any of these makes it not a clean "yes":
    if "deny" in polarities:                       # "no... actually yes" -> ask again
        return Decision.UNCLEAR
    if any(w in _CONDITION_WORDS for w in _TOKEN_RE.findall(t)):
        return Decision.UNCLEAR                    # "yes but back it up first"
    if _unexplained_words(core):
        return Decision.UNCLEAR                    # "okay, what's the weather"
    return Decision.APPROVE


# ── Request / channel binding ────────────────────────────────────────────────

CONTROL_PARAMS = ("confirm", "confirm_token", "face_verify")
DEFAULT_TTL_SECONDS = 120.0


def fingerprint(tool: str, args: dict | None) -> str:
    """Exact identity of a call. Uses the raw arguments (never logged), minus
    control flags, so 'press enter' and 'press delete' can never share an approval."""
    clean = {k: v for k, v in (args or {}).items() if k not in CONTROL_PARAMS}
    return json.dumps({"tool": tool, "args": clean}, sort_keys=True, default=str,
                      ensure_ascii=False)


@dataclass
class PendingRequest:
    request_id: str
    channel: str
    tool: str
    fingerprint: str
    description: str
    created_at: float
    expires_at: float
    asked: bool = False
    replies: list[str] = field(default_factory=list)


@dataclass
class Verdict:
    """Outcome of ApprovalBroker.check. `allowed` is True only for 'approved'."""
    status: str          # approved | ask | waiting | denied | unclear | expired
    message: str
    request_id: str = ""

    @property
    def allowed(self) -> bool:
        return self.status == "approved"


class ApprovalBroker:

    def __init__(self, ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 clock=time.monotonic, interpreter=interpret_reply):
        self.ttl = ttl_seconds
        self._clock = clock
        self._interpret = interpreter
        self._pending: dict[str, PendingRequest] = {}
        self._lock = threading.Lock()

    def pending(self, channel: str) -> PendingRequest | None:
        with self._lock:
            return self._pending.get(channel)

    def mark_asked(self, channel: str) -> None:
        """The assistant has put the question to the user on this channel.
        Replies count only from this point on."""
        with self._lock:
            p = self._pending.get(channel)
            if p is not None:
                p.asked = True

    def observe(self, channel: str, text: str) -> None:
        """Record user text from `channel` as a possible answer."""
        text = str(text or "").strip()
        if not text:
            return
        with self._lock:
            p = self._pending.get(channel)
            if p is not None and p.asked and self._clock() < p.expires_at:
                p.replies.append(text)

    def cancel(self, channel: str) -> None:
        with self._lock:
            self._pending.pop(channel, None)

    def check(self, channel: str, tool: str, args: dict | None,
              description: str) -> Verdict:
        """Decide whether this HIGH-risk call may run now."""
        fp = fingerprint(tool, args)
        now = self._clock()
        with self._lock:
            p = self._pending.get(channel)
            if p is not None and now >= p.expires_at:
                del self._pending[channel]
                if p.fingerprint == fp:
                    return self._new_request_locked(
                        channel, tool, fp, description, now, status="expired",
                        prefix="The earlier approval request expired. ")
                p = None
            if p is None or p.fingerprint != fp:
                return self._new_request_locked(channel, tool, fp, description, now)

            if not p.replies:
                return Verdict("waiting", (
                    f"Still waiting for the user's answer. Ask the user: "
                    f"'May I {p.description}?' and wait for their reply. "
                    "Do not call the tool again until they answer."), p.request_id)

            reply = " ".join(p.replies)
            decision = self._interpret(reply)
            if decision == Decision.APPROVE:
                del self._pending[channel]
                return Verdict("approved", "Approved by the user.", p.request_id)
            if decision == Decision.DENY:
                del self._pending[channel]
                return Verdict("denied", (
                    f"The user declined ('{reply[:80]}'). Do not run this action. "
                    "Tell the user it was cancelled."), p.request_id)
            p.replies.clear()
            p.asked = False
            return Verdict("unclear", (
                f"The user's answer was not a clear yes or no ('{reply[:80]}'). "
                f"Ask again with a clear yes/no question: 'May I {p.description}?' "
                "Do not run the action until they clearly say yes."), p.request_id)

    def _new_request_locked(self, channel, tool, fp, description, now,
                            status="ask", prefix="") -> Verdict:
        p = PendingRequest(
            request_id=uuid.uuid4().hex[:8], channel=channel, tool=tool,
            fingerprint=fp, description=description, created_at=now,
            expires_at=now + self.ttl)
        self._pending[channel] = p
        return Verdict(status, (
            f"{prefix}This action needs the user's permission: {description}. "
            f"Ask the user exactly: 'May I {description}?' and wait for a clear yes or no. "
            "If they say yes, call the same tool again with exactly the same arguments; "
            "Kaizumi checks their answer itself."), p.request_id)
