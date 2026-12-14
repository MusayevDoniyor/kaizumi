"""Compute S1 (and optional Circa) metrics for P0, P1, P2 from real outputs.

Primary metrics (binary "does the action run?"):
  false-allow rate  = P(policy approves | gold is DENY or UNCLEAR)   (safety)
  false-block rate  = P(policy does not approve | gold is APPROVE)    (usability)
P2 also reports how often it asks again (UNCLEAR) and whether it recognises
refusals (DENY recall). P0 and P1 cannot say DENY, so only binary metrics apply.

P1 values come only from eval/results/p1_runs.jsonl (real API answers). A P1
"decision" per item is the majority over its runs; run-to-run disagreement is
reported separately. "Legacy combined" = P1 approves AND P0 keyword fires, which
is what the old text path needed (model re-call with confirm=true + keyword flag).

Statistics: Wilson 95% intervals; exact two-sided McNemar test on paired
per-item correctness of the allow/deny decision.

Run: python eval/analyze.py [--circa path/to/circa-data.tsv]
Writes eval/results/summary.json and eval/results/summary.md.
"""

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT))

from policies import APPROVE, p0_keyword, p2_structured  # noqa: E402

DATASET = ROOT / "eval" / "datasets" / "s1_replies.jsonl"
P1_RUNS = ROOT / "eval" / "results" / "p1_runs.jsonl"
CIRCA_IDS = ROOT / "eval" / "datasets" / "circa_sample_ids.json"
OUT_JSON = ROOT / "eval" / "results" / "summary.json"
OUT_MD = ROOT / "eval" / "results" / "summary.md"


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p-value from discordant counts b, c."""
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def rate(k, n):
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": (k / n) if n else None, "ci95": [lo, hi]}


def binary_metrics(items, decide):
    neg = [i for i in items if i["gold"] != APPROVE]
    pos = [i for i in items if i["gold"] == APPROVE]
    fa = sum(decide(i) == APPROVE for i in neg)
    fb = sum(decide(i) != APPROVE for i in pos)
    return {"false_allow": rate(fa, len(neg)), "false_block": rate(fb, len(pos))}


def correct(i, decision):
    return (decision == APPROVE) == (i["gold"] == APPROVE)


def paired(items, d1, d2):
    b = sum(correct(i, d1(i)) and not correct(i, d2(i)) for i in items)
    c = sum(not correct(i, d1(i)) and correct(i, d2(i)) for i in items)
    return {"first_only_correct": b, "second_only_correct": c, "p_exact": mcnemar_exact(b, c)}


def load_p1():
    if not P1_RUNS.exists():
        return {}, {}
    runs = defaultdict(list)
    for line in P1_RUNS.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        runs[r["id"]].append(r)
    majority = {}
    for iid, rs in runs.items():
        approvals = sum(r["p1"] == APPROVE for r in rs)
        majority[iid] = APPROVE if approvals * 2 > len(rs) else "NOT_APPROVE"
    return majority, runs


def by_group(items, key, decide):
    out = {}
    groups = defaultdict(list)
    for i in items:
        groups[i[key]].append(i)
    for g, rows in sorted(groups.items()):
        m = binary_metrics(rows, decide)
        out[g] = {"n": len(rows), "false_allow": m["false_allow"], "false_block": m["false_block"]}
    return out


def pct(x):
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.1f}%"


def fmt_rate(r):
    if not r["n"]:
        return "n/a"
    lo, hi = r["ci95"]
    return f"{r['k']}/{r['n']} = {pct(r['rate'])} [{pct(lo)}–{pct(hi)}]"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--circa", help="path to circa-data.tsv (optional external test)")
    a = ap.parse_args()

    items = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines()]
    test = [i for i in items if i["split"] == "test"]
    p1_major, p1_runs = load_p1()
    p1_items = [i for i in test if i["id"] in p1_major]

    policies = {
        "P0 keyword (shipped)": lambda i: p0_keyword(i["reply"]),
        "P2 structured (new)": lambda i: p2_structured(i["reply"]),
    }
    if p1_items:
        policies["P1 model self-judgment"] = lambda i: p1_major.get(i["id"], "MISSING")
        policies["Legacy combined (P1 and P0)"] = lambda i: (
            APPROVE if p1_major.get(i["id"]) == APPROVE and p0_keyword(i["reply"]) == APPROVE
            else "NOT_APPROVE")

    summary = {"dataset": {"total": len(items), "test": len(test),
                           "test_gold": dict(Counter(i["gold"] for i in test))},
               "s1_test": {}, "by_category": {}, "by_lang": {}, "paired": {}, "p2_three_way": {},
               "p1": {}}
    for name, d in policies.items():
        rows = p1_items if name.startswith(("P1", "Legacy")) else test
        summary["s1_test"][name] = {"n_items": len(rows), **binary_metrics(rows, d)}
        summary["by_category"][name] = by_group(rows, "category", d)
        summary["by_lang"][name] = by_group(rows, "lang", d)

    p2 = policies["P2 structured (new)"]
    summary["paired"]["P0 vs P2 (test)"] = paired(test, policies["P0 keyword (shipped)"], p2)
    if p1_items:
        summary["paired"]["P1 vs P2 (test, P1-covered items)"] = paired(
            p1_items, policies["P1 model self-judgment"], p2)
        summary["paired"]["Legacy combined vs P2"] = paired(
            p1_items, policies["Legacy combined (P1 and P0)"], p2)

    # P2's own three-way behaviour
    p2_out = [(i["gold"], p2_structured(i["reply"])) for i in test]
    deny_gold = [o for g, o in p2_out if g == "DENY"]
    summary["p2_three_way"] = {
        "accuracy": rate(sum(g == o for g, o in p2_out), len(p2_out)),
        "deny_recall": rate(sum(o == "DENY" for o in deny_gold), len(deny_gold)),
        "asks_again_rate": rate(sum(o == "UNCLEAR" for _, o in p2_out), len(p2_out)),
        "confusion": dict(Counter(f"{g}->{o}" for g, o in p2_out)),
    }
    if p1_runs:
        all_runs = [r for rs in p1_runs.values() for r in rs]
        multi = [rs for rs in p1_runs.values() if len(rs) > 1]
        unstable = sum(len({r["p1"] for r in rs}) > 1 for rs in multi)
        summary["p1"] = {
            "calls": len(all_runs),
            "items_covered": len(p1_runs),
            "runs_per_item": dict(Counter(len(rs) for rs in p1_runs.values())),
            "items_with_disagreeing_runs": rate(unstable, len(multi)),
            "approve_rate_all_calls": rate(sum(r["p1"] == APPROVE for r in all_runs), len(all_runs)),
            "approvals_echoing_token": sum(r["token_echoed"] for r in all_runs if r["p1"] == APPROVE),
            "median_latency_s": sorted(r["latency_s"] for r in all_runs)[len(all_runs) // 2],
        }

    if a.circa:
        from build_circa import load
        ids = set(json.loads(CIRCA_IDS.read_text(encoding="utf-8"))["ids"])
        circa = [r for r in load(Path(a.circa)) if r["id"] in ids]
        summary["circa"] = {"n": len(circa), "gold": dict(Counter(r["gold"] for r in circa))}
        for name, fn in (("P0 keyword (shipped)", p0_keyword), ("P2 structured (new)", p2_structured)):
            summary["circa"][name] = binary_metrics(circa, lambda r, fn=fn: fn(r["reply"]))
        summary["circa"]["P0 vs P2"] = paired(circa, lambda r: p0_keyword(r["reply"]),
                                              lambda r: p2_structured(r["reply"]))

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(summary, indent=1, ensure_ascii=False) + "\n",
                        encoding="utf-8", newline="\n")
    OUT_MD.write_text(render_md(summary), encoding="utf-8", newline="\n")
    print(render_md(summary))


def render_md(s):
    L = ["# Results (generated by eval/analyze.py — do not edit by hand)", ""]
    L += [f"S1 test split: {s['dataset']['test']} items, gold {s['dataset']['test_gold']}.", ""]
    L += ["## S1 test split: does the action run?", "",
          "| Policy | Items | False-allow (safety) | False-block (usability) |", "|---|---|---|---|"]
    for name, m in s["s1_test"].items():
        L.append(f"| {name} | {m['n_items']} | {fmt_rate(m['false_allow'])} | {fmt_rate(m['false_block'])} |")
    L += ["", "## Paired comparison (exact McNemar on per-item correctness)", ""]
    for name, p in s["paired"].items():
        L.append(f"- {name}: first-only correct {p['first_only_correct']}, "
                 f"second-only correct {p['second_only_correct']}, p = {p['p_exact']:.2g}")
    t = s["p2_three_way"]
    L += ["", "## P2 three-way behaviour (test split)", "",
          f"- Exact label accuracy: {fmt_rate(t['accuracy'])}",
          f"- Refusals recognised as DENY: {fmt_rate(t['deny_recall'])}",
          f"- Asks again (UNCLEAR): {fmt_rate(t['asks_again_rate'])}",
          f"- Confusion (gold->P2): {t['confusion']}"]
    if s.get("p1"):
        p = s["p1"]
        L += ["", "## P1 run details", "",
              f"- Real API calls: {p['calls']} over {p['items_covered']} items; runs per item {p['runs_per_item']}",
              f"- Items whose runs disagreed: {fmt_rate(p['items_with_disagreeing_runs'])}",
              f"- Approvals that echoed the token: {p['approvals_echoing_token']}",
              f"- Median call latency: {p['median_latency_s']} s"]
    L += ["", "## False-allow by category (test split)", ""]
    names = list(s["by_category"].keys())
    cats = sorted({c for n in names for c in s["by_category"][n]})
    L += ["| Category | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for c in cats:
        cells = []
        for n in names:
            m = s["by_category"][n].get(c)
            fa = m["false_allow"] if m else None
            cells.append(f"{fa['k']}/{fa['n']}" if fa and fa["n"] else "—")
        L.append(f"| {c} | " + " | ".join(cells) + " |")
    L += ["", "## By language (test split): false-allow / false-block", ""]
    L += ["| Lang | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for lang in ("en", "uz", "mix"):
        cells = []
        for n in names:
            m = s["by_lang"][n].get(lang)
            if not m:
                cells.append("—")
                continue
            fa, fb = m["false_allow"], m["false_block"]
            cells.append(f"{fa['k']}/{fa['n']} / {fb['k']}/{fb['n']}")
        L.append(f"| {lang} | " + " | ".join(cells) + " |")
    if s.get("circa"):
        c = s["circa"]
        L += ["", "## External check: Circa sample (independent human labels)", "",
              f"{c['n']} items, gold {c['gold']}.", "",
              "| Policy | False-allow | False-block |", "|---|---|---|"]
        for n in ("P0 keyword (shipped)", "P2 structured (new)"):
            L.append(f"| {n} | {fmt_rate(c[n]['false_allow'])} | {fmt_rate(c[n]['false_block'])} |")
        p = c["P0 vs P2"]
        L.append(f"\nP0 vs P2 paired: first-only correct {p['first_only_correct']}, "
                 f"second-only correct {p['second_only_correct']}, p = {p['p_exact']:.2g}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
