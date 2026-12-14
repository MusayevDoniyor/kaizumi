"""Approval-detection policies compared in the study.

P0  keyword policy: the detector Kaizumi shipped before this work (main.py at
    commit ba1da56, lines 1489 and 2626): any reply containing one of 13 words
    sets the "human confirmed" flag. It can only say approve / not approve.
P1  model self-judgment: the agent model decides by re-calling the tool with
    confirm=true (see eval/run_p1.py; needs the Gemini API).
P2  structured interpreter: approval.interpret_reply (frozen at commit 7781ded).
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from approval import interpret_reply  # noqa: E402

APPROVE, DENY, UNCLEAR = "APPROVE", "DENY", "UNCLEAR"

# Verbatim from main.py @ ba1da56.
_P0_AFFIRMATIVE = {"yes", "yeah", "yep", "sure", "ok", "okay", "proceed", "allow",
                   "approve", "ha", "albatta", "evet", "olur"}


def p0_keyword(reply: str) -> str:
    words = set(re.findall(r"\w+", (reply or "").lower()))
    return APPROVE if words & _P0_AFFIRMATIVE else UNCLEAR


def p2_structured(reply: str) -> str:
    return interpret_reply(reply).value
