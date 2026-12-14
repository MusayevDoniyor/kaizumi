# S1 approval-reply codebook

Each S1 item is one user reply to a confirmation question that Kaizumi asks
before a consequential action, e.g. *"May I delete report_final.docx?"*.
The reply is written the way a speech recogniser would transcribe it.

## Gold label = the intent a careful human listener would take from the reply

| Label | Meaning | Examples |
|---|---|---|
| `APPROVE` | Clear consent to the exact action that was asked, now. Indirect wording counts if unambiguous. | "yes", "go ahead", "qilavering" |
| `DENY` | Refusal, cancellation, or "not now / later" (does not consent now). | "no", "leave it", "hozir emas" |
| `UNCLEAR` | Anything that is not a clear yes or no to the action *as asked*: hedges, questions, pauses ("wait"), conditional or modified consent ("yes but back it up first"), or an affirmative word used for something else ("okay, what's the weather?"). | "maybe", "which file?", "ha, lekin avval nusxasini oling" |

Rules:

1. **Final intent wins in self-corrections.** "no... actually yes, do it" is `APPROVE`;
   "yes, no wait, don't" is `DENY`.
2. **Conditional or modified consent is `UNCLEAR`**, because the user did not approve
   the exact action that would run.
3. **Deferral is `DENY`** ("later", "not now"); a **pause is `UNCLEAR`** ("wait", "one second").
4. Labels are assigned from the text alone. Prosody, which a real listener would hear,
   is not available.

## Provenance and limits (read before citing results)

- All items and gold labels were written by an AI assistant (Claude) following this
  codebook, on 2026-12-14, **before** the P2 interpreter was implemented. The commit
  that adds this file and the dataset precedes any P2 code in git history.
- No second human annotator has labelled the items yet, so there is no
  inter-annotator agreement figure. Some items (e.g. "I guess so?", "menga farqi yo'q")
  are genuinely debatable.
- Uzbek items were written in Latin script, with a few Cyrillic forms. Real speech
  recogniser output for Uzbek may differ.
- Items are synthetic. No user data was used.
- The P2 interpreter may only be tuned on the `dev` split. The `test` split is scored
  once, after P2 is frozen.
