"""Print recent evaluation records: python -m evals.show [N] [--decisions] [--notes] [scenario...]"""

import json
import sys
from pathlib import Path

RUNS = Path(__file__).resolve().parent / "results" / "runs.jsonl"


def main(argv):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    count = next((int(a) for a in argv if a.isdigit()), 10)
    names = [a for a in argv if not a.isdigit() and not a.startswith("--")]
    rows = [json.loads(line) for line in RUNS.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows = [r for r in rows if r.get("ok") is not None and (not names or r["scenario"] in names)][-count:]
    for r in rows:
        status = "PASS" if r["ok"] else "FAIL"
        print(
            f"===== {status} {r['scenario']} [{r.get('mode')}/{r.get('profile')}] {r.get('elapsed_s')}s "
            f"calls={r.get('calls')} failed={r.get('failed_calls')} first={r.get('first_action_s')}s"
        )
        print("  detail:", r.get("detail") or r.get("harness_error"))
        print("  error:", r.get("error"), "| summary:", r.get("summary"))
        print("  trail:", r.get("trail"))
        t = r.get("timing") or {}
        print("  model_ms:", t.get("model_ms"), "observe_ms:", t.get("observe_ms"), "input_ms:", t.get("input_ms"))
        if "--notes" in argv:
            for n in r.get("notes", []):
                print("   ", n)
        if "--decisions" in argv:
            for i, d in enumerate(r.get("decisions", []), 1):
                print(f"  [{i}] {d.get('ms')}ms controls={d.get('controls')}")
                for f in d.get("feedback", [])[-3:]:
                    print("      fb:", f)
                print("      reply:", (d.get("reply") or d.get("error") or "")[:300])


if __name__ == "__main__":
    main(sys.argv[1:])
