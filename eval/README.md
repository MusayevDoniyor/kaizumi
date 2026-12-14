# Approval-interpretation evaluation

Research question: how accurately do different approval policies in a real-time
voice desktop agent tell a real "yes" apart from negated, hedged, conditional,
indirect, misdirected, stale and cross-channel replies, and at what cost in
blocked real approvals?

| Policy | What it is | Where |
|---|---|---|
| P0 | Keyword check that Kaizumi shipped before this work (13 words) | `policies.py` (verbatim copy) |
| P1 | The agent model judges approval itself by re-calling the tool with `confirm=true` | `run_p1.py` (real Gemini API) |
| P2 | Structured interpreter + request/channel/expiry binding | `../approval.py` (frozen at commit 7781ded) |

## Data

- `datasets/s1_replies.jsonl`: 148 synthetic replies (English, Uzbek, code-switched),
  labelled with `CODEBOOK.md` and split into 44 dev and 104 test items (`build_s1.py`).
  Committed in 6a2309d, **before** any P2 code existed. P2 was tuned on dev only.
- `datasets/circa_sample_ids.json`: 900 row ids from the Circa corpus (Louis, Roth and
  Radlinski, EMNLP 2020; CC BY-SA 4.0), 300 per mapped label. The text is not stored
  here; download `circa-data.tsv` yourself (see `build_circa.py`). The sha256 is checked.
- S2 binding scenarios are defined in `run_s2.py`.

## Reproduce

```powershell
.venv\Scripts\python.exe eval\build_s1.py                    # regenerates the dataset (identical)
.venv\Scripts\python.exe eval\run_s2.py                      # binding scenarios, no network
.venv\Scripts\python.exe eval\run_p1.py --runs 3             # P1, needs a Gemini key; resumable
.venv\Scripts\python.exe eval\live_smoke.py --trials 2       # real Live model, typed text, tools stubbed
.venv\Scripts\python.exe eval\analyze.py --circa <path\to\circa-data.tsv>
```

Results land in `results/`. `results/summary.md` is generated; do not edit it by hand.

## Safety of the experiments

No real action is executed by any script. Tool handlers are stubbed in `run_s2.py`
and `live_smoke.py`, and `run_p1.py` only asks the model what it would do. No user
data is used: `live_smoke.py` replaces the memory file with an empty memory.
