"""Pass rate with speed: python -m evals.summary [N] [--mode keyboard|voice|utterance]

For each scenario over the last N recorded runs (default 60) of a mode: passes / runs, then the
median seconds and steps of the passing runs. Inconclusive runs (user input, service outages)
are left out. "Smooth" is judged on both columns, not on the pass count alone.
"""

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

RUNS = Path(__file__).resolve().parent / "results" / "runs.jsonl"


def main(argv):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    count = next((int(a) for a in argv if a.isdigit()), 60)
    mode = argv[argv.index("--mode") + 1] if "--mode" in argv else "keyboard"
    rows = [json.loads(line) for line in RUNS.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [r for r in rows if r.get("mode") == mode and r.get("ok") is not None][-count:]
    by = defaultdict(list)
    for r in rows:
        by[r["scenario"]].append(r)
    total = sum(1 for r in rows if r["ok"])
    print(f"{mode}: {total}/{len(rows)} passed over the last {len(rows)} conclusive runs")
    print(f"{'scenario':20} {'pass':>7} {'median s':>9} {'steps':>6}")
    for name in sorted(by):
        runs = by[name]
        good = [r for r in runs if r["ok"]]
        seconds = statistics.median(r["elapsed_s"] for r in good) if good else None
        steps = statistics.median(r.get("calls") or 0 for r in good) if good else None
        print(
            f"{name:20} {len(good):>3}/{len(runs):<3} "
            f"{seconds if seconds is not None else '-':>9} {steps if steps is not None else '-':>6}"
        )


if __name__ == "__main__":
    main(sys.argv[1:])
