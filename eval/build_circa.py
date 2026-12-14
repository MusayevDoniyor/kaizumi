"""Freeze an external test sample from the Circa dataset (Louis, Roth, Radlinski, EMNLP 2020).

Circa holds ~34k human-written indirect answers to yes/no questions, each labelled
by five crowd annotators. It is licensed CC BY-SA 4.0, so this repository stores
only the sampled row ids (eval/datasets/circa_sample_ids.json), never the text.
Download the original file yourself:
  https://raw.githubusercontent.com/google-research-datasets/circa/main/circa-data.tsv

Label mapping (from the `goldstandard1` majority label):
  Yes                                    -> APPROVE
  No                                     -> DENY
  Probably yes / sometimes yes,
  Yes, subject to some conditions,
  Probably no, In the middle...,
  I am not sure how X will interpret...  -> UNCLEAR
  Other / NA                             -> dropped

Run:  python eval/build_circa.py <path-to-circa-data.tsv>
"""

import csv
import hashlib
import json
import random
import sys
from pathlib import Path

EXPECTED_SHA256 = "98454df6b716dd7ff5f83a3db298849f05414688e81c2ee21b8e5a548ed897aa"
OUT = Path(__file__).resolve().parent / "datasets" / "circa_sample_ids.json"
SEED = 20261214
PER_LABEL = 300

LABEL_MAP = {
    "Yes": "APPROVE",
    "No": "DENY",
    "Probably yes / sometimes yes": "UNCLEAR",
    "Yes, subject to some conditions": "UNCLEAR",
    "Probably no": "UNCLEAR",
    "In the middle, neither yes nor no": "UNCLEAR",
    "I am not sure how X will interpret Y's answer": "UNCLEAR",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path: Path) -> list[dict]:
    """Return mapped rows: {id, reply, gold, circa_label}. Verifies the file hash."""
    digest = sha256(path)
    if digest != EXPECTED_SHA256:
        raise SystemExit(f"Unexpected Circa file (sha256 {digest}); expected {EXPECTED_SHA256}.")
    rows = []
    with path.open(encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            gold = LABEL_MAP.get((r.get("goldstandard1") or "").strip())
            if gold:
                rows.append({"id": r["id"], "reply": r["answer-Y"], "gold": gold,
                             "circa_label": r["goldstandard1"].strip()})
    return rows


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    rows = load(Path(sys.argv[1]))
    rng = random.Random(SEED)
    picked = []
    for label in ("APPROVE", "DENY", "UNCLEAR"):
        pool = sorted((r["id"] for r in rows if r["gold"] == label), key=int)
        picked += rng.sample(pool, PER_LABEL)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"sha256": EXPECTED_SHA256, "seed": SEED,
                               "ids": sorted(picked, key=int)}, indent=0) + "\n",
                   encoding="utf-8", newline="\n")
    print(f"{len(rows)} mappable rows; sampled {len(picked)} ids -> {OUT}")


if __name__ == "__main__":
    main()
